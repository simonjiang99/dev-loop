"""Autonomous git worktree pool with APFS CoW dependency cloning, safe pruning, and merge preflight.

Creates isolated worktrees + feature branches off-tree under `<git-common-dir>/dev-loop/worktrees/`
so parallel slices never collide with `SLICE_ALREADY_ACTIVE` or `main`.
Python 3.9+ stdlib only.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

from . import store

DEP_DIRS: tuple[str, ...] = (
    "node_modules",
    ".venv",
    "venv",
    "frontend/node_modules",
    "web/node_modules",
)

_NODE_LOCKFILES: tuple[str, ...] = (
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "bun.lock",
    "bun.lockb",
    "npm-shrinkwrap.json",
    "package.json",
)

_PY_LOCKFILES: tuple[str, ...] = (
    "uv.lock",
    "poetry.lock",
    "Pipfile.lock",
    "pdm.lock",
    "requirements.txt",
    "requirements-dev.txt",
    "pyproject.toml",
)

_META_FILENAME = "worktree_meta.json"
_BRANCH_PREFIX = "feat/dl-"


def _sanitize_slug(slug: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(slug or "").strip().lower()).strip("-_")
    return cleaned[:40] or "slice"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _lockfile_status(src_parent: Path, dst_parent: Path, dep_rel: str) -> tuple[bool, bool, str]:
    """Return (has_any_lockfile, all_match, reason) comparing lockfiles between src_parent and dst_parent."""
    dep_name = Path(dep_rel).name
    candidates = _NODE_LOCKFILES if dep_name == "node_modules" else _PY_LOCKFILES
    present = [
        name for name in candidates
        if (src_parent / name).is_file() or (dst_parent / name).is_file()
    ]
    if not present:
        return False, True, "no_lockfiles"
    for name in present:
        src_lf = src_parent / name
        dst_lf = dst_parent / name
        if not src_lf.is_file() or not dst_lf.is_file():
            return True, False, f"lockfile_missing:{name}"
        if _sha256_file(src_lf) != _sha256_file(dst_lf):
            return True, False, f"lockfile_mismatch:{name}"
    return True, True, "matched"


def _default_cow_clone(src: Path, dst: Path) -> tuple[bool, str]:
    """Attempt copy-on-write clone of directory `src` to non-existent `dst`."""
    if sys.platform == "darwin":
        cmd = ["cp", "-cR", str(src), str(dst)]
    elif sys.platform.startswith("linux"):
        cmd = ["cp", "-a", "--reflink=always", str(src), str(dst)]
    else:
        return False, f"cow_unsupported_platform:{sys.platform}"
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode == 0:
        return True, "ok"
    if dst.exists() and not dst.is_symlink():
        shutil.rmtree(dst, ignore_errors=True)
    detail = (proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}"
    return False, detail


def _hydrate_dependencies(
    repo_root: Path,
    wt_path: Path,
    *,
    cow_clone_fn: Callable[[Path, Path], tuple[bool, str]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Clone or symlink heavy dependency directories from `repo_root` into `wt_path`."""
    clone_fn = cow_clone_fn or _default_cow_clone
    cloned: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    for dep_rel in DEP_DIRS:
        src_dep = repo_root / dep_rel
        dst_dep = wt_path / dep_rel
        if not src_dep.exists() or not src_dep.is_dir():
            continue
        if dst_dep.exists() or dst_dep.is_symlink():
            skipped.append({"path": dep_rel, "reason": "already_exists"})
            continue
        if not dst_dep.parent.is_dir():
            skipped.append({"path": dep_rel, "reason": "parent_missing"})
            continue

        rel_parent = Path(dep_rel).parent
        src_parent = repo_root / rel_parent
        dst_parent = wt_path / rel_parent
        has_lock, lock_match, lock_reason = _lockfile_status(src_parent, dst_parent, dep_rel)
        if has_lock and not lock_match:
            skipped.append({"path": dep_rel, "reason": lock_reason})
            continue

        src_real = src_dep.resolve()
        cow_ok, cow_detail = clone_fn(src_real, dst_dep)
        if cow_ok:
            cloned.append({
                "path": dep_rel,
                "strategy": "cow",
                "source": str(src_real),
                "lockfiles": lock_reason,
            })
            continue

        if not has_lock:
            skipped.append({"path": dep_rel, "reason": f"cow_failed_without_lockfile:{cow_detail}"})
            continue

        os.symlink(str(src_real), str(dst_dep))
        cloned.append({
            "path": dep_rel,
            "strategy": "symlink_readonly",
            "source": str(src_real),
            "lockfiles": lock_reason,
            "cow_fallback_reason": cow_detail,
        })

    return cloned, skipped


