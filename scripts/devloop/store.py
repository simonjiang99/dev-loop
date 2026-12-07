"""IO layer for v5.1 git operations, worktree locks, atomic state, branch budget, and off-tree storage.

All runtime state is stored off-tree under `<git-dir>/dev-loop-v5/` (per-worktree active slice)
and `<git-common-dir>/dev-loop/v5/` (shared branch budget, decisions, jobs, stats.jsonl),
leaving zero untracked dirt in target repositories.
"""

from __future__ import annotations

import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Iterable

from . import policy

SNAP_EXCLUDE_PATHS = (
    ".devloop/decisions.jsonl",
    ".devloop/.runtime",
)


class StoreError(RuntimeError):
    def __init__(self, code: str, message: str, detail: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail or {}


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def run_git(repo: Path, *args: str, env: dict[str, str] | None = None, check: bool = False) -> subprocess.CompletedProcess[str]:
    merged_env = {**os.environ, **env} if env else None
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        env=merged_env,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
    )
    if check and proc.returncode != 0:
        raise StoreError("GIT_FAILED", f"git {' '.join(args)} failed: {proc.stderr.strip() or proc.stdout.strip()}")
    return proc


def git_out(repo: Path, *args: str) -> str:
    return run_git(repo, *args, check=True).stdout.strip()


def resolve_repo_root(cwd: Path) -> Path:
    return Path(git_out(cwd, "rev-parse", "--show-toplevel")).resolve()


def git_dir(repo: Path) -> Path:
    raw = git_out(repo, "rev-parse", "--git-dir")
    p = Path(raw)
    return p.resolve() if p.is_absolute() else (repo / p).resolve()


def git_common_dir(repo: Path) -> Path:
    raw = git_out(repo, "rev-parse", "--git-common-dir")
    p = Path(raw)
    return p.resolve() if p.is_absolute() else (repo / p).resolve()


def current_branch(repo: Path) -> str:
    r = run_git(repo, "symbolic-ref", "--short", "HEAD")
    if r.returncode == 0 and r.stdout.strip():
        return r.stdout.strip()
    return f"detached-{git_out(repo, 'rev-parse', '--short', 'HEAD')}"


def worktree_state_dir(repo: Path) -> Path:
    return git_dir(repo) / "dev-loop-v5"


def shared_v5_dir(repo: Path) -> Path:
    return git_common_dir(repo) / "dev-loop" / "v5"


def slice_state_path(repo: Path) -> Path:
    return worktree_state_dir(repo) / "slice.json"


def slice_artifacts_dir(repo: Path, slice_id: str) -> Path:
    return shared_v5_dir(repo) / "slices" / slice_id


def branch_budget_path(repo: Path, branch: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", branch).strip("_")[:60] or "branch"
    h = hashlib.sha256(branch.encode("utf-8")).hexdigest()[:10]
    return shared_v5_dir(repo) / "branches" / f"{safe}-{h}.json"


def stats_jsonl_path(repo: Path) -> Path:
    return git_common_dir(repo) / "dev-loop" / "stats.jsonl"


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def atomic_json(path: Path, data: dict[str, Any]) -> None:
    atomic_write(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


class WorktreeLock:
    """Non-blocking per-worktree lock for mutating commands and verify. Never acquired by `status` or review children."""

    def __init__(self, repo: Path):
        self.path = worktree_state_dir(repo) / "wt.flock"
        self._fh: Any = None

    def __enter__(self) -> "WorktreeLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self.path, "a+", encoding="utf-8")
        try:
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self._fh.close()
            self._fh = None
            raise StoreError("WORKTREE_LOCKED", f"Another dev-loop command holds {self.path}")
        return self

    def __exit__(self, *_: Any) -> None:
        if self._fh is not None:
            try:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            finally:
                self._fh.close()
                self._fh = None


class SharedLock:
    """Blocking per-repo lock for branch budget updates and stats.jsonl appends."""

    def __init__(self, repo: Path):
        self.path = shared_v5_dir(repo) / "repo.flock"
        self._fh: Any = None

    def __enter__(self) -> "SharedLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self.path, "a+", encoding="utf-8")
        fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX)
        return self

    def __exit__(self, *_: Any) -> None:
        if self._fh is not None:
            try:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            finally:
                self._fh.close()
                self._fh = None


def load_slice_state(repo: Path) -> dict[str, Any] | None:
    p = slice_state_path(repo)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise StoreError("CORRUPT_STATE", f"Cannot read slice state {p}: {exc}")
    if not isinstance(data, dict):
        raise StoreError("CORRUPT_STATE", f"Invalid slice state root in {p}")
    return data


def save_slice_state(repo: Path, state: dict[str, Any]) -> None:
    state["updated_at"] = utc_now_iso()
    atomic_json(slice_state_path(repo), state)


def archive_slice_state(repo: Path, state: dict[str, Any]) -> Path:
    dest = slice_artifacts_dir(repo, str(state["slice_id"])) / "final_state.json"
    atomic_json(dest, state)
    p = slice_state_path(repo)
    if p.is_file():
        p.unlink()
    return dest


def append_decision_record(repo: Path, slice_id: str, record: dict[str, Any]) -> Path:
    p = slice_artifacts_dir(repo, slice_id) / "decisions.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False) + "\n"
    with open(p, "a", encoding="utf-8") as fh:
        fh.write(line)
        fh.flush()
        os.fsync(fh.fileno())
    return p


def load_branch_budget(repo: Path, branch: str) -> dict[str, Any]:
    default = {
        "branch": branch,
        "slices_started": 0,
        "slices_completed": 0,
        "verify_runs": 0,
        "review_jobs": 0,
        "reviewer_seconds": 0.0,
    }
    p = branch_budget_path(repo, branch)
    if not p.is_file():
        return default
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, json.JSONDecodeError):
        return default
    return default