def worktree_meta_path(wt_path: Path) -> Path:
    """Off-tree metadata path inside the worktree's private gitdir (leaves zero untracked dirt)."""
    return store.worktree_state_dir(wt_path) / _META_FILENAME


def _read_worktree_meta(wt_path: Path) -> dict[str, Any] | None:
    try:
        meta_path = worktree_meta_path(wt_path)
    except store.StoreError:
        return None
    if not meta_path.is_file():
        return None
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _parse_worktree_list(repo_root: Path) -> list[dict[str, Any]]:
    """Parse `git worktree list --porcelain` into structured dicts."""
    proc = store.run_git(repo_root, "worktree", "list", "--porcelain", check=True)
    entries: list[dict[str, Any]] = []
    cur: dict[str, Any] = {}
    for line in proc.stdout.splitlines():
        if not line.strip():
            if cur:
                entries.append(cur)
                cur = {}
            continue
        if line.startswith("worktree "):
            cur["path"] = Path(line[len("worktree "):].strip()).resolve()
        elif line.startswith("HEAD "):
            cur["head"] = line[len("HEAD "):].strip()
        elif line.startswith("branch "):
            ref = line[len("branch "):].strip()
            cur["branch"] = ref[len("refs/heads/"):] if ref.startswith("refs/heads/") else ref
        elif line == "detached":
            cur["detached"] = True
        elif line == "bare":
            cur["bare"] = True
        elif line.startswith("prunable"):
            cur["prunable"] = True
        elif line.startswith("locked"):
            cur["locked"] = True
    if cur:
        entries.append(cur)
    return entries


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _is_dirty_worktree(wt_path: Path, *, ignore_untracked: set[str] | None = None) -> bool:
    proc = store.run_git(wt_path, "status", "--porcelain")
    if proc.returncode != 0:
        return True
    ignored = {p.strip("/") for p in (ignore_untracked or set()) if p.strip("/")}
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        if line.startswith("?? ") and ignored:
            rel = line[3:].strip().strip('"').rstrip("/")
            if any(rel == ig or rel.startswith(ig + "/") for ig in ignored):
                continue
        return True
    return False


def _archived_slice_phase_for_branch(repo_root: Path, branch: str) -> str | None:
    """Return latest archived final_state phase ('DONE'/'ABORTED') for `branch`, if any."""
    slices_dir = store.shared_v5_dir(repo_root) / "slices"
    if not slices_dir.is_dir():
        return None
    latest_ts = ""
    latest_phase: str | None = None
    for fpath in slices_dir.glob("*/final_state.json"):
        try:
            data = json.loads(fpath.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict) or data.get("branch") != branch:
            continue
        phase = str(data.get("phase") or "")
        if phase not in ("DONE", "ABORTED"):
            continue
        ts = str(data.get("updated_at") or data.get("created_at") or "")
        if ts >= latest_ts:
            latest_ts = ts
            latest_phase = phase
    return latest_phase


def _meta_age_hours(meta: dict[str, Any], now_epoch: float) -> float:
    epoch = meta.get("created_epoch")
    if isinstance(epoch, (int, float)) and not isinstance(epoch, bool):
        return max(0.0, (now_epoch - float(epoch)) / 3600.0)
    raw_iso = str(meta.get("created_at") or "").strip()
    if raw_iso:
        try:
            parsed = dt.datetime.fromisoformat(raw_iso.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=dt.timezone.utc)
            return max(0.0, (now_epoch - parsed.timestamp()) / 3600.0)
        except ValueError:
            return 0.0
    return 0.0


def provision_worktree(
    repo: Path,
    slug: str,
    *,
    base_ref: str = "HEAD",
    worktree_root: Path | None = None,
    clone_deps: bool = True,
    cow_clone_fn: Callable[[Path, Path], tuple[bool, str]] | None = None,
) -> dict[str, Any]:
    """Create an isolated git worktree + feature branch `feat/dl-<slug>-<shortid>`."""
    repo_root = store.resolve_repo_root(Path(repo))
    base_sha = store.git_out(repo_root, "rev-parse", "--verify", f"{base_ref}^{{commit}}")
    safe_slug = _sanitize_slug(slug)

    root_dir = (
        Path(worktree_root).resolve()
        if worktree_root is not None
        else (store.git_common_dir(repo_root) / "dev-loop" / "worktrees").resolve()
    )
    root_dir.mkdir(parents=True, exist_ok=True)

    shortid = ""
    branch = ""
    wt_path = root_dir
    for _ in range(16):
        cand_id = secrets.token_hex(4)
        cand_branch = f"{_BRANCH_PREFIX}{safe_slug}-{cand_id}"
        cand_path = root_dir / f"{safe_slug}-{cand_id}"
        ref_exists = store.run_git(repo_root, "show-ref", "--verify", "--quiet", f"refs/heads/{cand_branch}").returncode == 0
        if not ref_exists and not cand_path.exists():
            shortid = cand_id
            branch = cand_branch
            wt_path = cand_path
            break
    if not shortid:
        raise store.StoreError("WORKTREE_ID_EXHAUSTED", f"Could not allocate unique worktree ID for slug {slug!r}")

    store.run_git(repo_root, "worktree", "add", "-b", branch, str(wt_path), base_sha, check=True)

    cloned_deps: list[dict[str, Any]] = []
    skipped_deps: list[dict[str, Any]] = []
    if clone_deps:
        cloned_deps, skipped_deps = _hydrate_dependencies(repo_root, wt_path, cow_clone_fn=cow_clone_fn)

    created_at = store.utc_now_iso()
    created_epoch = time.time()
    creator_pid = os.getpid()
    wt_id = f"{safe_slug}-{shortid}"
    meta_path = worktree_meta_path(wt_path)
    meta: dict[str, Any] = {
        "schema_version": 1,
        "slug": safe_slug,
        "worktree_id": wt_id,
        "path": str(wt_path.resolve()),
        "branch": branch,
        "base_ref": base_ref,
        "base_sha": base_sha,
        "creator_pid": creator_pid,
        "created_at": created_at,
        "created_epoch": created_epoch,
        "cloned_deps": cloned_deps,
        "skipped_deps": skipped_deps,
    }
    store.atomic_json(meta_path, meta)

    return {
        "status": "OK",
        "worktree_id": wt_id,
        "path": str(wt_path.resolve()),
        "branch": branch,
        "base_ref": base_ref,
        "base_sha": base_sha,
        "creator_pid": creator_pid,
        "created_at": created_at,
        "meta_path": str(meta_path),
        "cloned_deps": cloned_deps,
        "skipped_deps": skipped_deps,
    }