def update_branch_budget(repo: Path, branch: str, **deltas: Any) -> dict[str, Any]:
    with SharedLock(repo):
        cur = load_branch_budget(repo, branch)
        for key, delta in deltas.items():
            if isinstance(delta, (int, float)):
                cur[key] = round(float(cur.get(key, 0)) + float(delta), 3) if isinstance(delta, float) else int(cur.get(key, 0)) + int(delta)
        cur["updated_at"] = utc_now_iso()
        atomic_json(branch_budget_path(repo, branch), cur)
        return cur


def append_stats_rows(repo: Path, rows: list[dict[str, Any]]) -> Path:
    p = stats_jsonl_path(repo)
    p.parent.mkdir(parents=True, exist_ok=True)
    with SharedLock(repo):
        with open(p, "a", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
    return p


def detect_v4_state(repo: Path) -> list[str]:
    """Detect leftover v4 state pointers/dirs so v5 can print clean archive guidance."""
    found: list[str] = []
    gdir = git_dir(repo)
    cdir = git_common_dir(repo)
    if (gdir / "dev-loop" / "active-run.json").is_file():
        found.append(str(gdir / "dev-loop" / "active-run.json"))
    runs_dir = cdir / "dev-loop" / "runs"
    if runs_dir.is_dir() and any(runs_dir.glob("*.json")):
        found.append(str(runs_dir))
    return found


def compute_candidate_tree(
    repo: Path,
    exclude_paths: Iterable[str] = SNAP_EXCLUDE_PATHS,
) -> tuple[str, str]:
    """Return (head_sha, candidate_tree_sha) using a temporary index without touching real index."""
    head = git_out(repo, "rev-parse", "HEAD")
    excl = [p for p in exclude_paths if p]
    real_index = git_dir(repo) / "index"
    with tempfile.TemporaryDirectory(prefix="devloop5-idx-") as tmp:
        tmp_idx = Path(tmp) / "index"
        env = {"GIT_INDEX_FILE": str(tmp_idx)}
        if real_index.is_file():
            shutil.copy2(real_index, tmp_idx)
        else:
            run_git(repo, "read-tree", head, env=env, check=True)
        run_git(repo, "add", "-A", "--", ".", env=env, check=True)
        if excl:
            run_git(repo, "reset", "-q", head, "--", *(f":(literal){p}" for p in excl), env=env, check=False)
        tree = run_git(repo, "write-tree", env=env, check=True).stdout.strip()
    return head, tree


def read_git_blob(repo: Path, ref: str, rel_path: str) -> str | None:
    proc = subprocess.run(
        ["git", "show", f"{ref}:{rel_path}"],
        cwd=str(repo),
        capture_output=True,
    )
    if proc.returncode != 0:
        return None
    raw = proc.stdout or b""
    if b"\0" in raw[:8192]:
        return None
    return raw.decode("utf-8", errors="replace")


def list_tree_files(repo: Path, ref: str) -> set[str]:
    r = run_git(repo, "ls-tree", "-r", "--name-only", "-z", ref)
    if r.returncode != 0:
        return set()
    return {p for p in r.stdout.split("\0") if p}


def read_base_manifest(repo: Path, base_sha: str) -> tuple[dict[str, Any], str]:
    """Read and validate `.devloop/manifest.json` strictly from `base_sha`."""
    raw = read_git_blob(repo, base_sha, ".devloop/manifest.json")
    if raw is None:
        norm, _ = policy.validate_manifest(None)
        assert norm is not None
        digest = hashlib.sha256(b"__no_manifest__").hexdigest()[:16]
        return norm, digest
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise StoreError("INVALID_BASE_MANIFEST", f"Invalid .devloop/manifest.json at base {base_sha[:10]}: {exc}")
    norm, errs = policy.validate_manifest(obj)
    if norm is None or errs:
        raise StoreError("INVALID_BASE_MANIFEST", f"Invalid .devloop/manifest.json at base {base_sha[:10]}: {'; '.join(errs)}")
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    return norm, digest


def diff_name_status_with_renames(
    repo: Path,
    base_sha: str,
    candidate_tree: str,
) -> tuple[list[tuple[str, str]], dict[str, str]]:
    """Return ([(status_code, path)], {new_path: old_path}) between base_sha tree and candidate_tree."""
    r = run_git(repo, "diff-tree", "-r", "--no-commit-id", "-M", "--name-status", "-z", base_sha, candidate_tree, check=True)
    parts = r.stdout.split("\0")
    entries: list[tuple[str, str]] = []
    rename_map: dict[str, str] = {}
    i = 0
    while i < len(parts):
        status = parts[i]
        if not status:
            i += 1
            continue
        code = status[0]
        if code in ("R", "C") and i + 2 < len(parts):
            old_path, new_path = parts[i + 1], parts[i + 2]
            entries.append(("R", old_path))
            entries.append(("A", new_path))
            rename_map[new_path] = old_path
            i += 3
        elif i + 1 < len(parts):
            entries.append((code, parts[i + 1]))
            i += 2
        else:
            break
    return entries, rename_map


def diff_name_status(repo: Path, base_sha: str, candidate_tree: str) -> list[tuple[str, str]]:
    """Return [(status_code, path)] between base_sha tree and candidate_tree."""
    entries, _ = diff_name_status_with_renames(repo, base_sha, candidate_tree)
    return entries


def diff_hunks(repo: Path, base_sha: str, candidate_tree: str) -> dict[str, tuple[set[int], set[int]]]:
    r = run_git(repo, "diff", "-U0", base_sha, candidate_tree, check=True)
    return policy.hunk_lines(r.stdout)


def create_snapshot_worktree(repo: Path, tree_sha: str, dest_dir: Path, label: str = "devloop5-snap") -> Path:
    """Create a detached read-only snapshot worktree pinned to `tree_sha`."""
    commit_sha = git_out(repo, "commit-tree", tree_sha, "-m", label)
    dest_dir.parent.mkdir(parents=True, exist_ok=True)
    run_git(repo, "worktree", "add", "--detach", str(dest_dir), commit_sha, check=True)
    return dest_dir


def remove_snapshot_worktree(repo: Path, wt_path: Path) -> None:
    if wt_path.exists():
        run_git(repo, "worktree", "remove", "--force", str(wt_path), check=False)
    if wt_path.exists():
        shutil.rmtree(wt_path, ignore_errors=True)
    run_git(repo, "worktree", "prune", check=False)


def idempotent_commit(repo: Path, candidate_tree: str, message: str, exclude_paths: Iterable[str] = SNAP_EXCLUDE_PATHS) -> tuple[str, bool]:
    """Commit working tree matching `candidate_tree`, or idempotently adopt HEAD if `HEAD^{tree} == candidate_tree`."""
    head_sha = git_out(repo, "rev-parse", "HEAD")
    head_tree = git_out(repo, "rev-parse", "HEAD^{tree}")
    _, current_tree = compute_candidate_tree(repo, exclude_paths=exclude_paths)
    if current_tree != candidate_tree:
        raise StoreError(
            "VERIFY_STALE",
            "Working tree changed since verify; re-run `verify` before `finish`.",
            {"verified_tree": candidate_tree, "current_tree": current_tree},
        )
    if head_tree == candidate_tree:
        return head_sha, True
    run_git(repo, "add", "-A", "--", ".", check=True)
    excl = [p for p in exclude_paths if p]
    if excl:
        run_git(repo, "reset", "-q", "HEAD", "--", *(f":(literal){p}" for p in excl), check=False)
    staged_tree = git_out(repo, "write-tree")
    if staged_tree == head_tree:
        return head_sha, True
    run_git(repo, "commit", "-m", message, check=True)
    return git_out(repo, "rev-parse", "HEAD"), False