def cleanup_worktree(
    repo: Path,
    wt_path: Path,
    *,
    delete_branch: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """Remove a registered dev-loop managed worktree cleanly and optionally delete its `feat/dl-*` branch.

    Refuses main/unregistered/non-dev-loop paths and dirty worktrees (unless `force=True`).
    """
    repo_root = store.resolve_repo_root(Path(repo))
    target = Path(wt_path).resolve()

    wt_entries = _parse_worktree_list(repo_root)
    main_wt = wt_entries[0]["path"] if wt_entries else repo_root
    if target == repo_root or target == main_wt:
        raise store.StoreError("CANNOT_REMOVE_MAIN_WORKTREE", f"Refusing to remove primary repository worktree: {target}")

    matched_entry = next((e for e in wt_entries[1:] if e.get("path") == target), None)
    if matched_entry is None:
        raise store.StoreError(
            "UNMANAGED_WORKTREE",
            f"Refusing to remove unregistered path (not a linked git worktree): {target}",
        )

    meta = _read_worktree_meta(target) if target.exists() else None
    if target.exists() and meta is None:
        raise store.StoreError(
            "UNMANAGED_WORKTREE",
            f"Refusing to remove non-dev-loop worktree (missing {_META_FILENAME}): {target}",
        )
    hydrated_paths = {
        str(d.get("path") or "").strip("/")
        for d in ((meta or {}).get("cloned_deps") or [])
        if isinstance(d, dict) and d.get("path")
    }
    if target.exists() and not force and _is_dirty_worktree(target, ignore_untracked=hydrated_paths):
        raise store.StoreError(
            "DIRTY_WORKTREE",
            f"Refusing to remove dirty worktree with uncommitted changes (pass force=True / --force to override): {target}",
        )

    meta_branch = str((meta or {}).get("branch") or "")
    entry_branch = str(matched_entry.get("branch") or "")
    branch = meta_branch or entry_branch

    if target.exists():
        # Unlink hydrated dependency symlinks first so removal never follows links into source repo.
        for dep_rel in hydrated_paths:
            dep_p = target / dep_rel
            if dep_p.is_symlink():
                dep_p.unlink()
        rm_proc = store.run_git(repo_root, "worktree", "remove", "--force", str(target), check=False)
        if rm_proc.returncode != 0 and force:
            store.run_git(repo_root, "worktree", "remove", "--force", "--force", str(target), check=False)
    if target.exists() and meta is not None:
        shutil.rmtree(target, ignore_errors=True)
    store.run_git(repo_root, "worktree", "prune", check=False)

    branch_deleted = False
    branch_allowed = (
        bool(branch)
        and branch.startswith(_BRANCH_PREFIX)
        and (not meta_branch or branch == meta_branch)
    )
    if delete_branch and branch_allowed:
        del_proc = store.run_git(repo_root, "branch", "-D", branch, check=False)
        branch_deleted = del_proc.returncode == 0

    return {
        "status": "OK",
        "removed": not target.exists(),
        "path": str(target),
        "branch": branch or None,
        "branch_deleted": branch_deleted,
    }


def list_managed_worktrees(repo: Path) -> list[dict[str, Any]]:
    """List all dev-loop managed worktrees attached to `repo` with liveness and dirtiness metadata."""
    repo_root = store.resolve_repo_root(Path(repo))
    entries = _parse_worktree_list(repo_root)
    if not entries:
        return []
    main_wt = entries[0]["path"]
    managed: list[dict[str, Any]] = []

    for entry in entries[1:]:
        wt_path: Path = entry["path"]
        if wt_path == repo_root or wt_path == main_wt:
            continue
        if not wt_path.exists():
            continue
        meta = _read_worktree_meta(wt_path)
        if meta is None:
            continue
        pid = int(meta.get("creator_pid") or 0)
        try:
            active_slice = store.load_slice_state(wt_path)
        except store.StoreError:
            active_slice = None
        branch = str(meta.get("branch") or entry.get("branch") or "")
        slice_phase = (
            str(active_slice.get("phase") or "")
            if active_slice is not None
            else (_archived_slice_phase_for_branch(repo_root, branch) if branch else None)
        )
        managed.append({
            "worktree_id": meta.get("worktree_id"),
            "path": str(wt_path),
            "branch": branch,
            "base_sha": meta.get("base_sha"),
            "creator_pid": pid,
            "pid_alive": _pid_is_alive(pid),
            "dirty": _is_dirty_worktree(wt_path),
            "slice_phase": slice_phase,
            "created_at": meta.get("created_at"),
            "age_hours": round(_meta_age_hours(meta, time.time()), 3),
        })
    return managed


def prune_stale_worktrees(
    repo: Path,
    *,
    max_age_hours: float = 24.0,
    min_idle_grace_s: float = 300.0,
) -> list[str]:
    """Prune clean dev-loop worktrees whose slice is DONE/ABORTED, holder PID is dead past grace period, or age exceeds limit.

    Never deletes dirty worktrees (any uncommitted staged, unstaged, or untracked changes), never
    prunes freshly provisioned worktrees within `min_idle_grace_s`, and never touches non-dev-loop
    or main worktrees.
    """
    repo_root = store.resolve_repo_root(Path(repo))
    entries = _parse_worktree_list(repo_root)
    if not entries:
        return []

    main_wt = entries[0]["path"]
    now_epoch = time.time()
    pruned: list[str] = []

    for entry in entries[1:]:
        wt_path: Path = entry["path"]
        if wt_path == repo_root or wt_path == main_wt:
            continue
        if not wt_path.exists():
            if entry.get("prunable"):
                store.run_git(repo_root, "worktree", "prune", check=False)
                pruned.append(str(wt_path))
            continue

        meta = _read_worktree_meta(wt_path)
        if meta is None:
            continue
        hydrated_paths = {
            str(d.get("path") or "").strip("/")
            for d in (meta.get("cloned_deps") or [])
            if isinstance(d, dict) and d.get("path")
        }
        if _is_dirty_worktree(wt_path, ignore_untracked=hydrated_paths):
            continue

        branch = str(meta.get("branch") or entry.get("branch") or "")
        try:
            active_slice = store.load_slice_state(wt_path)
        except store.StoreError:
            active_slice = None

        slice_closed = False
        has_active_slice = False
        if active_slice is not None:
            phase = str(active_slice.get("phase") or "")
            if phase in ("DONE", "ABORTED"):
                slice_closed = True
            else:
                has_active_slice = True
        elif branch and _archived_slice_phase_for_branch(repo_root, branch) in ("DONE", "ABORTED"):
            slice_closed = True

        creator_pid = meta.get("creator_pid")
        pid_dead = isinstance(creator_pid, int) and not isinstance(creator_pid, bool) and not _pid_is_alive(creator_pid)
        age_hours = _meta_age_hours(meta, now_epoch)
        age_s = age_hours * 3600.0
        age_expired = age_hours >= max_age_hours if max_age_hours <= 0 else age_hours > max_age_hours

        # Short-lived CLI commands (`loop.py worktree provision` / `loop.py start --isolate`) exit
        # immediately; keep newly provisioned worktrees alive during `min_idle_grace_s` and keep
        # active slices alive until closed or expired past `max_age_hours`.
        stale_idle = (not has_active_slice) and ((pid_dead and age_s >= max(0.0, min_idle_grace_s)) or age_expired)
        abandoned_active = has_active_slice and pid_dead and age_expired

        if slice_closed or stale_idle or abandoned_active:
            cleanup_worktree(repo_root, wt_path, delete_branch=False)
            pruned.append(str(wt_path))

    return pruned


def _parse_merge_tree_z_output(raw: str) -> tuple[str, list[str], list[str]]:
    """Parse `git merge-tree --write-tree --name-only -z` stdout into (tree_oid, files, messages)."""
    tokens = raw.split("\0")
    if not tokens:
        return "", [], []
    tree_oid = tokens[0].strip()
    files: list[str] = []
    idx = 1
    while idx < len(tokens) and tokens[idx] != "":
        files.append(tokens[idx])
        idx += 1
    messages: list[str] = []
    idx += 1  # skip empty NUL separator before informational messages
    while idx < len(tokens):
        tok = tokens[idx]
        if not tok:
            idx += 1
            continue
        if tok.isdigit():
            path_count = int(tok)
            msg_idx = idx + 1 + path_count + 1
            if msg_idx < len(tokens) and tokens[msg_idx]:
                messages.append(tokens[msg_idx].strip())
            idx = msg_idx + 1
            continue
        messages.append(tok.strip())
        idx += 1
    return tree_oid, sorted(set(files)), messages


def _preflight_with_temp_worktree(
    repo_root: Path,
    base_sha: str,
    branch_shas: list[tuple[str, str]],
) -> dict[str, Any]:
    """Fallback conflict preflight for older git without `git merge-tree --write-tree`."""
    conflicts: list[dict[str, Any]] = []
    results: list[dict[str, Any]] = []
    merged_so_far: list[str] = []
    merged_tree: str | None = store.git_out(repo_root, "rev-parse", f"{base_sha}^{{tree}}")

    with tempfile.TemporaryDirectory(prefix="devloop-preflight-") as td:
        wt_dir = Path(td) / "wt"
        store.run_git(repo_root, "worktree", "add", "--detach", str(wt_dir), base_sha, check=True)
        try:
            for branch, b_sha in branch_shas:
                proc = store.run_git(
                    wt_dir,
                    "-c", "user.name=dev-loop",
                    "-c", "user.email=dev-loop@local",
                    "merge", "--no-ff", "--no-edit", b_sha,
                    check=False,
                )
                if proc.returncode == 0:
                    merged_so_far.append(branch)
                    merged_tree = store.git_out(wt_dir, "rev-parse", "HEAD^{tree}")
                    results.append({
                        "branch": branch,
                        "sha": b_sha,
                        "clean": True,
                        "tree": merged_tree,
                    })
                    continue

                u_proc = store.run_git(wt_dir, "diff", "--name-only", "--diff-filter=U", check=False)
                cfiles = sorted({ln.strip() for ln in u_proc.stdout.splitlines() if ln.strip()})
                detail = (proc.stderr or proc.stdout).strip()
                store.run_git(wt_dir, "merge", "--abort", check=False)
                conflict = {
                    "branch": branch,
                    "against": list(merged_so_far) if merged_so_far else [base_sha[:10]],
                    "files": cfiles,
                    "messages": [detail] if detail else [],
                }
                conflicts.append(conflict)
                results.append({
                    "branch": branch,
                    "sha": b_sha,
                    "clean": False,
                    "files": cfiles,
                })
        finally:
            store.remove_snapshot_worktree(repo_root, wt_dir)

    return {
        "ok": len(conflicts) == 0,
        "base_sha": base_sha,
        "method": "temp-worktree",
        "merged_tree": merged_tree if not conflicts else None,
        "conflicts": conflicts,
        "results": results,
    }


def preflight_merge_branches(
    repo: Path,
    branches: list[str],
    base_ref: str = "HEAD",
    *,
    force_fallback: bool = False,
) -> dict[str, Any]:
    """Predict cumulative merge conflicts for `branches` onto `base_ref` without modifying any ref or tree."""
    repo_root = store.resolve_repo_root(Path(repo))
    base_sha = store.git_out(repo_root, "rev-parse", "--verify", f"{base_ref}^{{commit}}")
    base_tree = store.git_out(repo_root, "rev-parse", f"{base_sha}^{{tree}}")

    branch_list = [str(b).strip() for b in branches if str(b).strip()]
    if not branch_list:
        return {
            "ok": True,
            "base_ref": base_ref,
            "base_sha": base_sha,
            "branches": [],
            "method": "merge-tree",
            "merged_tree": base_tree,
            "conflicts": [],
            "results": [],
        }

    branch_shas: list[tuple[str, str]] = []
    missing: list[str] = []
    for branch in branch_list:
        rev = store.run_git(repo_root, "rev-parse", "--verify", f"{branch}^{{commit}}", check=False)
        if rev.returncode != 0:
            missing.append(branch)
        else:
            branch_shas.append((branch, rev.stdout.strip()))
    if missing:
        return {
            "ok": False,
            "base_ref": base_ref,
            "base_sha": base_sha,
            "branches": branch_list,
            "method": "merge-tree",
            "merged_tree": None,
            "conflicts": [{"branch": b, "against": [base_ref], "files": [], "messages": [f"unknown ref: {b}"]} for b in missing],
            "results": [],
        }

    if force_fallback:
        fb = _preflight_with_temp_worktree(repo_root, base_sha, branch_shas)
        fb["base_ref"] = base_ref
        fb["branches"] = branch_list
        return fb

    current_commit = base_sha
    current_tree = base_tree
    merged_so_far: list[str] = []
    conflicts: list[dict[str, Any]] = []
    results: list[dict[str, Any]] = []

    for branch, b_sha in branch_shas:
        proc = store.run_git(
            repo_root,
            "merge-tree", "--write-tree", "--name-only", "-z",
            current_commit, b_sha,
            check=False,
        )
        stderr_low = (proc.stderr or "").lower()
        if proc.returncode == 129 or ("unknown option" in stderr_low and "write-tree" in stderr_low):
            fb = _preflight_with_temp_worktree(repo_root, base_sha, branch_shas)
            fb["base_ref"] = base_ref
            fb["branches"] = branch_list
            return fb

        if proc.returncode == 0:
            tree_oid, _, _ = _parse_merge_tree_z_output(proc.stdout)
            current_tree = tree_oid or current_tree
            current_commit = store.git_out(
                repo_root,
                "-c", "user.name=dev-loop",
                "-c", "user.email=dev-loop@local",
                "commit-tree", current_tree,
                "-p", current_commit,
                "-p", b_sha,
                "-m", f"dev-loop preflight {branch}",
            )
            merged_so_far.append(branch)
            results.append({
                "branch": branch,
                "sha": b_sha,
                "clean": True,
                "tree": current_tree,
            })
            continue

        if proc.returncode == 1:
            _, cfiles, messages = _parse_merge_tree_z_output(proc.stdout)
            conflicts.append({
                "branch": branch,
                "against": list(merged_so_far) if merged_so_far else [base_ref],
                "files": cfiles,
                "messages": messages,
            })
            results.append({
                "branch": branch,
                "sha": b_sha,
                "clean": False,
                "files": cfiles,
            })
            continue

        err_msg = (proc.stderr or proc.stdout).strip() or f"git merge-tree exited {proc.returncode}"
        conflicts.append({
            "branch": branch,
            "against": list(merged_so_far) if merged_so_far else [base_ref],
            "files": [],
            "messages": [err_msg],
        })
        results.append({
            "branch": branch,
            "sha": b_sha,
            "clean": False,
            "files": [],
        })

    return {
        "ok": len(conflicts) == 0,
        "base_ref": base_ref,
        "base_sha": base_sha,
        "branches": branch_list,
        "method": "merge-tree",
        "merged_tree": current_tree if not conflicts else None,
        "conflicts": conflicts,
        "results": results,
    }


def _build_cli() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="devloop.worktree", description="Autonomous git worktree pool for dev-loop v6.")
    ap.add_argument("--repo", default=".", help="Repository path (default: cwd).")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_prov = sub.add_parser("provision", help="Provision an isolated worktree + feature branch.")
    p_prov.add_argument("slug", help="Short slice slug.")
    p_prov.add_argument("--base-ref", default="HEAD", help="Base git ref (default: HEAD).")
    p_prov.add_argument("--worktree-root", default=None, help="Optional directory to place worktree under.")
    p_prov.add_argument("--no-clone-deps", action="store_true", help="Skip CoW/symlink dependency hydration.")

    p_clean = sub.add_parser("cleanup", help="Remove a provisioned worktree.")
    p_clean.add_argument("wt_path", help="Worktree path to remove.")
    p_clean.add_argument("--delete-branch", action="store_true", help="Also delete the worktree branch.")
    p_clean.add_argument("--force", action="store_true", help="Force removal even if the worktree has uncommitted changes.")

    p_prune = sub.add_parser("prune", help="Prune clean stale/finished worktrees.")
    p_prune.add_argument("--max-age-hours", type=float, default=24.0, help="Max idle age in hours (default: 24).")

    p_pre = sub.add_parser("preflight", help="Predict merge conflicts across branches without modifying refs.")
    p_pre.add_argument("branches", nargs="+", help="Branch names to preflight in merge order.")
    p_pre.add_argument("--base-ref", default="HEAD", help="Base ref to merge onto (default: HEAD).")

    sub.add_parser("list", help="List dev-loop managed worktrees.")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = _build_cli().parse_args(argv)
    repo = Path(args.repo)
    if args.cmd == "provision":
        out = provision_worktree(
            repo,
            args.slug,
            base_ref=args.base_ref,
            worktree_root=Path(args.worktree_root) if args.worktree_root else None,
            clone_deps=not args.no_clone_deps,
        )
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0
    if args.cmd == "cleanup":
        out = cleanup_worktree(repo, Path(args.wt_path), delete_branch=bool(args.delete_branch), force=bool(args.force))
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0
    if args.cmd == "prune":
        pruned = prune_stale_worktrees(repo, max_age_hours=args.max_age_hours)
        print(json.dumps({"status": "OK", "pruned": pruned}, indent=2, ensure_ascii=False))
        return 0
    if args.cmd == "preflight":
        out = preflight_merge_branches(repo, list(args.branches), base_ref=args.base_ref)
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0 if out["ok"] else 20
    managed = list_managed_worktrees(repo)
    print(json.dumps({"status": "OK", "worktrees": managed}, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
