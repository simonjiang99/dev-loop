#!/usr/bin/env python3
"""Deterministic control engine for the dev-loop multi-agent workflow (v4; v3 runs keep v3 behavior).

This file is the thin CLI + Git/Trellis/Quota/T3 I/O adapter; decisions live in the pure `devloop` package.
"""

from __future__ import annotations

import argparse
import datetime as dt
import difflib
import errno
import fcntl
import fnmatch
import functools
import glob
import hashlib
import http.client
import itertools
import json
import math
import os
import posixpath
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, NamedTuple, NoReturn, Protocol

if any(a in ("correct-report", "replay") for a in sys.argv[1:]):
    sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from devloop import kernel, ledger, policy, quota  # noqa: E402

SKILL_DIR = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = SKILL_DIR / "roles.json"
PROMPTS_DIR = SKILL_DIR / "prompts"
VIEW_REL = ".devloop/.runtime"
INLINE_DIFF_LIMIT = 40 * 1024
ACCEPTANCE_INLINE_LIMIT = 16 * 1024
MAX_RUN_TASKS = 6
POLICY_REV = 2
PROBE_SCHEMA_REV = 2
PROBE_DIR = SKILL_DIR / "scripts" / "probe"
MANIFEST_REL = ".devloop/manifest.json"
CHECK_TIMEOUT_S = 1200

EXIT_OK, EXIT_SLEEP, EXIT_HALT, EXIT_TAMPERED, EXIT_SCHEMA_ERR = 0, 10, 20, 30, 40
MAX_ROUNDS_HARD_CAP = 3
BLOCKING_SEV = {"blocker", "important"}
SEV_MAP = {
    "blocker": "blocker", "critical": "blocker", "p0": "blocker",
    "important": "important", "high": "important", "major": "important", "error": "important", "p1": "important",
    "nit": "nit", "minor": "nit", "low": "nit", "style": "nit", "suggestion": "nit", "info": "nit", "p2": "nit", "p3": "nit",
    "pre-existing": "pre_existing", "pre_existing": "pre_existing", "preexisting": "pre_existing",
}
DISP_MAP = {
    "fixed": "fixed", "resolved": "fixed", "closed": "fixed", "addressed": "fixed", "done": "fixed",
    "withdrawn": "withdrawn", "agree": "withdrawn", "agreed": "withdrawn", "accepted": "withdrawn",
    "retracted": "withdrawn", "false_positive": "withdrawn", "dismissed": "withdrawn",
    "still_open": "still_open", "open": "still_open", "not_fixed": "still_open",
    "unresolved": "still_open", "reopened": "still_open", "disagree": "still_open",
}
RULE_TEST_GLOBS = policy.LEGACY_RULE_TEST_GLOBS  # v3 runs; rev2 uses policy.rule_test_hits
match_globs = policy.match_globs
is_under_any = policy.is_under_any
LIVE_P2 = ("open", "disputed", "recheck_failed", "council_pending", "ledger_reopened")


def is_live_p2_blocker(f: dict[str, Any]) -> bool:
    return (
        f.get("mode") == "plan"
        and f.get("status") in LIVE_P2
        and not (f.get("status") == "open" and f.get("carry_to_p4"))
    )


# ---------------------------------------------------------------------------
# Generic I/O, time, git, lock, lease
# ---------------------------------------------------------------------------

def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)

def iso_now() -> str:
    return now_utc().astimezone().isoformat(timespec="seconds")

parse_iso = quota.parse_iso

def emit(payload: dict[str, Any], code: int = EXIT_OK) -> NoReturn:
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    sys.exit(code)

def halt(reason: str, code: int = EXIT_HALT, **extra: Any) -> NoReturn:
    emit({"status": "TAMPERED" if code == EXIT_TAMPERED else "HALT", "reason": reason, **extra}, code)

def run_cmd(
    args: list[str], cwd: Path | None = None, env: dict[str, str | None] | None = None,
    stdin_text: str | None = None, timeout: int | None = None,
) -> subprocess.CompletedProcess[str]:
    if env is not None:
        merged = {k: v for k, v in os.environ.items() if k not in env or env[k] is not None}
        merged.update({k: v for k, v in env.items() if v is not None})
    else:
        merged = os.environ
    return subprocess.run(
        args, cwd=str(cwd) if cwd else None, env=merged,
        input=stdin_text, text=True, capture_output=True, timeout=timeout,
    )

def git_out(repo: Path, *args: str) -> str:
    r = run_cmd(["git", *args], cwd=repo)
    return r.stdout.strip() if r.returncode == 0 else ""

def git_root(cwd: Path | None = None) -> Path:
    r = run_cmd(["git", "rev-parse", "--show-toplevel"], cwd=cwd)
    if r.returncode != 0:
        halt("NOT_A_GIT_REPO", stderr=r.stderr.strip())
    return Path(r.stdout.strip()).resolve()

# Four-root layout (INV-4): SHARED=<common>/dev-loop, LOCAL=<git-dir>/dev-loop, VIEW=<top>/.devloop/.runtime, LEGACY=<top>/.trellis/.runtime/dev-loop
_LEGACY_RUNTIME_REL = ".trellis/.runtime"
_LEGACY_RT_REL = f"{_LEGACY_RUNTIME_REL}/dev-loop"
_ROOT: Path | None = None
_LAYOUT: str | None = None

@functools.lru_cache(maxsize=None)
def _layout_cached(repo_key: str) -> tuple[Path, Path, Path]:
    p = Path(repo_key)
    top_s = git_out(p, "rev-parse", "--show-toplevel")
    top = Path(top_s).resolve() if top_s else p.resolve()
    gdir_s = git_out(p, "rev-parse", "--git-dir")
    cdir_s = git_out(p, "rev-parse", "--git-common-dir")
    gdir = (p / gdir_s).resolve() if gdir_s else (top / ".git").resolve()
    cdir = (p / cdir_s).resolve() if cdir_s else gdir
    return cdir, gdir, top

def layout(repo: Path) -> tuple[Path, Path, Path]:
    """Immutable resolved (common_dir, git_dir, toplevel) for `repo`."""
    return _layout_cached(str(repo.resolve()))

def shared_dir(repo: Path) -> Path:
    return layout(repo)[0] / "dev-loop"

def wt_dir(repo: Path) -> Path:
    return layout(repo)[1] / "dev-loop"

def view_dir(repo: Path) -> Path:
    return layout(repo)[2] / VIEW_REL

def legacy_dir(repo: Path) -> Path:
    return layout(repo)[2] / _LEGACY_RT_REL

def bind_root(root: Path, mode: str) -> Path:
    global _ROOT, _LAYOUT
    _ROOT, _LAYOUT = root, mode
    return root

def bind_run(repo: Path, run_id: str) -> Path:
    """Idempotently locate `run_id` in SHARED then LEGACY and bind `_ROOT` / `_LAYOUT`."""
    s = shared_dir(repo)
    if (s / "runs" / f"{run_id}.json").is_file():
        return bind_root(s, "native")
    lg = legacy_dir(repo)
    if (lg / "runs" / f"{run_id}.json").is_file():
        return bind_root(lg, "legacy")
    halt("RUN_NOT_FOUND", run_id=run_id)

def rt_dir(repo: Path) -> Path:
    assert _ROOT is not None, "rt_dir() called before bind_run() / bind_root()"
    return _ROOT

def is_native_layout(state: dict[str, Any] | None = None) -> bool:
    if state is not None and state.get("layout"):
        return state["layout"] == "native"
    return _LAYOUT == "native"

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

def atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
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
    atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")

class RepoLock:
    """Per-worktree non-blocking lock at LOCAL/wt.flock. Always acquired before SharedLock."""
    def __init__(self, repo: Path):
        self.path = wt_dir(repo) / "wt.flock"
        self._fh = None

    def __enter__(self) -> "RepoLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self.path, "a+", encoding="utf-8")
        try:
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self._fh.close()
            self._fh = None
            halt("WORKTREE_LOCKED")
        return self

    def __exit__(self, *_: Any) -> None:
        if self._fh is not None:
            try:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            finally:
                self._fh.close()
                self._fh = None

_SHARED_LOCKS: dict[Path, list[Any]] = {}

class SharedLock:
    """Per-repo blocking lock at SHARED/repo.flock; reentrant within one process to avoid self-deadlock."""
    def __init__(self, repo: Path):
        self.path = (shared_dir(repo) / "repo.flock").resolve()

    def __enter__(self) -> "SharedLock":
        rec = _SHARED_LOCKS.get(self.path)
        if rec is not None:
            rec[0] += 1
            return self
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+", encoding="utf-8")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        except Exception:
            fh.close()
            raise
        _SHARED_LOCKS[self.path] = [1, fh]
        return self

    def __exit__(self, *_: Any) -> None:
        rec = _SHARED_LOCKS.get(self.path)
        if rec is None:
            return
        rec[0] -= 1
        if rec[0] <= 0:
            _SHARED_LOCKS.pop(self.path, None)
            fh = rec[1]
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            finally:
                fh.close()

def read_lease_at(p: Path) -> dict[str, Any] | None:
    if not p.exists():
        return None
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {"corrupt": True}
    except Exception:
        return {"corrupt": True}

def local_lease_path(repo: Path) -> Path:
    return wt_dir(repo) / "active-run.json"

def legacy_lease_path(repo: Path) -> Path:
    return legacy_dir(repo) / "active-run.json"

def active_lease_path(repo: Path, layout_mode: str | None = None) -> Path:
    mode = layout_mode or _LAYOUT
    assert mode in ("native", "legacy"), f"active_lease_path() requires bound layout, got {mode!r}"
    return local_lease_path(repo) if mode == "native" else legacy_lease_path(repo)

def read_lease(repo: Path, layout_mode: str | None = None) -> dict[str, Any] | None:
    return read_lease_at(active_lease_path(repo, layout_mode))

def any_existing_lease(repo: Path) -> dict[str, Any] | None:
    """Only `cmd_start` checks both roots so a new run never collides with an active native or legacy run."""
    return read_lease_at(local_lease_path(repo)) or read_lease_at(legacy_lease_path(repo))

_RUN_ID_DIR_RE = re.compile(r"^dl-[A-Za-z0-9._-]+$")

def safe_remove_rt_run(repo: Path, run_id: str, *, is_legacy: bool) -> None:
    """Safely remove `<rt_root>/<run_id>` without traversing symlinked `.trellis`/`.runtime` ancestors or escaping root."""
    if not _RUN_ID_DIR_RE.fullmatch(run_id):
        return
    top = layout(repo)[2]
    if is_legacy:
        cur = top
        for seg in Path(_LEGACY_RT_REL).parts:
            cur = cur / seg
            if cur.is_symlink() or not cur.is_dir():
                return
        root = cur
        root_real = root.resolve()
        if not root_real.is_relative_to(top):
            return
    else:
        root = shared_dir(repo)
        if root.is_symlink() or not root.is_dir():
            return
        root_real = root.resolve()
        if not root_real.is_relative_to(layout(repo)[0]):
            return
    rdir = root / run_id
    if rdir.is_symlink():
        try:
            rdir.unlink()
        except FileNotFoundError:
            pass
        return
    if not rdir.exists():
        return
    if not rdir.resolve().is_relative_to(root_real):
        return
    shutil.rmtree(rdir, ignore_errors=True)

def _cleanup_dangling_run_artifacts(repo: Path, rid: str, *, is_local: bool) -> None:
    safe_remove_rt_run(repo, rid, is_legacy=not is_local)
    if is_local:
        safe_remove_view_run(repo, rid)

def is_dangling_start_lease(repo: Path, lease: dict[str, Any] | None) -> bool:
    """True when a non-corrupt lease names a run_id whose state file does not exist in SHARED or LEGACY
    (only possible after SIGKILL between lease write and initial save_state in cmd_start)."""
    if not isinstance(lease, dict) or lease.get("corrupt"):
        return False
    rid = lease.get("run_id")
    if not isinstance(rid, str) or not rid or "/" in rid or "\\" in rid or rid in (".", ".."):
        return False
    return not (shared_dir(repo) / "runs" / f"{rid}.json").is_file() and not (legacy_dir(repo) / "runs" / f"{rid}.json").is_file()

def reap_dangling_start_lease(repo: Path, only_run_id: str | None = None) -> str | None:
    """Reap dangling cmd_start lease(s) while holding RepoLock(repo) and SharedLock(repo). Returns reaped run_id if any."""
    reaped: str | None = None
    for lp, is_local in ((local_lease_path(repo), True), (legacy_lease_path(repo), False)):
        lease = read_lease_at(lp)
        if not is_dangling_start_lease(repo, lease):
            continue
        rid = str(lease["run_id"])
        if only_run_id is not None and rid != only_run_id:
            continue
        _cleanup_dangling_run_artifacts(repo, rid, is_local=is_local)
        try:
            lp.unlink()
        except FileNotFoundError:
            pass
        reaped = rid
    return reaped

def assert_lease(repo: Path, run_id: str) -> None:
    bind_run(repo, run_id)
    lease = read_lease(repo)
    if not lease or lease.get("run_id") != run_id:
        halt("ACTIVE_RUN_LEASE_MISMATCH", run_id=run_id, lease=lease)

def harness_item_key(item: dict[str, Any]) -> str:
    return "harness-item:" + hashlib.sha256(json.dumps([item["path"], item["candidate"]]).encode()).hexdigest()[:12]

def backfill_harness_item_approvals(task: dict[str, Any]) -> None:
    """Inherit per-item harness approvals from a persisted whole-set `harness:<digest>` approval before upgrade recomputation."""
    old_har = task.get("harness")
    ap = task.get("approvals")
    if not isinstance(old_har, dict) or not isinstance(ap, dict):
        return
    old_d = old_har.get("digest")
    old_rec = ap.get(f"harness:{old_d}") if old_d else None
    if not isinstance(old_rec, dict):
        return
    for it in old_har.get("drift") or []:
        if isinstance(it, dict) and "path" in it and "candidate" in it:
            ap.setdefault(harness_item_key(it), old_rec)

def unapproved_harness_items(har: dict[str, Any] | None, approvals: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(har, dict) or not har.get("digest"):
        return []
    ap = approvals or {}
    if f"harness:{har['digest']}" in ap:
        return []
    return [it for it in (har.get("drift") or []) if harness_item_key(it) not in ap]

def harness_approval_quotes(har: dict[str, Any] | None, approvals: dict[str, Any] | None) -> str | None:
    if not isinstance(har, dict) or not har.get("digest"):
        return None
    ap = approvals or {}
    direct = (ap.get(f"harness:{har['digest']}") or {}).get("user_said")
    if direct:
        return str(direct)
    quotes = list(dict.fromkeys(
        str(q) for it in (har.get("drift") or [])
        if (q := (ap.get(harness_item_key(it)) or {}).get("user_said"))
    ))
    return "; ".join(quotes) if quotes else None

def load_state(repo: Path, run_id: str, allow_old_rev: bool = False) -> dict[str, Any]:
    bind_run(repo, run_id)
    p = rt_dir(repo) / "runs" / f"{run_id}.json"
    if not p.exists():
        halt("RUN_NOT_FOUND", run_id=run_id)
    state = json.loads(p.read_text(encoding="utf-8"))
    # Non-destructive upgrade defaults for in-flight v3 / legacy runs
    state.setdefault("layout", _LAYOUT or "legacy")
    state.setdefault("task_seq", max(1, len(state.get("completed_tasks") or []) + 1))
    state.setdefault("stats_written", state.get("status") != "active")
    state.setdefault("pending_stats", [])
    state.setdefault("allow_same_family_model", False)
    if isinstance(state.get("task"), dict):
        task = state["task"]
        task.setdefault("task_uid", f"t{state['task_seq']}")
        task.setdefault("task_ref", task.get("task_dir"))
        task.setdefault("contract_mode", "dir")
        task.setdefault("finish_mode", "trellis")
        task.setdefault("p2_reviewed_fp", None)
        task.setdefault("schema_halted", None)
        task.setdefault("round_extensions", 0)
        p2_slots = task.get("p2_slots") or []
        # Legacy runs with all P2 replies ingested could already be implementing.
        legacy_p2_done = bool(p2_slots) and all(
            task["slots"][s].get("p2_done") and "p2_round" not in task["slots"][s] for s in p2_slots
        )
        for name, slot in task["slots"].items():
            slot.setdefault("p2_round", 2 if legacy_p2_done and name in p2_slots else int(slot.get("p2_done", False)))
            slot.setdefault("p2_round_cap", 2)
            slot.setdefault("p2_snap", None)
            slot.setdefault("p2_fp", task["p2_reviewed_fp"] if slot.get("p2_done") else None)
        state.setdefault("authorized_task_dirs", [task["task_dir"]] + list(state.get("queue") or []))
        if is_v4(state):
            for k, v in V4_TASK_DEFAULTS.items():
                task.setdefault(k, json.loads(json.dumps(v)))
            backfill_harness_item_approvals(task)
    if is_v4(state) and not rev2(state) and not allow_old_rev:
        # v4 rev1 was an unreleased phase-1 build: read-only peek and abort are the only supported operations.
        halt("POLICY_REV_UNSUPPORTED", policy_rev=state.get("policy_rev"), recovery=f"loop.py finish-run --run {run_id} --abort")
    return state

V4_TASK_DEFAULTS: dict[str, Any] = {
    "p2_credential": None, "plan_advice": [], "advice": [], "budgets": {}, "metrics": {}, "terminal_state": None,
    "product_diff": None, "split": None, "split_parent": None, "sensitive_scope": {"globs": [], "cli": [], "errors": []},
    "manifest": None, "manifest_meta": {"present": False, "explicit_pytest": False},
    "acceptance": None, "acceptance_pre": None, "check_sources": {}, "attempt": 0, "suppression": None,
    "harness": None, "shortcuts": [], "followups": [], "p2_split_rework_used": 0, "batch_rework_granted": {}, "plan_snap_seq": 0,
    "task_ref": None, "contract_mode": "dir", "finish_mode": "trellis", "contract_fp": None, "free_rework_from": None, "roster_selection": None,
    "verify_rev": 0, "active_verify": [], "auto_rounds": 0, "p4_progress_rev": 0, "p4_round_open_counts": {},
    "council_rev": 0, "p4_slots": None, "sensitive_audit_notice": [], "hook_recoveries": 0,
    "hook_recovery_tree": None, "terminal_reason": None,
}

def is_v4(state: dict[str, Any]) -> bool:
    return int(state.get("schema_version") or 3) >= 4

def rev2(state: dict[str, Any]) -> bool:
    return is_v4(state) and int(state.get("policy_rev") or 1) >= POLICY_REV

def auth_dirs(state: dict[str, Any]) -> list[str]:
    """Git-authorized task dirs (empty for ephemeral/goal runs; load_state backfills legacy states)."""
    return list(state.get("authorized_task_dirs") or [])

def task_ref(task: dict[str, Any]) -> str:
    return task.get("task_ref") or task["task_dir"]

def contract_mode(task: dict[str, Any]) -> str:
    return task.get("contract_mode") or "dir"

def finish_mode(task: dict[str, Any]) -> str:
    return task.get("finish_mode") or "trellis"

def frozen_contract_fp(task: dict[str, Any]) -> str | None:
    return (task.get("p2_credential") or {}).get("plan_fp") or task.get("contract_fp")

def task_root_of(task_dir: str) -> str | None:
    norm = task_dir.replace("\\", "/").strip().rstrip("/")
    for root in sorted(policy.ALL_TASK_ROOTS, key=len, reverse=True):
        if norm.startswith(root + "/"):
            return root
    return None

def derive_contract_meta(repo: Path, task_dir: str, user_request: dict[str, Any] | None = None) -> tuple[str, str, str]:
    """Return (contract_mode, task_ref, finish_mode) from a normalized repo-relative `task_dir`."""
    if is_under_any(task_dir, [policy.EPHEMERAL_ROOT]):
        slug = task_dir[len(policy.EPHEMERAL_ROOT) + 1:]
        return "ephemeral", f"ephemeral:{slug}", "native"
    if task_dir.startswith(VIEW_REL + "/") and task_dir.endswith("/contract"):
        sha12 = str((user_request or {}).get("sha256") or "")[:12] or "unknown"
        return "goal", f"goal:{sha12}", "native"
    fmode = "trellis" if (task_dir.startswith(".trellis/tasks/") and (repo / ".trellis" / "scripts" / "task.py").is_file()) else "native"
    return "dir", task_dir, fmode

CONTRACT_AND_META_DOCS = (*policy.P2_CONTRACT_DOCS, *policy.P2_ADVICE_DOCS, "task.json")

def safe_task_dir(repo: Path, task_dir: str) -> tuple[Path | None, str | None]:
    """Verify `task_dir` and every component under `repo` are non-symlink directories resolving inside `repo`."""
    repo_real = repo.resolve()
    cur = repo
    for part in Path(task_dir).parts:
        cur = cur / part
        if cur.is_symlink():
            return None, f"{cur.relative_to(repo).as_posix()}: symlinked task path is not allowed"
    td = repo / task_dir
    if not td.is_dir():
        return None, f"{task_dir}: task dir missing or not a directory"
    td_real = td.resolve()
    if not td_real.is_relative_to(repo_real):
        return None, f"{task_dir}: resolves outside repository"
    return td_real, None

def safe_task_file(repo: Path, task_dir: str, name: str) -> tuple[Path | None, str | None]:
    """Verify `<task_dir>/<name>` is absent or a regular non-symlink file resolving inside `<task_dir>`."""
    td_real, td_err = safe_task_dir(repo, task_dir)
    if td_err or td_real is None:
        return None, td_err
    p = repo / task_dir / name
    if p.is_symlink():
        return None, f"{task_dir}/{name}: symlink is not allowed"
    if not p.exists():
        return None, None
    if not p.is_file():
        return None, f"{task_dir}/{name}: not a regular file"
    p_real = p.resolve()
    if not p_real.is_relative_to(td_real):
        return None, f"{task_dir}/{name}: resolves outside task dir"
    return p, None

def safe_repo_file(repo: Path, rel: str) -> tuple[Path | None, str | None]:
    """Verify `rel` is absent or a regular non-symlink file with no symlink path components under `repo`."""
    norm = policy.norm_path(rel)
    if not norm or norm.startswith("/") or ".." in norm.split("/"):
        return None, f"{rel!r}: invalid repo-relative path"
    cur = repo
    for part in Path(norm).parts:
        cur = cur / part
        if cur.is_symlink():
            return None, f"{norm}: symlink is not allowed"
    p = repo / norm
    if not p.exists():
        return None, None
    if not p.is_file():
        return None, f"{norm}: not a regular file"
    if not p.resolve().is_relative_to(repo.resolve()):
        return None, f"{norm}: resolves outside repository"
    return p, None

def validate_contract_files(repo: Path, task_dir: str, names: tuple[str, ...] = CONTRACT_AND_META_DOCS) -> list[str]:
    """Return error strings for any symlinked or escaping contract/advice/meta files under `task_dir`."""
    td_real, td_err = safe_task_dir(repo, task_dir)
    if td_err or td_real is None:
        return [td_err or f"{task_dir}: invalid task dir"]
    errs: list[str] = []
    for name in names:
        _, err = safe_task_file(repo, task_dir, name)
        if err:
            errs.append(err)
    return errs

def snapshot_contract_to_shared(repo: Path, run_id: str, task_uid: str, task_dir: str) -> None:
    """Copy off-tree contract docs into SHARED/<run>/<uid>/contract/ so evidence survives VIEW cleanup."""
    if errs := validate_contract_files(repo, task_dir):
        halt("INVALID_CONTRACT_FILE", task_dir=task_dir, errors=errs)
    dst = rt_dir(repo) / run_id / task_uid / "contract"
    for name in CONTRACT_AND_META_DOCS:
        sp, _ = safe_task_file(repo, task_dir, name)
        if sp is not None:
            atomic_write_bytes(dst / name, sp.read_bytes())
        elif (dst / name).exists():
            (dst / name).unlink()

def save_state(repo: Path, state: dict[str, Any]) -> None:
    if _ACTIVE_WAIVE_GUARD is not None and not _ACTIVE_WAIVE_GUARD.get("saved"):
        if not _ACTIVE_WAIVE_GUARD.get("final_verified"):
            _verify_waive_plan_fp(repo, state, state_plan_fp(repo, state), _ACTIVE_WAIVE_GUARD)
            _ACTIVE_WAIVE_GUARD["final_verified"] = True
    if rev2(state) and isinstance(state.get("task"), dict) and (errs := kernel.check_invariants(state["task"])):
        _EVENTS.clear()  # nothing from this command may reach the state file or the event log
        halt("KERNEL_INVARIANT_VIOLATED", violations=errs)
    state["updated_at"] = iso_now()
    atomic_json(rt_dir(repo) / "runs" / f"{state['run_id']}.json", state)
    flush_events()
    if _ACTIVE_WAIVE_GUARD is not None:
        _ACTIVE_WAIVE_GUARD["saved"] = True

_EVENTS: list[tuple[Path, dict[str, Any]]] = []
_ACTIVE_WAIVE_GUARD: dict[str, Any] | None = None

def log_event(repo: Path, state: dict[str, Any], kind: str, **data: Any) -> None:
    """Append-only audit trail: runs/<run_id>.events.jsonl. Buffered until the state that produced it is saved,
    so a halt mid-command never leaves orphan events."""
    rec = {"ts": iso_now(), "run_id": state["run_id"], "task_uid": (state.get("task") or {}).get("task_uid"), "kind": kind, **data}
    _EVENTS.append((rt_dir(repo) / "runs" / f"{state['run_id']}.events.jsonl", rec))

def _append_event(p: Path, rec: dict[str, Any]) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

def flush_events() -> None:
    """Called only by save_state: events become durable together with the state that produced them."""
    while _EVENTS:
        _append_event(*_EVENTS.pop(0))

def kstep(repo: Path, state: dict[str, Any], event: dict[str, Any]) -> None:
    try:
        _, effects = kernel.step(state["task"], event)
    except kernel.KernelError as e:
        _EVENTS.clear()
        halt("KERNEL_ERROR", detail=str(e), event=event)
    for e in effects:
        log_event(repo, state, "kernel", **e)

def metric(task: dict[str, Any], key: str, inc: float = 1) -> None:
    m = task.setdefault("metrics", {})
    m[key] = round(m.get(key, 0) + inc, 2)

def sanitize_seg(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", raw).strip("-.")
    if not cleaned or ".." in cleaned:
        raise ValueError(f"Invalid git ref segment: {raw!r}")
    return cleaned

def tracked_view_files(repo: Path) -> list[str]:
    r = run_cmd(["git", "ls-files", "-z", "--", VIEW_REL], cwd=repo)
    return [p for p in r.stdout.split("\0") if p] if r.returncode == 0 else []

def assert_no_tracked_view(repo: Path) -> None:
    if tracked := tracked_view_files(repo):
        halt("RUNTIME_VIEW_TRACKED_FILES", files=tracked, detail=f"{VIEW_REL} must never contain git-tracked files.")

def runtime_gitignored(repo: Path, native: bool = False) -> bool:
    rel = VIEW_REL if native else _LEGACY_RT_REL
    cur = repo
    for part in Path(rel).parts:
        cur = cur / part
        if cur.is_symlink():
            return False
    (repo / rel).mkdir(parents=True, exist_ok=True)
    # Check the directory itself (git cannot re-include files inside an ignored directory) AND `.probe`.
    return (
        run_cmd(["git", "check-ignore", "-q", rel], cwd=repo).returncode == 0
        and run_cmd(["git", "check-ignore", "-q", f"{rel}/.probe"], cwd=repo).returncode == 0
    )

def assert_view_ready(repo: Path) -> None:
    assert_no_tracked_view(repo)
    if not runtime_gitignored(repo, True):
        halt("RUNTIME_VIEW_NOT_IGNORED", detail=f"git check-ignore failed for {VIEW_REL} (check negated .gitignore rules).")

def ensure_view_ignored(repo: Path) -> None:
    """Idempotently ignore /.devloop/.runtime/ via <git-common-dir>/info/exclude (zero .gitignore edits)."""
    with SharedLock(repo):
        assert_no_tracked_view(repo)
        exc = layout(repo)[0] / "info" / "exclude"
        exc.parent.mkdir(parents=True, exist_ok=True)
        rule = f"/{VIEW_REL}/"
        existing = exc.read_text(encoding="utf-8", errors="replace") if exc.is_file() else ""
        if rule not in existing.splitlines():
            prefix = "" if (not existing or existing.endswith("\n")) else "\n"
            atomic_write(exc, existing + prefix + rule + "\n")
        assert_view_ready(repo)

def safe_view_path(repo: Path, *parts: str) -> Path:
    """Return a path strictly inside `view_dir(repo)`, halting if VIEW or any subpath component is a symlink or escapes."""
    top = layout(repo)[2]
    cur = top
    for seg in Path(VIEW_REL).parts:
        cur = cur / seg
        if cur.is_symlink():
            halt("RUNTIME_VIEW_UNSAFE_PATH", path=cur.relative_to(top).as_posix(), detail="symlink in VIEW root")
    vroot = view_dir(repo)
    vroot.mkdir(parents=True, exist_ok=True)
    vroot_real = vroot.resolve()
    if not vroot_real.is_relative_to(top):
        halt("RUNTIME_VIEW_UNSAFE_PATH", path=str(vroot), detail="VIEW root escapes repository")
    cur = vroot
    for raw_part in parts:
        for seg in Path(raw_part).parts:
            if seg in ("", ".", ".."):
                halt("RUNTIME_VIEW_UNSAFE_PATH", path=raw_part, detail="invalid VIEW path segment")
            cur = cur / seg
            if cur.is_symlink():
                halt("RUNTIME_VIEW_UNSAFE_PATH", path=cur.relative_to(top).as_posix(), detail="symlink in VIEW path")
    if cur.exists() and not cur.resolve().is_relative_to(vroot_real):
        halt("RUNTIME_VIEW_UNSAFE_PATH", path=str(cur), detail="VIEW path escapes VIEW root")
    return cur

def safe_remove_view_run(repo: Path, run_id: str) -> None:
    """Safely remove `VIEW/<run_id>` without traversing symlinked `.devloop` / `.devloop/.runtime` ancestors or escaping the worktree."""
    if not run_id or "/" in run_id or "\\" in run_id or run_id in (".", ".."):
        return
    top = layout(repo)[2]
    cur = top
    for seg in Path(VIEW_REL).parts:
        cur = cur / seg
        if cur.is_symlink() or not cur.is_dir():
            return
    vroot_real = cur.resolve()
    if not vroot_real.is_relative_to(top):
        return
    vrun = cur / run_id
    if vrun.is_symlink():
        try:
            vrun.unlink()
        except FileNotFoundError:
            pass
        return
    if not vrun.exists():
        return
    if not vrun.resolve().is_relative_to(vroot_real):
        return
    shutil.rmtree(vrun, ignore_errors=True)

def pending_dirs(state: dict[str, Any]) -> list[str]:
    """Queued task dirs not yet started (OBL-A2-1: always `state['queue']`, never `auth_dirs - {task_dir}`)."""
    return list(state.get("queue") or []) if rev2(state) else []

def list_dirty_paths(repo: Path, v4: bool = False, ignore_dirs: list[str] | None = None) -> list[str]:
    r = run_cmd(["git", "status", "--porcelain=v1", "-z", "-uall"], cwd=repo)
    if r.returncode != 0:
        halt("GIT_STATUS_FAILED", stderr=r.stderr.strip())
    toks, paths, i = r.stdout.split("\0"), [], 0
    while i < len(toks):
        t = toks[i]
        i += 1
        if not t:
            continue
        paths.append(t[3:])
        if ("R" in t[:2] or "C" in t[:2]) and i < len(toks):
            paths.append(toks[i])
            i += 1
    # v4: both decision ledgers are project memory, never task output.
    out = sorted(set(paths) - (set(ledger.LEDGER_RELS) if v4 else set()))
    return [p for p in out if not is_under_any(p, ignore_dirs)] if ignore_dirs else out

def dirty_paths(repo: Path, state: dict[str, Any]) -> list[str]:
    return list_dirty_paths(repo, is_v4(state), pending_dirs(state))

def staged_paths(repo: Path) -> list[str]:
    r = run_cmd(["git", "diff", "--cached", "--name-only", "-z", "--no-renames", "HEAD"], cwd=repo)
    if r.returncode != 0:
        halt("GIT_DIFF_FAILED", stderr=r.stderr.strip())
    return [p for p in r.stdout.split("\0") if p]

def snap_exclude_paths(state: dict[str, Any]) -> list[str]:
    """Raw repo-relative paths excluded from snapshot trees and finish-task commits."""
    paths = [*ledger.LEDGER_RELS, VIEW_REL] if is_v4(state) else []
    paths.extend(pending_dirs(state))
    return list(dict.fromkeys(paths))

def snap_excludes(state: dict[str, Any]) -> list[str]:
    """Git exclude pathspecs for read-only diff/ls-files checks (never passed to `git add`, which rejects ignored excludes)."""
    return [f":(exclude,literal){p}" for p in snap_exclude_paths(state)]

def has_staged_changes(repo: Path, ref: str = "HEAD") -> bool:
    return run_cmd(["git", "diff", "--cached", "--quiet", ref, "--"], cwd=repo).returncode != 0

_PENDING_SAFE_EXTS = {".md", ".jsonl", ".json", ".txt"}
_PENDING_FORBIDDEN_NAMES = {"pytest.ini", ".pytest.ini", "pyproject.toml", "tox.ini", "setup.cfg", "conftest.py",
                            "package.json", "Makefile", "makefile", "GNUmakefile"}
_PENDING_FORBIDDEN_NAMES_LOWER = {n.lower() for n in _PENDING_FORBIDDEN_NAMES}
_HARNESS_GLOBS_LOWER = [g.lower() for g in policy.HARNESS_GLOBS]

def make_pending_inputs(pend_files: dict[str, str | None]) -> dict[str, Any] | None:
    if not pend_files:
        return None
    digest = sha256_hex(json.dumps(sorted(pend_files.items())).encode())[:12]
    return {"count": len(pend_files), "digest": digest, "files": pend_files}

def _path_exists_or_symlink(p: Path) -> bool:
    try:
        return p.exists() or p.is_symlink()
    except OSError:
        return False

def _resolve_with_ancestor(p: Path) -> Path | None:
    """Resolve the deepest existing ancestor of `p` while preserving non-existent tail/globs. Never raises OSError."""
    cur = p
    tail: list[str] = []
    while not _path_exists_or_symlink(cur) and cur != cur.parent:
        tail.append(cur.name)
        cur = cur.parent
    try:
        base = cur.resolve()
    except OSError:
        return None
    return base.joinpath(*reversed(tail)) if tail else base

@functools.lru_cache(maxsize=None)
def _is_case_insensitive_dir(dir_key: str) -> bool:
    p = Path(dir_key)
    swapped = p.name.swapcase()
    if swapped == p.name:
        return sys.platform in ("darwin", "win32")
    try:
        return os.path.samefile(p, p.with_name(swapped))
    except OSError:
        return False

def _rel_via_samefile(cand_p: Path, repo_real: Path) -> str | None:
    """If any existing ancestor of `cand_p` is the same inode as `repo_real` (handles macOS case-insensitivity & links), return the remaining subpath."""
    cur = cand_p
    tail: list[str] = []
    while True:
        try:
            if os.path.samefile(cur, repo_real):
                return "/".join(reversed(tail)) if tail else None
        except OSError:
            pass
        if cur == cur.parent:
            return None
        tail.append(cur.name)
        cur = cur.parent

def _seg_match(name: str, pat: str, ci: bool) -> bool:
    return fnmatch.fnmatchcase(name.lower(), pat.lower()) if ci else fnmatch.fnmatchcase(name, pat)

def _glob_prefix_suffixes(pat_parts: tuple[str, ...], repo_parts: tuple[str, ...], *, ci: bool) -> list[str]:
    """Return repo-relative suffixes for every split where `pat_parts[:k]` can match `repo_parts` (supports `*`, `?`, `[...]`, `**`, and case-insensitivity)."""
    n_p, n_r = len(pat_parts), len(repo_parts)
    if n_p == 0 or n_r == 0 or pat_parts[0] != repo_parts[0]:
        return []
    reach: set[int] = {1}
    for i in range(1, n_r):
        rp = repo_parts[i]
        nxt: set[int] = set()
        seen_zero: set[int] = set(reach)
        stack = list(reach)
        while stack:
            j = stack.pop()
            if j < n_p and pat_parts[j] == "**" and (j + 1) not in seen_zero:
                seen_zero.add(j + 1)
                stack.append(j + 1)
        for j in seen_zero:
            if j >= n_p:
                continue
            pp = pat_parts[j]
            if pp == "**":
                nxt.add(j)
                nxt.add(j + 1)
            elif _seg_match(rp, pp, ci):
                nxt.add(j + 1)
        reach = nxt
        if not reach:
            return []
    final_j: set[int] = set(reach)
    stack = list(reach)
    while stack:
        j = stack.pop()
        if j < n_p and pat_parts[j] == "**" and (j + 1) not in final_j:
            final_j.add(j + 1)
            stack.append(j + 1)
    out: list[str] = []
    for j in sorted(final_j):
        if j < n_p:
            rel = "/".join(pat_parts[j:])
            if rel and rel not in out:
                out.append(rel)
    return out

def _bounded_glob_cands(target_p: Path, s: str, out_cands: list[Path]) -> None:
    """Bounded glob expansion (<=64 matches, <=4 wildcards, no `**`, len<256) so symlink-alias globs like `/tmp/w*/...` or `../../x*/...` resolve cleanly."""
    if "**" in s or len(s) >= 256 or (s.count("*") + s.count("?") + s.count("[")) > 4:
        return
    try:
        matched = False
        for match_s in itertools.islice(glob.iglob(str(target_p)), 64):
            matched = True
            mp = Path(match_s)
            out_cands.append(mp)
            if (rmp := _resolve_with_ancestor(mp)) is not None:
                out_cands.append(rmp)
        if matched:
            return
        cur = target_p
        tail: list[str] = []
        while cur != cur.parent:
            tail.append(cur.name)
            cur = cur.parent
            if not any(ch in str(cur) for ch in "*?["):
                break
            found = list(itertools.islice(glob.iglob(str(cur)), 64))
            if found:
                for match_s in found:
                    mp = Path(match_s).joinpath(*reversed(tail))
                    out_cands.append(mp)
                    if (rmp := _resolve_with_ancestor(mp)) is not None:
                        out_cands.append(rmp)
                return
    except OSError:
        pass

def _to_repo_rels(repo: Path, raw: str) -> list[str]:
    """Return distinct repo-relative representations for `raw` (handles `.`/`..`, `../<wt>/...` re-entry, case variants, parent/alias globs, symlinks, `~`/`$PWD`, and absolute paths)."""
    s = str(raw or "").strip().strip("`\"'").replace("\\", "/")
    if not s:
        return []
    if s.startswith("~/"):
        s = os.path.expanduser(s).replace("\\", "/")
    elif s.startswith(("$PWD/", "${PWD}/")):
        s = s.split("/", 1)[1]
    elif s.startswith(("$HOME/", "${HOME}/")):
        s = f"{os.path.expanduser('~').replace(chr(92), '/')}/{s.split('/', 1)[1]}"
    s = s.split("::", 1)[0]
    s = re.sub(r":\d+(?:[-:]\d+)?$", "", s)
    if not s:
        return []
    repo_real = repo.resolve()
    bases = (repo, repo_real) if repo != repo_real else (repo,)
    ci = _is_case_insensitive_dir(str(repo_real))
    has_glob = any(ch in s for ch in "*?[")
    out: list[str] = []

    def add_rel(rel: str | None) -> None:
        if rel and rel not in (".", "..") and not rel.startswith(("/", "../")) and rel not in out:
            out.append(rel)

    cands: list[Path] = []
    if s.startswith("/"):
        p_norm = Path(os.path.normpath(s))
        cands.append(p_norm)
        if (rp := _resolve_with_ancestor(p_norm)) is not None:
            cands.append(rp)
        if has_glob:
            _bounded_glob_cands(p_norm, s, cands)
    else:
        norm = posixpath.normpath(s)
        if norm not in ("", ".") and not norm.startswith("/") and norm != ".." and not norm.startswith("../"):
            add_rel(norm)
        for base_p in bases:
            joined = Path(os.path.normpath(os.path.join(str(base_p), s)))
            cands.append(joined)
            if (rp := _resolve_with_ancestor(joined)) is not None:
                cands.append(rp)
            if has_glob:
                _bounded_glob_cands(joined, s, cands)
    for cand_p in cands:
        matched_exact = False
        for base_p in bases:
            try:
                add_rel(cand_p.relative_to(base_p).as_posix())
                matched_exact = True
            except ValueError:
                pass
        if not matched_exact:
            add_rel(_rel_via_samefile(cand_p, repo_real))
            if has_glob or ci:
                for base_p in bases:
                    for rel in _glob_prefix_suffixes(cand_p.parts, base_p.parts, ci=ci):
                        add_rel(rel)
    return out

def _to_repo_rel(repo: Path, raw: str) -> str | None:
    rels = _to_repo_rels(repo, raw)
    return rels[0] if rels else None

def _is_under_banned(rel: str | None, banned: list[str], banned_lower: list[str]) -> bool:
    return bool(rel) and (is_under_any(rel, banned) or is_under_any(rel.lower(), banned_lower))

def inspect_pending_queue(repo: Path, expected_head: str, pdirs: list[str]) -> tuple[str | None, str | None, dict[str, Any]]:
    """Option A+ queue guards: A1 (tracked files in pending dirs must equal expected_head via clean temp index,
    immune to assume-unchanged/skip-worktree) & A2 (untracked files are data-only, case-insensitive safe)."""
    if not pdirs:
        return None, None, {}
    specs = [f":(literal){d}" for d in pdirs]
    # A1: use a fresh temporary index seeded from expected_head so assume-unchanged/skip-worktree in the real index cannot mask diffs.
    with tempfile.TemporaryDirectory(prefix="dev-loop-pchk-") as tmp:
        env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
        rt = run_cmd(["git", "read-tree", expected_head], cwd=repo, env=env)
        if rt.returncode != 0:
            return "PENDING_QUEUE_TRACKED_MODIFIED", f"git read-tree on pending queue failed: {rt.stderr.strip()}", {"pending_dirs": pdirs}
        dr = run_cmd(["git", "diff", "--name-only", "-z", expected_head, "--", *specs], cwd=repo, env=env)
    if dr.returncode != 0:
        return "PENDING_QUEUE_TRACKED_MODIFIED", f"git diff on pending queue failed: {dr.stderr.strip()}", {"pending_dirs": pdirs}
    if diff_p := sorted(p for p in dr.stdout.split("\0") if p):
        return (
            "PENDING_QUEUE_TRACKED_MODIFIED",
            f"Tracked files in pending queue dirs differ from {expected_head[:12]}: {diff_p}",
            {"files": diff_p},
        )
    ls_t = run_cmd(["git", "ls-tree", "-r", "--name-only", "-z", expected_head, "--", *specs], cwd=repo)
    if ls_t.returncode != 0:
        return "PENDING_QUEUE_UNSAFE_FILE", f"git ls-tree on pending queue failed: {ls_t.stderr.strip()}", {"pending_dirs": pdirs}
    tracked_at_head = {p for p in ls_t.stdout.split("\0") if p}
    unsafe: list[dict[str, str]] = []
    repo_real = repo.resolve()
    for d in pdirs:
        cur = repo
        for part in Path(d).parts:
            cur = cur / part
            if cur.is_symlink():
                unsafe.append({"path": cur.relative_to(repo).as_posix(), "why": "symlink_dir"})
                break
        else:
            dp = repo / d
            if not dp.exists():
                continue
            if not dp.is_dir():
                if d not in tracked_at_head:
                    unsafe.append({"path": d, "why": "not_a_directory"})
                continue
            for root_s, dirs, files in os.walk(dp, followlinks=False):
                rpath = Path(root_s)
                for dn in list(dirs):
                    sub = rpath / dn
                    if sub.is_symlink():
                        unsafe.append({"path": sub.relative_to(repo).as_posix(), "why": "symlink"})
                        dirs.remove(dn)
                for fn in sorted(files):
                    fp = rpath / fn
                    rel = fp.relative_to(repo).as_posix()
                    if fp.is_symlink():
                        unsafe.append({"path": rel, "why": "symlink"})
                        continue
                    if rel in tracked_at_head:
                        continue
                    if not fp.is_file():
                        unsafe.append({"path": rel, "why": "not_regular_file"})
                        continue
                    if not fp.resolve().is_relative_to(repo_real):
                        unsafe.append({"path": rel, "why": "escapes_repo"})
                        continue
                    if fp.lstat().st_mode & 0o111:
                        unsafe.append({"path": rel, "why": "executable"})
                        continue
                    ext = ("." + fn.rsplit(".", 1)[-1].lower()) if "." in fn else ""
                    if (
                        ext not in _PENDING_SAFE_EXTS
                        or fn.lower() in _PENDING_FORBIDDEN_NAMES_LOWER
                        or bool(policy.match_globs([rel], policy.HARNESS_GLOBS))
                        or bool(policy.match_globs([rel.lower()], _HARNESS_GLOBS_LOWER))
                    ):
                        unsafe.append({"path": rel, "why": "disallowed_file_type_or_name"})
    if unsafe:
        return (
            "PENDING_QUEUE_UNSAFE_FILE",
            f"Untracked pending queue dirs may only contain non-executable data files ({sorted(_PENDING_SAFE_EXTS)}): {unsafe[:10]}",
            {"files": unsafe},
        )
    return None, None, {}

def collect_pending_files(repo: Path, pdirs: list[str]) -> dict[str, str | None]:
    """Option A+ rule A4: deterministic disk sha256 map of all regular files under `pending_dirs`."""
    if not pdirs:
        return {}
    out: dict[str, str | None] = {}
    for d in pdirs:
        dp = repo / d
        if not dp.is_dir() or dp.is_symlink():
            continue
        for root_s, dirs, files in os.walk(dp, followlinks=False):
            rpath = Path(root_s)
            dirs[:] = sorted(dn for dn in dirs if not (rpath / dn).is_symlink())
            for fn in sorted(files):
                fp = rpath / fn
                if fp.is_symlink() or not fp.is_file():
                    continue
                out[fp.relative_to(repo).as_posix()] = file_sha(fp)
    return out

def pending_check_conflicts(
    repo: Path, state: dict[str, Any], checks: list[dict[str, Any]] | None = None,
    acc: dict[str, Any] | None = None, results: list[dict[str, Any]] | None = None,
) -> list[dict[str, str]]:
    """Option A+ rule A3: checks, manifest pytest launcher, acceptance files, and pytest probes must never reference pending dirs or ledgers."""
    if not rev2(state):
        return []
    pdirs = pending_dirs(state)
    banned = [*pdirs, *ledger.LEDGER_RELS]
    banned_lower = [b.lower() for b in banned]
    task = state["task"]
    eff_checks = required_checks(task) if checks is None else checks
    cmds = list(dict.fromkeys([*(c["cmd"] for c in eff_checks), *manifest_verify_cmds(task)]))
    runner = list((task.get("manifest") or {}).get("pytest") or policy.DEFAULT_PYTEST)
    if runner:
        cmds.append(" ".join(shlex.quote(tok) for tok in runner))
    conflicts: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def add(source: str, path: str) -> None:
        key = (source, path)
        if key not in seen:
            seen.add(key)
            conflicts.append({"source": source, "path": path})

    def check_token(source: str, raw: str) -> None:
        for rel in _to_repo_rels(repo, raw):
            if _is_under_banned(rel, banned, banned_lower):
                add(source, rel)

    for tok in runner:
        check_token("pytest_runner", tok)
        if "=" in tok:
            check_token("pytest_runner", tok.split("=", 1)[1])

    if cmds:
        exact, globs = policy.harness_command_specs(cmds)
        for p in sorted(exact | policy.registered_paths(cmds)):
            check_token("command", p)
        # Also inspect raw shell words (incl. nested `sh -c '...'` words, absolute paths, `../<wt>/` re-entry, and `flag=path`).
        extra_globs: set[str] = set()
        for cmd in cmds:
            raw_words = list(policy._shell_words(cmd))
            nested_words: list[str] = []
            for w in raw_words:
                nested_words.append(w)
                if any(ch in w for ch in " \t\n;&|"):
                    nested_words.extend(policy._shell_words(w))
            for w in nested_words:
                for part in (w, w.split("=", 1)[1]) if "=" in w else (w,):
                    check_token("command", part)
                    if any(ch in part for ch in "*?["):
                        for g_rel in _to_repo_rels(repo, part):
                            extra_globs.add(g_rel)
        all_globs = set(globs) | extra_globs
        if all_globs:
            for g in sorted(all_globs):
                check_token("command_glob", g)
            candidates: set[str] = set(collect_pending_files(repo, pdirs)) | set(ledger.LEDGER_RELS)
            ls = run_cmd(["git", "ls-tree", "-r", "--name-only", "-z", task["base_sha"]], cwd=repo)
            if ls.returncode == 0:
                candidates.update(p for p in ls.stdout.split("\0") if p and _is_under_banned(p, banned, banned_lower))
            cand_list = sorted(candidates)
            for p in sorted(policy.expand_harness_globs(cmds, cand_list)):
                check_token("command_glob", p)
            if extra_globs:
                for p in policy.match_globs(cand_list, sorted(extra_globs)):
                    check_token("command_glob", p)
                for p in policy.match_globs([c.lower() for c in cand_list], sorted(g.lower() for g in extra_globs)):
                    check_token("command_glob", p)
    eff_acc = task.get("acceptance") if acc is None else acc
    if eff_acc:
        for p in sorted((eff_acc.get("files") or {}).keys()):
            check_token("acceptance_file", p)
        for it in eff_acc.get("items") or []:
            if it.get("kind") == "red":
                for n in it.get("nodeids") or []:
                    check_token("acceptance_red", n.split("::", 1)[0])
    for r in results or []:
        if r.get("kind") == "pytest":
            pr = r.get("probe") or {}
            for p in sorted(set(pr.get("files") or ()) | set(pr.get("shadow") or ())):
                check_token("pytest_probe", p)
    return conflicts

def compute_snapshot_tree(
    repo: Path, expected_head: str, v4: bool = False, *, native: bool = False,
    exclude_paths: list[str] | None = None, pending_dirs: list[str] | None = None,
) -> tuple[str | None, str | None]:
    head = git_out(repo, "rev-parse", "HEAD")
    if head != expected_head:
        return None, f"HEAD mismatch: expected {expected_head}, got {head}"
    if has_staged_changes(repo, expected_head):
        return None, "Real git index has staged changes relative to expected HEAD."
    if native:
        assert_no_tracked_view(repo)
    if not runtime_gitignored(repo, native):
        return None, f"{VIEW_REL if native else _LEGACY_RUNTIME_REL}/ is NOT gitignored."
    p_reason, p_detail, _ = inspect_pending_queue(repo, expected_head, list(pending_dirs or []))
    if p_reason:
        return None, f"{p_reason}: {p_detail}"
    excl_paths = list(exclude_paths) if exclude_paths is not None else (list(ledger.LEDGER_RELS) if v4 else [])
    cmds = [["git", "read-tree", expected_head], ["git", "add", "-A", "--", "."]]
    if excl_paths:
        # `git add -A -- . :(exclude)<ignored>` fails in git when <ignored> is in info/exclude; reset restores base entries cleanly.
        cmds.append(["git", "reset", "-q", expected_head, "--", *(f":(literal){p}" for p in excl_paths)])
    with tempfile.TemporaryDirectory(prefix="dev-loop-idx-") as tmp:
        env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
        for cmd in cmds:
            r = run_cmd(cmd, cwd=repo, env=env)
            if r.returncode != 0:
                return None, f"{' '.join(cmd)} failed: {r.stderr.strip()}"
        r3 = run_cmd(["git", "write-tree"], cwd=repo, env=env)
        return (r3.stdout.strip(), None) if r3.returncode == 0 else (None, r3.stderr.strip())

def snap_tree(repo: Path, state: dict[str, Any], expected_head: str | None = None) -> tuple[str | None, str | None]:
    return compute_snapshot_tree(
        repo, expected_head or state["task"]["base_sha"], is_v4(state),
        native=is_native_layout(state), exclude_paths=snap_exclude_paths(state), pending_dirs=pending_dirs(state),
    )

V3_PLAN_DOCS = ("prd.md", "design.md", "implement.md", "implement.jsonl", "check.jsonl")

def _dir_symlink_marker(repo: Path, rel_dir: str) -> bytes | None:
    """Non-halting symlink/escape marker for `rel_dir` and its ancestors under `repo` (I2)."""
    cur = repo
    for part in Path(rel_dir).parts:
        cur = cur / part
        if cur.is_symlink():
            return f"DIRLINK\0{cur.relative_to(repo).as_posix()}\0".encode() + os.readlink(cur).encode("utf-8", "surrogateescape") + b"\0"
    td = repo / rel_dir
    if td.exists() and not td.resolve().is_relative_to(repo.resolve()):
        return f"DIRESCAPE\0{rel_dir}\0".encode()
    return None

def plan_hasher(base: Path, names: tuple[str, ...] = V3_PLAN_DOCS) -> Any:
    h = hashlib.sha256()
    for name in names:
        p = base / name
        if p.is_symlink():
            h.update(name.encode() + b"\0L\0" + os.readlink(p).encode("utf-8", "surrogateescape") + b"\0")
        elif p.is_file():
            h.update(name.encode() + b"\0" + p.read_bytes() + b"\0")
        elif p.is_dir():
            h.update(name.encode() + b"\0D\0")
    return h

def compute_plan_fp(repo: Path, task_dir_rel: str, v4: bool = False) -> str:
    # I2: never follow a symlinked task_dir or ancestor when hashing contract docs; hash the symlink marker instead.
    if marker := _dir_symlink_marker(repo, task_dir_rel):
        return ("plan4-" if v4 else "plan-") + hashlib.sha256(marker).hexdigest()[:32]
    # v4 binds only the contract surface; implement.md/jsonl edits are advice-level and never revoke a P2 pass.
    if v4:
        return "plan4-" + plan_hasher(repo / task_dir_rel, policy.P2_CONTRACT_DOCS).hexdigest()[:32]
    return "plan-" + plan_hasher(repo / task_dir_rel).hexdigest()[:32]

def state_plan_fp(repo: Path, state: dict[str, Any]) -> str:
    return compute_plan_fp(repo, state["task"]["task_dir"], is_v4(state))

def matches_plan_fp(repo: Path, task_dir: str, fingerprint: str | None, current: str) -> bool:
    if fingerprint == current:
        return True
    if current.startswith("plan4-") or _dir_symlink_marker(repo, task_dir):
        return False
    # In-flight v3 replies still echo the fingerprint that included task.json.
    base = repo / task_dir
    metadata = base / "task.json"
    if not fingerprint or metadata.is_symlink() or not metadata.is_file():
        return False
    h = plan_hasher(base)
    h.update(b"task.json\0" + metadata.read_bytes() + b"\0")
    return fingerprint == "plan-" + h.hexdigest()[:32]

def diff_files(repo: Path, from_tree: str | None, to_tree: str | None) -> tuple[list[str] | None, str | None]:
    """Fail closed: (None, err) when the diff cannot be computed, never a silent empty change set."""
    if not from_tree or not to_tree:
        return None, f"missing tree ({from_tree!r}..{to_tree!r})"
    r = run_cmd(["git", "diff", "--name-only", "--no-renames", "-z", "--no-ext-diff", "--no-textconv", from_tree, to_tree, "--"], cwd=repo)
    if r.returncode != 0:
        return None, f"git diff failed (rc={r.returncode}): {r.stderr.strip()}"
    return [p for p in r.stdout.split("\0") if p], None

def diff_line_delta(repo: Path, from_tree: str, to_tree: str, exclude_dirs: list[str] | None = None) -> tuple[int | None, str | None]:
    excl = [f":(exclude){d}" for d in exclude_dirs or []]
    r = run_cmd(["git", "diff", "--numstat", "--no-renames", "--no-ext-diff", "--no-textconv", from_tree, to_tree, "--", ".", *excl], cwd=repo)
    if r.returncode != 0:
        return None, f"git diff --numstat failed (rc={r.returncode}): {r.stderr.strip()}"
    total = 0
    for line in r.stdout.splitlines():
        a, d, *_ = line.split("\t") + ["", ""]
        total += (int(a) if a.isdigit() else 0) + (int(d) if d.isdigit() else 0)
    return total, None

def product_files(files: list[str] | None, task_dirs: list[str], checks: list[str]) -> list[str] | None:
    """Drop task-dir docs (never shown to code reviewers) but keep registered check scripts."""
    keep = policy.registered_paths(checks)
    return None if files is None else [p for p in files if not is_under_any(p, task_dirs) or p in keep]

def base_ledger(repo: Path, task: dict[str, Any]) -> list[dict[str, Any]]:
    """Read both legacy and new ledger paths exclusively from `base_sha` (never consult the working tree)."""
    out: list[dict[str, Any]] = []
    for rel in ledger.LEDGER_RELS:
        r = run_cmd(["git", "show", f"{task['base_sha']}:{rel}"], cwd=repo)
        if r.returncode == 0:
            out.extend(ledger.parse(r.stdout))
    return out

def git_has(repo: Path, rev: str, path: str) -> bool:
    return bool(path) and run_cmd(["git", "cat-file", "-e", f"{rev}:{path}"], cwd=repo).returncode == 0

def pin_tree_ref(repo: Path, run_id: str, task_uid: str, tree: str, ns: str = "refs/dev-loop") -> str:
    ref = f"{ns}/{sanitize_seg(run_id)}/{sanitize_seg(task_uid)}/{tree[:12]}"
    r = run_cmd(["git", "update-ref", ref, tree], cwd=repo)
    if r.returncode != 0:
        halt("PIN_REF_FAILED", stderr=r.stderr.strip())
    return ref

def cleanup_refs(repo: Path, run_id: str, task_uid: str | None = None) -> int:
    pref = f"refs/dev-loop/{sanitize_seg(run_id)}/" + (f"{sanitize_seg(task_uid)}/" if task_uid else "")
    r = run_cmd(["git", "for-each-ref", "--format=%(refname)", pref], cwd=repo)
    return sum(
        1 for ref in (r.stdout.splitlines() if r.returncode == 0 else [])
        if ref.strip() and run_cmd(["git", "update-ref", "-d", ref.strip()], cwd=repo).returncode == 0
    )


# ---------------------------------------------------------------------------
# rev2 trust core: base manifest, acceptance red-at-base, verification credential, harness + suppression gates
# ---------------------------------------------------------------------------

def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()

def file_sha(p: Path) -> str | None:
    return sha256_hex(p.read_bytes()) if p.is_file() else None

def git_blob(repo: Path, rev: str, path: str) -> bytes | None:
    r = subprocess.run(["git", "show", f"{rev}:{path}"], cwd=str(repo), capture_output=True)
    return r.stdout if r.returncode == 0 else None

def git_text(repo: Path, rev: str, path: str) -> str:
    b = git_blob(repo, rev, path)
    return b.decode("utf-8", "replace") if b is not None else ""

def tree_entries_with_mode(repo: Path, rev: str, paths: list[str]) -> dict[str, tuple[str, str, str]]:
    """{path: (mode, object type, object id)} for exact paths present in `rev`."""
    if not paths:
        return {}
    r = run_cmd(["git", "ls-tree", "-z", rev, "--", *paths], cwd=repo)
    out: dict[str, tuple[str, str, str]] = {}
    for rec in (r.stdout.split("\0") if r.returncode == 0 else []):
        if "\t" in rec:
            meta, path = rec.split("\t", 1)
            mode, typ, oid = meta.split()
            out[path] = (mode, typ, oid)
    return out

def tree_entries(repo: Path, rev: str, paths: list[str]) -> dict[str, tuple[str, str]]:
    """{path: (object type, object id)} for exact paths present in `rev`."""
    return {p: (typ, oid) for p, (_mode, typ, oid) in tree_entries_with_mode(repo, rev, paths).items()}

def load_manifest_with_meta(repo: Path, base_sha: str) -> tuple[dict[str, Any] | None, list[str], dict[str, bool]]:
    if not git_has(repo, base_sha, MANIFEST_REL):
        man, errs = policy.validate_manifest(None)
        return man, errs, {"present": False, "explicit_pytest": False}
    try:
        raw = json.loads(git_text(repo, base_sha, MANIFEST_REL))
    except json.JSONDecodeError as e:
        return None, [f"{MANIFEST_REL}: invalid JSON ({e})"], {"present": True, "explicit_pytest": False}
    man, errs = policy.validate_manifest(raw)
    return man, errs, {"present": True, "explicit_pytest": isinstance(raw, dict) and "pytest" in raw}

def load_manifest(repo: Path, base_sha: str) -> tuple[dict[str, Any] | None, list[str]]:
    man, errs, _ = load_manifest_with_meta(repo, base_sha)
    return man, errs

def declared_untracked_red_files(repo: Path, prd_text: str, base_sha: str) -> set[str]:
    """Repo-relative untracked test files explicitly declared in `red:` acceptance lines (never harness/manifest/task dirs)."""
    items, _ = policy.parse_acceptance(prd_text)
    out: set[str] = set()
    for it in items:
        if it.get("kind") != "red":
            continue
        for n in it.get("nodeids") or []:
            f = n.split("::", 1)[0]
            fp, ferr = safe_repo_file(repo, f)
            if (ferr or fp is None or git_has(repo, base_sha, f)
                    or not match_globs([f], policy.TEST_GLOBS)
                    or match_globs([f], policy.HARNESS_GLOBS)
                    or f == MANIFEST_REL
                    or any(f.startswith(r + "/") for r in policy.ALL_TASK_ROOTS)
                    or f.startswith(VIEW_REL + "/")):
                continue
            out.add(f)
    return out

def red_cmd(item: dict[str, Any]) -> str:
    return "pytest " + " ".join(item["nodeids"])

def acceptance_spec(repo: Path, task: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    prd_p, prd_err = safe_task_file(repo, task["task_dir"], "prd.md")
    if prd_err:
        return {"status": "none", "block_digest": policy.block_digest(""), "items": [], "files": {}, "harness": {}, "base": None}, [prd_err]
    text = prd_p.read_text(encoding="utf-8", errors="replace") if prd_p is not None else ""
    items, errors = policy.parse_acceptance(text)
    files: dict[str, str | None] = {}
    for it in items:
        for n in it.get("nodeids") or []:
            f = n.split("::", 1)[0]
            fp, ferr = safe_repo_file(repo, f)
            if ferr:
                errors.append(f"acceptance: {ferr}")
            elif fp is not None:
                files[f] = file_sha(fp)
            else:
                errors.append(f"acceptance: red test file {f!r} not found")
    harness: dict[str, str | None] = {}
    for f in files:
        parts = f.split("/")[:-1]
        for k in range(len(parts) + 1):
            c = "/".join([*parts[:k], "conftest.py"])
            harness[c] = file_sha(repo / c)
    if files:
        for name in ("pytest.ini", "pyproject.toml", "tox.ini", "setup.cfg"):
            harness[name] = file_sha(repo / name)
    return {"status": "frozen" if items else "none", "block_digest": policy.block_digest(text), "items": items,
            "files": files, "harness": harness, "base": None}, errors

def acc_key(spec: dict[str, Any] | None) -> str:
    """What decides a base re-run: the block, the red test files AND their harness (OBL-A1-1)."""
    s = spec or {}
    return json.dumps([s.get("block_digest"), s.get("files"), s.get("harness")], sort_keys=True)

_IGNORED_SKIP_PARTS = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", ".venv", "venv", "node_modules"}
_IGNORED_HARNESS_EXTS = {".py", ".pyc", ".pyi", ".pth", ".so", ".pyd"}
_IGNORED_HARNESS_NAMES = {"pytest.ini", ".pytest.ini", "pyproject.toml", "tox.ini", "setup.cfg", "conftest.py"}

def ignored_python_files(repo: Path) -> dict[str, str | None]:
    """Git-ignored Python/pytest harness files in `repo` (outside runtime/venv/cache dirs)."""
    r = run_cmd([
        "git", "ls-files", "--others", "--ignored", "--exclude-standard", "-z", "--", ".",
        f":(exclude){_LEGACY_RUNTIME_REL}", f":(exclude){VIEW_REL}",
        ":(exclude)node_modules", ":(exclude)**/node_modules",
        ":(exclude).venv", ":(exclude)venv",
        ":(exclude)__pycache__", ":(exclude)**/__pycache__",
        ":(exclude).pytest_cache", ":(exclude)**/.pytest_cache",
        ":(exclude).mypy_cache", ":(exclude).ruff_cache", ":(exclude).tox",
    ], cwd=repo)
    if r.returncode != 0:
        return {}
    out: dict[str, str | None] = {}
    for p in r.stdout.split("\0"):
        if not p or p.startswith((_LEGACY_RUNTIME_REL + "/", VIEW_REL + "/")):
            continue
        parts = p.split("/")
        if any(seg in _IGNORED_SKIP_PARTS for seg in parts):
            continue
        name = parts[-1]
        ext = ("." + name.rsplit(".", 1)[-1].lower()) if "." in name else ""
        if name in _IGNORED_HARNESS_NAMES or ext in _IGNORED_HARNESS_EXTS:
            out[p] = file_sha(repo / p)
    return out

def harness_snapshot_files(repo: Path, acc: dict[str, Any] | None, results: list[dict[str, Any]]) -> dict[str, str | None]:
    """Disk hashes of static harness candidates, higher-priority shadow slots, and dynamically loaded probe files."""
    if not any(r.get("kind") == "pytest" for r in results):
        return {}
    out: dict[str, str | None] = {p: file_sha(repo / p) for p in sorted(set((acc or {}).get("harness") or ()) | {".pytest.ini"})}
    for r in results:
        if r.get("kind") == "pytest":
            pr = r.get("probe") or {}
            for p, sha in (pr.get("shadow") or {}).items():
                out.setdefault(p, sha)
            for p, sha in (pr.get("files") or {}).items():
                out[p] = sha
    return out

def probe_drifted_files(
    repo: Path, results: list[dict[str, Any]], snapshot: dict[str, str | None] | None = None,
    ignored: dict[str, str | None] | None = None, *, work_sha: str | None = None,
    task_dir: str | None = None, arch_rel: str | None = None, require_snapshot: bool = False,
    allow_legacy_probe: bool = False,
) -> list[str]:
    """Any dynamically observed, shadowed, external, or git-ignored harness file that changed since the recorded run."""
    has_pytest = any(r.get("kind") == "pytest" for r in results)
    if has_pytest and require_snapshot and (snapshot is None or ignored is None):
        return ["<legacy_credential_missing_harness_snapshot>"]
    drifted: set[str] = set()
    archived = bool(work_sha and task_dir and (arch_rel or not (repo / task_dir).exists()))

    def check_repo_path(p: str, expected: str | None) -> None:
        if work_sha and task_dir and is_under_any(p, [task_dir]):
            rel_sub = p[len(task_dir):]
            if not archived:
                if file_sha(repo / p) != expected:
                    drifted.add(p)
            elif arch_rel:
                if file_sha(repo / (arch_rel + rel_sub)) != expected:
                    drifted.add(p)
            else:
                drifted.add(p)
        else:
            if file_sha(repo / p) != expected:
                drifted.add(p)

    for p, sha in (snapshot or {}).items():
        check_repo_path(p, sha)
    for r in results:
        if r.get("kind") == "pytest":
            pr = r.get("probe") or {}
            if require_snapshot and not allow_legacy_probe and pr.get("schema_rev") != PROBE_SCHEMA_REV:
                drifted.add("<legacy_probe_schema_rev>")
            for p, sha in (pr.get("files") or {}).items():
                check_repo_path(p, sha)
            for p, sha in (pr.get("shadow") or {}).items():
                check_repo_path(p, sha)
            for abs_p, sha in (pr.get("external") or {}).items():
                if file_sha(Path(abs_p)) != sha:
                    drifted.add(abs_p)
            for abs_p, sha in (pr.get("ext_shadow") or {}).items():
                if file_sha(Path(abs_p)) != sha:
                    drifted.add(abs_p)
    if has_pytest and ignored is not None:
        raw_ign = ignored_python_files(repo)
        if archived and arch_rel and task_dir:
            cur_ign = {(task_dir + p[len(arch_rel):]) if is_under_any(p, [arch_rel]) else p: s for p, s in raw_ign.items()}
        else:
            cur_ign = raw_ign
        for p in sorted(set(ignored) | set(cur_ign)):
            if cur_ign.get(p) != ignored.get(p):
                drifted.add(p)
    return sorted(drifted)

def base_probe_fresh(repo: Path, pre: dict[str, Any] | None, pdirs: list[str] | None = None) -> bool:
    """True when a pre-verified base run still matches current disk content for all probe-observed, ignored & pending-queue files."""
    if not pre:
        return False
    has_red = any(it["kind"] == "red" for it in pre.get("items") or [])
    base = pre.get("base")
    if has_red and not base:
        return False
    if not base:
        return True
    if collect_pending_files(repo, list(pdirs or [])) != ((base.get("pending_inputs") or {}).get("files") or {}):
        return False
    return not probe_drifted_files(repo, base.get("results") or [], base.get("harness_snapshot"),
                                   base.get("ignored_files"), require_snapshot=True)

def red_at_base(repo: Path, state: dict[str, Any], spec: dict[str, Any]) -> tuple[str | None, Any]:
    """Run the red items on the current tree (== base + authorized task dirs). Fills spec["base"]."""
    task = state["task"]
    reds = [it for it in spec["items"] if it["kind"] == "red"]
    spec["base"] = None
    if not reds:
        return None, None
    pdirs = pending_dirs(state)
    p_reason, p_detail, _ = inspect_pending_queue(repo, task["base_sha"], pdirs)
    if p_reason:
        return p_reason, p_detail
    items = [{"cmd": red_cmd(it), "kind": "pytest", "nodeids": it["nodeids"], "sources": [f"acceptance:{it['i']}"]} for it in reds]
    if conflicts := pending_check_conflicts(repo, state, items, spec):
        return "PENDING_QUEUE_CHECK_CONFLICT", conflicts
    tree, err = snap_tree(repo, state)
    if err or not tree:
        return "ACCEPTANCE_EXEC_ERROR_AT_BASE", err
    pend_before = collect_pending_files(repo, pdirs)
    root = rt_dir(repo) / state["run_id"] / task["task_uid"] / "attempts"
    adir = root / f"base-{len(list(root.glob('base-*'))) + 1 if root.is_dir() else 1}"
    results, problem = run_checks(repo, state, items, adir, tree, "base", spec["files"])
    if problem:
        return "ACCEPTANCE_EXEC_ERROR_AT_BASE", problem
    if conflicts := pending_check_conflicts(repo, state, items, spec, results):
        return "PENDING_QUEUE_CHECK_CONFLICT", conflicts
    outs = {r["outcome"] for r in results}
    if outs != {"red"}:
        detail = [{k: r.get(k) for k in ("cmd", "outcome", "per_node", "log")} for r in results]
        return ("ACCEPTANCE_EXEC_ERROR_AT_BASE" if "exec_error" in outs else "ACCEPTANCE_NOT_RED_AT_BASE"), detail
    pend_inputs = make_pending_inputs(pend_before)
    spec["base"] = {"attempt_dir": str(adir), "tree": tree, "outcome": "red", "results": results,
                    "harness_snapshot": harness_snapshot_files(repo, spec, results),
                    "ignored_files": ignored_python_files(repo),
                    **({"pending_inputs": pend_inputs} if pend_inputs else {})}
    return None, None

def freeze_acceptance(repo: Path, state: dict[str, Any], frozen_at: str) -> tuple[str | None, Any]:
    """Parse + red-at-base. Reuses the last pre-verified base run when block, files, dynamic harness & pending queue are unchanged."""
    task = state["task"]
    spec, errors = acceptance_spec(repo, task)
    if errors:
        return "ACCEPTANCE_INVALID", errors
    if task["risk"] == "high" and not spec["items"]:
        return "ACCEPTANCE_REQUIRED_FOR_HIGH_RISK", "high risk needs an executable ```acceptance block in prd.md"
    acc_checks = required_checks({**task, "acceptance": spec})
    if conflicts := pending_check_conflicts(repo, state, acc_checks, spec):
        return "PENDING_QUEUE_CHECK_CONFLICT", conflicts
    pre = task.get("acceptance_pre")
    if pre and acc_key(pre) == acc_key(spec) and base_probe_fresh(repo, pre, pending_dirs(state)):
        spec["base"] = pre.get("base")
        if conflicts := pending_check_conflicts(repo, state, acc_checks, spec, (spec.get("base") or {}).get("results")):
            return "PENDING_QUEUE_CHECK_CONFLICT", conflicts
    else:
        reason, detail = red_at_base(repo, state, spec)
        if reason:
            return reason, detail
    spec["frozen_at"] = frozen_at
    task["acceptance"] = task["acceptance_pre"] = spec
    return None, None

def contract_digest(task: dict[str, Any]) -> str:
    acc, cred = task.get("acceptance") or {}, task.get("p2_credential") or {}
    # Not the harness: harness drift is an approvable human gate, never a frozen-contract break (OBL-A1-1).
    return sha256_hex(json.dumps([task.get("manifest"), acc.get("block_digest"), acc.get("files"), cred.get("plan_fp")], sort_keys=True).encode())[:16]

def manifest_verify_cmds(task: dict[str, Any]) -> list[str]:
    if int(task.get("verify_rev") or 0) < 1:
        return []
    return [v["cmd"] for v in ((task.get("manifest") or {}).get("verify") or []) if isinstance(v, dict) and isinstance(v.get("cmd"), str)]

def compute_active_verify(
    repo: Path, task: dict[str, Any], cand_tree: str | None, excluded_dirs: list[str],
) -> tuple[list[dict[str, Any]] | None, str | None]:
    if int(task.get("verify_rev") or 0) < 1:
        return [], None
    base_tree = git_out(repo, "rev-parse", f"{task['base_sha']}^{{tree}}")
    all_changed, err = diff_files(repo, base_tree, cand_tree)
    if all_changed is None:
        return None, err
    changed = [p for p in all_changed if not is_under_any(p, excluded_dirs)]
    return policy.select_verify_rules((task.get("manifest") or {}).get("verify") or [], changed), None

def _safe_attempt_subpath(attempt_dir: Path, *rel_parts: str, expect_dir: bool = False) -> Path | None:
    """Walk `attempt_dir/<rel_parts...>` rejecting any symlink segment, `.`/`..`, or path escaping `attempt_dir`."""
    if attempt_dir.is_symlink() or not attempt_dir.is_dir():
        return None
    attempt_real = attempt_dir.resolve()
    cur = attempt_dir
    for raw in rel_parts:
        if not raw or "\\" in raw or raw.startswith("/"):
            return None
        for seg in raw.split("/"):
            if seg in ("", ".", ".."):
                return None
            cur = cur / seg
            if cur.is_symlink() or not cur.exists():
                return None
    if expect_dir:
        if not cur.is_dir():
            return None
    elif not cur.is_file():
        return None
    return cur if cur.resolve().is_relative_to(attempt_real) else None

def required_checks(task: dict[str, Any]) -> list[dict[str, Any]]:
    """manifest gate + active verify + frozen acceptance + registered sources, keyed by (kind, cmd) so shell gates never shadow pytest probes."""
    out: dict[tuple[str, str], dict[str, Any]] = {}

    def add(cmd: str, kind: str, src: str, **kw: Any) -> None:
        it = out.setdefault((kind, cmd), {"cmd": cmd, "kind": kind, "sources": [], **kw})
        if src not in it["sources"]:
            it["sources"].append(src)

    for g in (task.get("manifest") or {}).get("gate") or []:
        add(g["cmd"], "sh", f"gate:{g['name']}")
    if int(task.get("verify_rev") or 0) >= 1:
        for v in task.get("active_verify") or []:
            add(v["cmd"], "sh", f"verify:{v['name']}")
            if v.get("artifacts"):
                req_a = out[("sh", v["cmd"])].setdefault("required_artifacts", [])
                for a in v["artifacts"]:
                    if a not in req_a:
                        req_a.append(a)
    for it in (task.get("acceptance") or {}).get("items") or []:
        if it["kind"] == "red":
            add(red_cmd(it), "pytest", f"acceptance:{it['i']}", nodeids=it["nodeids"])
        else:
            add(it["cmd"], "sh", f"acceptance:{it['i']}")
    for cmd, srcs in (task.get("check_sources") or {}).items():
        for s in srcs:
            add(cmd, "sh", s)
    return list(out.values())

def check_passed(c: dict[str, Any]) -> bool:
    kind = c.get("kind") or "sh"
    return c.get("outcome") == ("green" if kind == "pytest" else "pass")

def passed_checks(task: dict[str, Any]) -> set[tuple[str, str]]:
    return {(c.get("kind") or "sh", c["cmd"]) for c in (task.get("verification") or {}).get("checks") or [] if check_passed(c)}

def credential_missing(task: dict[str, Any]) -> list[str]:
    ok = passed_checks(task)
    return [r["cmd"] for r in required_checks(task) if (r["kind"], r["cmd"]) not in ok]

def credential_drifted_files(repo: Path, task: dict[str, Any], *, work_sha: str | None = None, arch_rel: str | None = None, allow_legacy_probe: bool = False) -> list[str]:
    v = task.get("verification") or {}
    return probe_drifted_files(repo, v.get("checks") or [], v.get("harness_snapshot"), v.get("ignored_files"),
                               work_sha=work_sha, task_dir=task.get("task_dir"), arch_rel=arch_rel,
                               require_snapshot=True, allow_legacy_probe=allow_legacy_probe)

def verify_credential_problems(repo: Path, task: dict[str, Any]) -> list[str]:
    if int(task.get("verify_rev") or 0) < 1:
        return []
    v = task.get("verification") or {}
    excl = list(v["verify_excluded"]) if isinstance(v.get("verify_excluded"), list) else ([task["task_dir"]] if task.get("task_dir") else [])
    exp_verify, verr = compute_active_verify(repo, task, task.get("candidate_tree"), excl)
    if verr or exp_verify is None:
        return [f"cannot recompute active_verify: {verr or 'unknown'}"]
    cur_sig = [(x.get("name"), x.get("cmd"), list(x.get("artifacts") or [])) for x in (task.get("active_verify") or [])]
    exp_sig = [(x["name"], x["cmd"], list(x.get("artifacts") or [])) for x in exp_verify]
    if cur_sig != exp_sig:
        return [f"active_verify mismatch (recorded {[x[0] for x in cur_sig]}, expected {[x[0] for x in exp_sig]})"]
    probs: list[str] = []
    v_dir_raw = str(v.get("dir") or "")
    v_dir = Path(v_dir_raw) if v_dir_raw else None
    checks = list(v.get("checks") or [])
    for rule in exp_verify:
        req_arts = list(rule.get("artifacts") or [])
        if not req_arts:
            continue
        match_pair = next(
            ((idx, c) for idx, c in enumerate(checks, 1) if (c.get("kind") or "sh") == "sh" and c.get("cmd") == rule["cmd"] and check_passed(c)),
            None,
        )
        if match_pair is None:
            probs.append(f"verify:{rule['name']} missing passing check result")
            continue
        idx, chk = match_pair
        if v_dir is None:
            probs.append(f"verify:{rule['name']} missing credential attempt dir")
            continue
        exp_art_dir = _safe_attempt_subpath(v_dir, "art", str(idx), expect_dir=True)
        if exp_art_dir is None or (chk.get("art_dir") and Path(str(chk["art_dir"])) != exp_art_dir):
            probs.append(f"verify:{rule['name']} artifact dir invalid or symlinked under {v_dir_raw}")
            continue
        by_rel = {a.get("rel"): a for a in (chk.get("artifacts") or []) if isinstance(a, dict) and isinstance(a.get("rel"), str)}
        for req_rel in req_arts:
            rec_a = by_rel.get(req_rel)
            fp = _safe_attempt_subpath(v_dir, "art", str(idx), req_rel, expect_dir=False)
            if rec_a is None or fp is None or str(fp) != str(rec_a.get("path") or "") or file_sha(fp) != rec_a.get("sha256"):
                probs.append(f"verify:{rule['name']} artifact {req_rel!r} missing, symlinked, or modified")
    return probs

def credential_ok(task: dict[str, Any], repo: Path | None = None, *, work_sha: str | None = None, arch_rel: str | None = None, allow_legacy_probe: bool = False) -> bool:
    """Coverage containment, not digest equality: a new required check or drifted dynamic harness file voids the credential."""
    v = task.get("verification") or {}
    if not (v.get("status") == "passed" and bool(task.get("candidate_tree")) and v.get("tree") == task["candidate_tree"]
            and v.get("contract_digest") == contract_digest(task) and not credential_missing(task)):
        return False
    if repo is not None:
        if credential_drifted_files(repo, task, work_sha=work_sha, arch_rel=arch_rel, allow_legacy_probe=allow_legacy_probe):
            return False
        if verify_credential_problems(repo, task):
            return False
    return True

def probe_fingerprint(repo: Path, records: list[dict[str, Any]], tree: str, acc_files: dict[str, Any], auth: list[str] | None = None) -> dict[str, Any]:
    env = next((r for r in records if r.get("kind") == "env"), None)
    cfg = next((r for r in records if r.get("kind") == "config"), {})
    har = next((r for r in records if r.get("kind") == "harness"), {})
    files: dict[str, Any] = dict(har.get("conftests") or {})
    if cfg.get("inipath"):
        files[cfg["inipath"]] = cfg.get("inipath_sha")
    loaded = {p: s for p, s in (har.get("loaded") or {}).items() if p not in acc_files and p not in files}
    in_tree = tree_entries(repo, tree, sorted(loaded))
    auth_list = list(auth or [])
    # Capture ignored/untracked imports outside the pinned tree AND helper modules inside authorized task dirs (F3).
    files.update({p: s for p, s in loaded.items() if p not in in_tree or is_under_any(p, auth_list)})
    return {
        "schema_rev": har.get("probe_rev"),
        "env": {k: env.get(k) for k in ("executable", "version", "pytest", "deps")} if env else None,
        "files": files,
        "external": dict(har.get("external") or {}),
        "shadow": dict(har.get("shadow") or {}),
        "ext_shadow": dict(har.get("ext_shadow") or {}),
    }

def collect_watched_harness(repo: Path, task: dict[str, Any], pdirs: list[str] | None = None) -> tuple[dict[str, str | None], dict[str, str | None], dict[str, str | None]]:
    """Pre-check baseline hashes of git-ignored, dynamic/shadowed repo, pending queue (A4), and external harness files."""
    ign_before = ignored_python_files(repo)
    watched_repo: set[str] = {".pytest.ini"}
    watched_ext: set[str] = set()
    acc = task.get("acceptance") or {}
    watched_repo.update((acc.get("harness") or {}).keys())
    for src in (task.get("verification") or {}, (acc.get("base") or {})):
        watched_repo.update((src.get("harness_snapshot") or {}).keys())
        watched_repo.update(src.get("watched_repo") or ())
        watched_ext.update(src.get("watched_ext") or ())
        for c in (src.get("checks") or []) + (src.get("results") or []):
            if c.get("kind") == "pytest":
                pr = c.get("probe") or {}
                watched_repo.update((pr.get("files") or {}).keys())
                watched_repo.update((pr.get("shadow") or {}).keys())
                watched_ext.update((pr.get("external") or {}).keys())
                watched_ext.update((pr.get("ext_shadow") or {}).keys())
    repo_hashes = {p: file_sha(repo / p) for p in sorted(watched_repo)}
    if pdirs:
        repo_hashes.update(collect_pending_files(repo, pdirs))
    return (ign_before, repo_hashes, {p: file_sha(Path(p)) for p in sorted(watched_ext)})


def resolve_pytest_runner(repo: Path, task: dict[str, Any], origin_repo: Path | None = None) -> list[str]:
    runner = list((task.get("manifest") or {}).get("pytest") or policy.DEFAULT_PYTEST)
    meta = task.get("manifest_meta") or {}
    if not meta.get("explicit_pytest") and runner == policy.DEFAULT_PYTEST:
        vbase = origin_repo or repo
        for cand in (".venv/bin/python", ".venv/bin/python3", "venv/bin/python", "venv/bin/python3"):
            vp = vbase / cand
            if os.path.lexists(vp) and os.access(vp, os.X_OK):
                # Preserve symlink path (no `.resolve()`) so virtualenv interpreters locate pyvenv.cfg.
                abs_py = os.path.abspath(str(vp))
                try:
                    chk = run_cmd([abs_py, "-m", "pytest", "--version"], cwd=vbase, timeout=15)
                except (OSError, subprocess.TimeoutExpired):
                    continue
                if chk.returncode == 0:
                    return [abs_py, "-m", "pytest"]
        return runner
    if (origin_repo is not None and runner and not os.path.isabs(runner[0])
            and ("/" in runner[0] or "\\" in runner[0])
            and not (repo / runner[0]).exists() and (origin_repo / runner[0]).exists()):
        # Preserve symlink path (no `.resolve()`) so virtualenv interpreters still locate pyvenv.cfg.
        runner[0] = os.path.abspath(str(origin_repo / runner[0]))
    return runner


def run_checks(repo: Path, state: dict[str, Any], items: list[dict[str, Any]], adir: Path, expect_tree: str,
               phase: str = "candidate", acc_files: dict[str, Any] | None = None,
               watched: tuple[dict[str, str | None], dict[str, str | None], dict[str, str | None]] | None = None,
               expect_head: str | None = None, origin_repo: Path | None = None) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Run every item; after EACH one (whatever its rc) branch, snapshot tree, pending queue files, and dynamic/ignored/external harness files must be unchanged."""
    task = state["task"]
    pdirs = pending_dirs(state)
    runner = resolve_pytest_runner(repo, task, origin_repo=origin_repo)
    ign_before, repo_before, ext_before = (
        (dict(watched[0]), dict(watched[1]), dict(watched[2])) if watched is not None else collect_watched_harness(repo, task, pdirs)
    )
    pend_before = collect_pending_files(repo, pdirs)
    results: list[dict[str, Any]] = []
    for i, it in enumerate(items, 1):
        art = adir / "art" / str(i)
        pyc_dir = adir / "pycache" / str(i)
        shutil.rmtree(art, ignore_errors=True)
        shutil.rmtree(pyc_dir, ignore_errors=True)
        art.mkdir(parents=True)
        env = {
            "DEVLOOP_ARTIFACT_DIR": str(art),
            "DEVLOOP_PHASE": phase,
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPYCACHEPREFIX": str(pyc_dir),
        }
        if it["kind"] == "pytest":
            argv = [*runner, "-p", "devloop_probe", "-p", "no:cacheprovider", "--rootdir=.", "-q", *it["nodeids"]]
            env["PYTHONPATH"] = os.pathsep.join([str(PROBE_DIR)] + ([os.environ["PYTHONPATH"]] if os.environ.get("PYTHONPATH") else []))
        else:
            argv = ["sh", "-c", it["cmd"]]
        t0 = time.monotonic()
        try:
            r = run_cmd(argv, cwd=repo, env=env, timeout=CHECK_TIMEOUT_S)
            rc, out, er = r.returncode, r.stdout, r.stderr
        except subprocess.TimeoutExpired:
            rc, out, er = 124, "", f"Timed out after {CHECK_TIMEOUT_S}s"
        except OSError as e:
            rc, out, er = 127, "", f"Failed to launch check command: {e}"
        dur = round(time.monotonic() - t0, 2)
        log = adir / f"{i}.log"
        atomic_write(log, f"$ {it['cmd']} (rc={rc}, {dur}s)\n{out}\n{er}\n")
        res: dict[str, Any] = {
            "cmd": it["cmd"], "kind": it["kind"], "sources": list(it.get("sources") or []),
            "rc": rc, "duration_s": dur, "log": str(log), "check_index": i, "art_dir": str(art),
        }
        probe_p = art / "pytest-probe.jsonl"
        if it["kind"] == "pytest":
            records = [json.loads(x) for x in probe_p.read_text(encoding="utf-8").splitlines() if x.strip()] if probe_p.is_file() else []
            res["outcome"], res["per_node"] = policy.classify_probe(records, it["nodeids"], rc)
            res["probe"] = probe_fingerprint(repo, records, expect_tree, acc_files or {}, auth_dirs(state))
        else:
            res["outcome"] = "pass" if rc == 0 else "timeout" if rc == 124 else "fail"
        art_rows: list[dict[str, Any]] = []
        vrepo = origin_repo or repo
        valid_art_dir = _safe_attempt_subpath(adir, "art", str(i), expect_dir=True)
        art_paths: list[Path] = []
        if valid_art_dir is not None:
            for p in sorted(valid_art_dir.rglob("*")):
                if it["kind"] == "pytest" and p == probe_p:
                    continue
                if p.is_symlink() or not p.is_file():
                    continue
                rel_cand = p.relative_to(valid_art_dir).as_posix()
                if _safe_attempt_subpath(adir, "art", str(i), rel_cand, expect_dir=False) is not None:
                    art_paths.append(p)
        if is_native_layout(state) and (art_paths or phase == "candidate"):
            assert_view_ready(vrepo)
        if phase == "candidate" and is_native_layout(state):
            vlog = safe_view_path(vrepo, state["run_id"], task["task_uid"], "art", adir.name, f"{i}.log")
            atomic_write_bytes(vlog, log.read_bytes())
            res["view_log"] = f"{VIEW_REL}/{state['run_id']}/{task['task_uid']}/art/{adir.name}/{i}.log"
        for p in art_paths:
            rel = p.relative_to(art).as_posix()
            rec_a: dict[str, Any] = {"path": str(p), "rel": rel, "sha256": file_sha(p), "bytes": p.stat().st_size}
            if is_native_layout(state):
                vp = safe_view_path(vrepo, state["run_id"], task["task_uid"], "art", adir.name, str(i), rel)
                atomic_write_bytes(vp, p.read_bytes())
                rec_a["view_path"] = str(vp)
                rec_a["view_rel"] = f"{VIEW_REL}/{state['run_id']}/{task['task_uid']}/art/{adir.name}/{i}/{rel}"
            art_rows.append(rec_a)
        res["artifacts"] = art_rows
        if it["kind"] != "pytest" and res["outcome"] == "pass" and it.get("required_artifacts"):
            present_rels = {a["rel"] for a in art_rows}
            if missing_arts := [req_a for req_a in it["required_artifacts"] if req_a not in present_rels]:
                res["outcome"] = "missing_artifact"
                res["missing_artifacts"] = missing_arts
        results.append(res)
        if expect_head is not None:
            if git_out(repo, "rev-parse", "HEAD") != expect_head:
                return results, {"reason": "CHECK_MUTATED_WORKTREE", "cmd": it["cmd"], "detail": "HEAD changed during check"}
            tree_mid, err_mid = snap_tree(repo, state, expect_head)
        else:
            if git_out(repo, "rev-parse", "--abbrev-ref", "HEAD") != state["branch"]:
                return results, {"reason": "CHECK_MUTATED_WORKTREE", "cmd": it["cmd"], "detail": "Branch changed during check"}
            tree_mid, err_mid = snap_tree(repo, state)
        if err_mid or tree_mid != expect_tree:
            mutated = (diff_files(repo, expect_tree, tree_mid)[0] or ["<diff unavailable>"]) if tree_mid else []
            return results, {"reason": "CHECK_MUTATED_WORKTREE", "cmd": it["cmd"], "mutated_files": mutated, "detail": err_mid}
        ign_now = ignored_python_files(repo)
        pend_now = collect_pending_files(repo, pdirs)
        mutated_dyn = sorted(
            {p for p in set(ign_before) | set(ign_now) if ign_before.get(p) != ign_now.get(p)}
            | {p for p in set(pend_before) | set(pend_now) if pend_before.get(p) != pend_now.get(p)}
            | {p for p, s in repo_before.items() if file_sha(repo / p) != s}
            | {p for p, s in ext_before.items() if file_sha(Path(p)) != s}
        )
        if mutated_dyn:
            return results, {"reason": "CHECK_MUTATED_WORKTREE", "cmd": it["cmd"], "mutated_files": mutated_dyn,
                             "detail": "Check mutated dynamic/ignored/pending/external harness files"}
        if it["kind"] == "pytest" and (pr := res.get("probe")):
            for p, s in {**(pr.get("shadow") or {}), **(pr.get("files") or {})}.items():
                repo_before.setdefault(p, s)
            for p, s in {**(pr.get("ext_shadow") or {}), **(pr.get("external") or {})}.items():
                ext_before.setdefault(p, s)
    shutil.rmtree(adir / "pycache", ignore_errors=True)
    return results, None

def check_cmds(task: dict[str, Any]) -> list[str]:
    return list(dict.fromkeys(r["cmd"] for r in required_checks(task)))

def _transitive_shell_scripts(repo: Path, rev: str, cmds: list[str]) -> tuple[set[str], list[str]]:
    """Close `shell_script_entries` transitively over base blobs, returning `(script_paths, contextualized_bodies)`."""
    seen: set[tuple[str, str]] = set()
    queue: list[tuple[str, str]] = []
    for sp, scwd in policy.shell_script_entries(cmds):
        if git_has(repo, rev, sp) and (sp, scwd) not in seen:
            seen.add((sp, scwd))
            queue.append((sp, scwd))
    paths: set[str] = set()
    bodies: list[str] = []
    while queue:
        sp, scwd = queue.pop(0)
        b_ent = tree_entries_with_mode(repo, rev, [sp]).get(sp)
        if not b_ent or b_ent[1] != "blob" or b_ent[0] == "120000":
            continue
        paths.add(sp)
        raw_body = git_text(repo, rev, sp)
        ctx_body = f"cd {shlex.quote(scwd)}\n{raw_body}" if scwd else raw_body
        bodies.append(ctx_body)
        for child_sp, child_cwd in policy.shell_script_entries([raw_body], start_cwd=scwd):
            if git_has(repo, rev, child_sp) and (child_sp, child_cwd) not in seen:
                seen.add((child_sp, child_cwd))
                queue.append((child_sp, child_cwd))
    return paths, bodies

def harness_state(repo: Path, state: dict[str, Any], cand: str, results: list[dict[str, Any]]) -> dict[str, Any]:
    """Approvable gate: lint/test config, gate-referenced scripts, the red tests' harness, and the probe's dynamic view."""
    task = state["task"]
    if conflicts := pending_check_conflicts(repo, state, required_checks(task), task.get("acceptance"), results):
        halt("PENDING_QUEUE_CHECK_CONFLICT", conflicts=conflicts)
    acc, man = task.get("acceptance") or {}, task.get("manifest") or {}
    base_tree = git_out(repo, "rev-parse", f"{task['base_sha']}^{{tree}}")
    changed = diff_files(repo, base_tree, cand)[0] or []
    auth = auth_dirs(state)
    gate_cmds = [g["cmd"] for g in man.get("gate") or []] + manifest_verify_cmds(task)
    pass_cmds = [it["cmd"] for it in acc.get("items") or [] if it["kind"] == "pass"]
    gate_sh_paths, gate_sh_bodies = _transitive_shell_scripts(repo, task["base_sha"], gate_cmds)
    pass_sh_paths, pass_sh_bodies = _transitive_shell_scripts(repo, task["base_sha"], pass_cmds)
    eff_gate_cmds = [*gate_cmds, *gate_sh_bodies]
    eff_pass_cmds = [*pass_cmds, *pass_sh_bodies]
    cmds = eff_gate_cmds + eff_pass_cmds
    exes = policy.command_executables(cmds)
    globs = list(policy.HARNESS_GLOBS)
    indirect: list[str] = []
    if exes & {"npm", "pnpm", "yarn"}:  # `"test": "true"` in package.json would turn the gate green
        indirect.append("**/package.json")
    if exes & {"make", "gmake"}:
        indirect += ["**/Makefile", "**/makefile", "**/GNUmakefile"]
    frozen = acc.get("harness") or {}
    # Gate indirect configs (package.json/Makefile) match the full candidate diff so auth_dirs never masks them (F7).
    explicit_paths = {p for p in match_globs(changed, globs) if not is_under_any(p, auth)}
    gate_exact, gate_globs = policy.harness_command_specs(eff_gate_cmds, include_tests=True)
    pass_exact, pass_globs = policy.harness_command_specs(eff_pass_cmds, include_tests=False)
    cmd_exact, cmd_globs = gate_exact | pass_exact, gate_globs | pass_globs
    cmd_exact_blobs = {p for p, (t, _) in tree_entries(repo, task["base_sha"], sorted(cmd_exact)).items() if t == "blob"}
    explicit_paths |= cmd_exact_blobs | gate_sh_paths | pass_sh_paths
    if cmd_globs:
        ls = run_cmd(["git", "ls-tree", "-r", "--name-only", "-z", task["base_sha"]], cwd=repo)
        if ls.returncode == 0:
            base_blobs = [p for p in ls.stdout.split("\0") if p]
            if gate_globs:
                explicit_paths |= policy.expand_harness_globs(eff_gate_cmds, base_blobs, include_tests=True)
            if pass_globs:
                explicit_paths |= policy.expand_harness_globs(eff_pass_cmds, base_blobs, include_tests=False)
    explicit_paths -= set(frozen)
    indirect_only = (set(match_globs(changed, indirect)) - explicit_paths) - set(frozen)
    paths = explicit_paths | indirect_only
    sorted_paths = sorted(paths)
    base_modes = tree_entries_with_mode(repo, task["base_sha"], sorted_paths)
    cand_modes = tree_entries_with_mode(repo, cand, sorted_paths)
    base_ids = {p: (typ, oid) for p, (_m, typ, oid) in base_modes.items()}
    cand_ids = {p: (typ, oid) for p, (_m, typ, oid) in cand_modes.items()}
    all_sh_paths = gate_sh_paths | pass_sh_paths
    non_test_opaque = {p for p in cmd_exact_blobs if p not in all_sh_paths and not policy._is_excluded_test_path(p)}
    allow_pkg_exempt = not (exes & {"make", "gmake"}) and not non_test_opaque
    indirect_pkgs = {p for p in indirect_only if p.endswith("package.json")}
    drift: dict[str, dict[str, Any]] = {}
    for p in sorted_paths:
        bm, cm = base_modes.get(p), cand_modes.get(p)
        if p in indirect_pkgs:
            if bm == cm:
                continue
            if (allow_pkg_exempt and bm and cm and bm[1] == "blob" and cm[1] == "blob"
                    and bm[0] == cm[0] and bm[0] in ("100644", "100755")
                    and policy.package_json_harness_equal(git_blob(repo, task["base_sha"], p), git_blob(repo, cand, p), cmds)):
                continue
            cand_val = (
                f"{cm[0]}:{cm[2]}" if (bm and cm and bm[2] == cm[2]) or (cm and cm[0] == "120000")
                else (cand_ids.get(p) or ("", "deleted"))[1]
            )
            drift[p] = {"path": p, "kind": "file", "candidate": cand_val}
            continue
        if base_ids.get(p) != cand_ids.get(p):
            drift[p] = {"path": p, "kind": "file", "candidate": (cand_ids.get(p) or ("", "deleted"))[1]}
        elif bm != cm and ((bm and bm[0] == "120000") or (cm and cm[0] == "120000")):
            drift[p] = {"path": p, "kind": "file", "candidate": f"{cm[0]}:{cm[2]}" if cm else "deleted"}
    for p, sha in sorted(frozen.items()):
        if (cur := file_sha(repo / p)) != sha:
            drift.setdefault(p, {"path": p, "kind": "acceptance_harness", "candidate": cur or "deleted"})
    base_probe = {r["cmd"]: r.get("probe") for r in (acc.get("base") or {}).get("results") or [] if r.get("kind") == "pytest"}
    for r in results:
        if r.get("kind") != "pytest":
            continue
        bp, cp = base_probe.get(r["cmd"]), r.get("probe")
        if not (bp and cp):
            continue
        if bp.get("env") != cp.get("env"):
            diff = {k: [(bp.get("env") or {}).get(k), (cp.get("env") or {}).get(k)] for k in ("executable", "version", "pytest", "deps")
                    if (bp.get("env") or {}).get(k) != (cp.get("env") or {}).get(k)}
            drift[f"env:{r['cmd']}"] = {"path": f"env:{r['cmd']}", "kind": "env", "candidate": "env:" + sha256_hex(json.dumps(diff, sort_keys=True).encode())[:12], "diff": diff}
        for p in sorted(set(bp["files"]) | set(cp["files"])):
            if bp["files"].get(p) != cp["files"].get(p):
                drift.setdefault(p, {"path": p, "kind": "probe", "candidate": cp["files"].get(p) or "absent"})
        bext, cext = bp.get("external") or {}, cp.get("external") or {}
        for p in sorted(set(bext) | set(cext)):
            if bext.get(p) != cext.get(p):
                drift.setdefault(p, {"path": p, "kind": "probe", "candidate": cext.get(p) or "absent"})
    items = sorted(drift.values(), key=lambda d: d["path"])
    digest = sha256_hex(json.dumps(sorted([d["path"], d["candidate"]] for d in items)).encode())[:12] if items else None
    return {"drift": items, "digest": digest}

def scan_suppressions(
    repo: Path, state: dict[str, Any], cand: str, product_diff: list[str] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Net (file, token) suppression hits on product files + check scripts + red tests; never cancels across files."""
    task = state["task"]
    base_tree = git_out(repo, "rev-parse", f"{task['base_sha']}^{{tree}}")
    check_files = {p for p in policy.registered_paths(check_cmds(task)) if p and not p.startswith("/") and ".." not in p.split("/")}
    prod = product_diff if product_diff is not None else (task.get("product_diff") or [])
    files = set(prod) | check_files | set((task.get("acceptance") or {}).get("files") or {})
    allow = ((task.get("manifest") or {}).get("suppressions") or {}).get("allow") or []
    hits: list[dict[str, Any]] = []
    allowed: list[dict[str, Any]] = []
    audit: list[dict[str, Any]] = []
    shortcuts: list[dict[str, Any]] = []
    if files:
        r = run_cmd(["git", "-c", "core.quotePath=false", "diff", "-U0", "--no-ext-diff", "--no-textconv", "--no-renames",
                     "--src-prefix=a/", "--dst-prefix=b/", base_tree, cand, "--", *(f":(literal){p}" for p in sorted(files))], cwd=repo)
        if r.returncode != 0:  # fail closed: an unscannable diff needs a human look
            hits.append({"file": "*", "token": "scan-failed:*", "net": 1, "lines": [], "detail": r.stderr.strip()[:200]})
        for path, (rem, add) in sorted(policy.hunk_lines(r.stdout if r.returncode == 0 else "").items()):
            sides, sc, au = policy.scan_markers(path, git_text(repo, task["base_sha"], path), git_text(repo, cand, path), rem, add)
            shortcuts += sc
            audit += au
            for tok in sorted(set(sides["added"]) | set(sides["removed"])):
                net = len(sides["added"].get(tok, [])) - len(sides["removed"].get(tok, []))
                if net <= 0:
                    continue
                add_lns = sides["added"].get(tok, [])
                rec = {"file": path, "token": tok, "net": net, "lines": [ln for ln in add_lns if ln in add] or add_lns}
                ok = not policy.is_blanket(tok) and any(a.get("rule") == tok and path in (a.get("paths") or []) for a in allow)
                (allowed if ok else hits).append(rec)
    return {"hits": hits, "allowed": allowed, "audit": audit, "digest": policy.suppression_digest(hits) if hits else None}, shortcuts

def acceptance_drifted_problems(repo: Path, task: dict[str, Any], *, archived: bool = False, arch_rel: str | None = None) -> list[str]:
    """Re-verify the frozen acceptance block in prd.md and all frozen red test files on disk (mapped to archive if moved)."""
    acc = task.get("acceptance") or {}
    task_dir = task.get("task_dir") or ""
    probs: list[str] = []

    def resolve_rel(p: str) -> str | None:
        if archived and task_dir and is_under_any(p, [task_dir]):
            return (arch_rel + p[len(task_dir):]) if arch_rel else None
        return p

    if task_dir:
        eff_dir = arch_rel if archived else task_dir
        if not eff_dir:
            probs.append("cannot verify frozen acceptance block in prd.md: archive dir unavailable")
        else:
            prd_p, prd_err = safe_task_file(repo, eff_dir, "prd.md")
            if prd_err:
                probs.append(f"invalid frozen prd.md: {prd_err}")
            else:
                prd_text = prd_p.read_text(encoding="utf-8", errors="replace") if prd_p is not None else ""
                if (cur_bd := policy.block_digest(prd_text)) != acc.get("block_digest"):
                    probs.append(f"frozen acceptance block in prd.md changed (expected {acc.get('block_digest')!r}, got {cur_bd!r})")
    mod_files: list[str] = []
    for p, expected in sorted((acc.get("files") or {}).items()):
        rrel = resolve_rel(p)
        if rrel is None:
            mod_files.append(p)
            continue
        dp, derr = safe_repo_file(repo, rrel)
        if derr or dp is None or file_sha(dp) != expected:
            mod_files.append(p)
    if mod_files:
        probs.append(f"frozen acceptance files modified: {mod_files}")
    return probs


def find_finish_work_sha(repo: Path, state: dict[str, Any]) -> str | None:
    task = state["task"]
    fin = task["finish"]
    if fin.get("work_sha"):
        return fin["work_sha"]
    if fin.get("stage") == "commit":
        found = git_out(
            repo, "log", "--format=%H", "-n", "1", "--fixed-strings", "--all-match",
            f"--grep=Dev-Loop-Run: {state['run_id']}", f"--grep=Dev-Loop-Task: {task_ref(task)}", f"{task['base_sha']}..HEAD",
        )
        return found or None
    return None


def commit_hook_modified_tree(repo: Path, state: dict[str, Any], work_sha: str | None) -> str | None:
    """When resuming `commit` after a work commit whose hook modified the tree, return its committed_tree."""
    task = state["task"]
    if not work_sha or task["finish"].get("stage") != "commit":
        return None
    if git_out(repo, "rev-parse", f"{work_sha}^") != task["base_sha"]:
        return None
    if run_cmd(["git", "merge-base", "--is-ancestor", work_sha, "HEAD"], cwd=repo).returncode != 0:
        return None
    ctree = git_out(repo, "rev-parse", f"{work_sha}^{{tree}}")
    return ctree if ctree and ctree != task["candidate_tree"] else None


def finish_reverify_kind(repo: Path, state: dict[str, Any], wsha: str | None) -> str | None:
    """Return 'legacy_probe' | 'verify_stale' | 'in_progress' when finish-stage close_guard failed only on re-verifiable credential state."""
    if not rev2(state):
        return None
    if not close_guard(repo, state, work_sha=wsha):
        return None
    if close_guard(repo, state, work_sha=wsha, skip_verification=True):
        return None
    task = state["task"]
    fin = task.get("finish") or {}
    if fin.get("legacy_probe_reverify"):
        return "in_progress"
    if not close_guard(repo, state, work_sha=wsha, allow_legacy_probe=True):
        return "legacy_probe"
    v = task.get("verification") or {}
    # Once `wsha` is already committed on a task with no `manifest.verify` rules/staleness, post-commit harness tampering
    # during archive/journal halts with CLOSE_GUARD_FAILED (base invariant tested by test_a1_e17 & test_a1_f02b).
    if (v.get("status") == "passed" and bool(task.get("candidate_tree")) and v.get("tree") == task["candidate_tree"]
            and v.get("contract_digest") == contract_digest(task)
            and (fin.get("stage") == "commit" or bool(task.get("active_verify")) or bool(verify_credential_problems(repo, task)))):
        return "verify_stale"
    return None

def close_guard(repo: Path, state: dict[str, Any], *, work_sha: str | None = None,
                allow_legacy_probe: bool = False, skip_verification: bool = False) -> list[str]:
    """Everything a PASS needs, re-checked before commit, before archive commit, on archive/journal resume, and before PASS."""
    task = state["task"]
    cand, ap = task.get("candidate_tree"), task.get("approvals") or {}
    probs = list(kernel.check_invariants(task))
    if live := [f["id"] for f in task["findings"] if f["status"] in kernel.LIVE]:
        probs.append(f"live findings {live}")
    arch_rel: str | None = None
    task_dir = task.get("task_dir") or ""
    is_trellis = finish_mode(task) == "trellis"
    active_exists = bool(task_dir and (repo / task_dir).exists())
    archived = bool(is_trellis and work_sha and task_dir and not active_exists)
    if work_sha is not None:
        if is_trellis:
            fin = task.get("finish") or {}
            apaths = fin.get("archive_paths") or []
            saved_arch = apaths[1] if len(apaths) >= 2 and isinstance(apaths[1], str) else None
            matches = sorted((repo / ".trellis" / "tasks" / "archive").glob(f"*/{Path(task_dir).name}")) if task_dir else []
            match_rels = [str(m.relative_to(repo)).replace("\\", "/") for m in matches]
            if saved_arch or archived:
                archived = True
                if active_exists:
                    probs.append(f"both active task_dir {task_dir} and archive {saved_arch or match_rels} exist")
                if len(match_rels) != 1:
                    probs.append(f"cannot locate unique archive dir for {task_dir} (found {len(match_rels)}: {match_rels})")
                elif saved_arch and match_rels[0] != saved_arch:
                    probs.append(f"archive dir {match_rels[0]} does not match recorded {saved_arch}")
                else:
                    arch_rel = match_rels[0]
            elif match_rels:
                probs.append(f"archive dir already exists before archiving {task_dir}: {match_rels}")
        if not work_sha or git_out(repo, "rev-parse", f"{work_sha}^") != task["base_sha"]:
            probs.append(f"work commit {work_sha!r} does not sit on base {task['base_sha']}")
        elif git_out(repo, "rev-parse", f"{work_sha}^{{tree}}") != cand:
            probs.append(f"work commit {work_sha} tree does not match candidate {cand}")
        elif run_cmd(["git", "merge-base", "--is-ancestor", work_sha, "HEAD"], cwd=repo).returncode != 0:
            probs.append(f"work commit {work_sha} is not an ancestor of HEAD")
    contract_errs: list[str] = []
    if rev2(state) and task_dir:
        eff_dir = arch_rel if archived else task_dir
        if eff_dir:
            contract_errs = validate_contract_files(repo, eff_dir, policy.P2_CONTRACT_DOCS)
            probs.extend(contract_errs)
    if rev2(state) and not contract_errs and contract_mode(task) != "dir" and (exp_fp := frozen_contract_fp(task)):
        cur_fp = state_plan_fp(repo, state)
        if cur_fp != exp_fp:
            probs.append(f"off-tree contract fingerprint changed (expected {exp_fp}, got {cur_fp})")
    probs.extend(acceptance_drifted_problems(repo, task, archived=archived, arch_rel=arch_rel))
    if not skip_verification and not credential_ok(task, repo, work_sha=work_sha, arch_rel=arch_rel, allow_legacy_probe=allow_legacy_probe):
        drifted = credential_drifted_files(repo, task, work_sha=work_sha, arch_rel=arch_rel, allow_legacy_probe=allow_legacy_probe)
        vprobs = verify_credential_problems(repo, task)
        detail = (
            f"drifted harness files: {drifted}" if drifted
            else f"verify problems: {vprobs}" if vprobs
            else f"missing: {credential_missing(task)}"
        )
        probs.append(f"verification credential does not cover candidate {cand} ({detail})")
    prot_hits, _, _ = split_sensitive_hits(repo, state)
    if prot_hits and f"sensitive:{cand}" not in ap:
        probs.append(f"sensitive/protected paths not approved: {prot_hits}")
    if (har_cg := task.get("harness") or {}).get("digest") and unapproved_harness_items(har_cg, ap):
        probs.append(f"harness:{har_cg['digest']} not approved")
    if (sup_d := (task.get("suppression") or {}).get("digest")) and f"suppress:{sup_d}" not in ap:
        probs.append(f"suppress:{sup_d} not approved")
    return probs

def acceptance_tally(task: dict[str, Any]) -> str:
    acc = task.get("acceptance") or {}
    items = acc.get("items") or []
    if acc.get("status") != "frozen" or not items:
        return "none"
    ok = passed_checks(task)
    passed = sum((("pytest", red_cmd(it)) if it["kind"] == "red" else ("sh", it["cmd"])) in ok for it in items)
    reds = sum(len(it["nodeids"]) for it in items if it["kind"] == "red") if acc.get("base") else 0
    return f"{passed}/{len(items)}(red@base={reds})"

def approved_gates(task: dict[str, Any]) -> list[str]:
    ap = task["approvals"]
    out: list[str] = []
    if (sd := (task.get("suppression") or {}).get("digest")) and f"suppress:{sd}" in ap:
        out.append(f"suppress:{sd}")
    har = task.get("harness") or {}
    if har.get("digest") and not unapproved_harness_items(har, ap):
        out.append(f"harness:{har['digest']}")
    return out

def format_reviewer_stamp(role: dict[str, Any]) -> str:
    if role.get("same_family_distinct_model"):
        return f"{role['family']}(same-family:{role['target']['model']})"
    return str(role["family"])

def rev2_trailer(state: dict[str, Any]) -> str:
    task = state["task"]
    v, ok, req = task.get("verification") or {}, passed_checks(task), required_checks(task)
    gates = [r for r in req if any(s.startswith("gate:") for s in r["sources"])]
    other = [r for r in req if not any(s.startswith(("gate:", "acceptance:")) for s in r["sources"])]
    revs = ",".join(format_reviewer_stamp(state["roles"][s]) for s in (task.get("p4_slots") or state["reviewer_names"]))
    out = [f"Dev-Loop-Run: {state['run_id']}", f"Dev-Loop-Task: {task_ref(task)}",
           f"Dev-Loop-Verified: attempt={v.get('attempt')} gate={sum((r['kind'], r['cmd']) in ok for r in gates)}/{len(gates)} acceptance={acceptance_tally(task)} "
           f"checks={sum((r['kind'], r['cmd']) in ok for r in other)}/{len(other)} attest={len(v.get('attestations') or [])} reviews={revs} rounds={task['round']}"]
    if task.get("sensitive_hits"):
        out.append(f"Dev-Loop-Sensitive: {','.join(task['sensitive_hits'])}")
    if task.get("sensitive_audit_notice"):
        out.append(f"Dev-Loop-Sensitive-Audit: {','.join(task['sensitive_audit_notice'])}")
    if fu := [x["id"] for x in task.get("followups") or []]:
        out.append(f"Dev-Loop-Followups: {','.join(fu)}")
    if waived := [f["id"] for f in task["findings"] if f["status"] == "accepted_dispute"]:
        out.append(f"Dev-Loop-Waived: {','.join(waived)}")
    if gates_ok := approved_gates(task):
        out.append(f"Dev-Loop-Approved: {','.join(gates_ok)}")
    return "\n".join(out) + "\n"

def write_evidence(repo: Path, state: dict[str, Any], verdict: str, residual: list[dict[str, Any]] | None = None, reason: str | None = None) -> str:
    """evidence.json + evidence.md (7 fixed sections). Deterministic: no LLM, no clock; returns the json path."""
    task, run_id = state["task"], state["run_id"]
    base = rt_dir(repo) / run_id / task["task_uid"]
    v, acc, ap = task.get("verification") or {}, task.get("acceptance") or {}, task.get("approvals") or {}
    ur, cred, fin = state.get("user_request") or {}, task.get("p2_credential") or {}, task.get("finish") or {}
    red = {red_cmd(it) for it in acc.get("items") or [] if it["kind"] == "red"}
    base_res = {r["cmd"]: r for r in (acc.get("base") or {}).get("results") or [] if r.get("kind") == "pytest"}
    cell = lambda s: str(s if s not in (None, "") else "-").replace("|", "\\|").replace("\n", " ")  # noqa: E731
    rs = task.get("roster_selection")
    rs_label = (f"{rs.get('mode')}:{rs.get('tier')} ({','.join(rs.get('selected') or [])})" if isinstance(rs, dict) and rs.get("mode") == "degraded"
                else (str(rs.get("mode")) if isinstance(rs, dict) else None))
    hdr_rows: list[tuple[str, Any]] = [
        ("run", run_id), ("task", task_ref(task)), ("risk", task["risk"]), ("base", task["base_sha"]), ("candidate", task.get("candidate_tree")),
        ("work commit / pinned ref", fin.get("work_sha") or task.get("evidence_ref")), ("plan_fp", cred.get("plan_fp")),
        ("P2 credential", "issued" if cred else "none"), ("policy_rev", state.get("policy_rev")), ("reason", reason),
    ]
    if rs_label:
        hdr_rows.append(("roster", rs_label))
    md = [f"# Dev-Loop Evidence: {verdict}", "", "## 1. Header", "", "| field | value |", "|---|---|"]
    md += [f"| {k} | {cell(x)} |" for k, x in hdr_rows]
    md += ["", "## 2. User request", "",
           f"Clarified goal frozen at kickoff: sha256 `{ur['sha256'][:12]}`, {len(ur['text'].splitlines())} line(s)." if ur.get("status") == "given" else "missing"]
    md += ["", f"## 3. Engine-verified checks (attempt {v.get('attempt')})", "",
           "| source | command | kind | base | candidate | duration | artifacts |", "|---|---|---|---|---|---|---|"]
    def _art_md_path(a: dict[str, Any]) -> str:
        ap = Path(a["path"])
        try:
            return ap.relative_to(base).as_posix()
        except ValueError:
            return a.get("rel") or ap.name

    for c in v.get("checks") or []:
        is_red_pytest = c.get("kind") == "pytest" and c["cmd"] in red
        b = base_res.get(c["cmd"]) if is_red_pytest else None
        env_same = b and (b.get("probe") or {}).get("env") == (c.get("probe") or {}).get("env")
        arts = "; ".join(f"`{_art_md_path(a)}` sha256 {a['sha256'][:12]}" for a in c.get("artifacts") or [])
        cand_label = "red(assert) → green" if is_red_pytest and c.get("outcome") == "green" else c.get("outcome")
        md.append(f"| {cell(', '.join(c.get('sources') or []))} | `{cell(c['cmd'])}` | {c['kind']} | "
                  f"{'red(assert)' if b else '-'} | {cand_label}"
                  f"{'' if not b else (' (env identical)' if env_same else ' (ENV DIFFERS)')} | {c.get('duration_s')}s | {cell(arts)} |")
    md += ["", "## 4. Not verified by the engine", ""]
    md += [f"- Implementer claim: {x}" for x in v.get("attestations") or []]
    if acc.get("status") != "frozen":
        md.append("- acceptance=none: PRD acceptance is NOT engine-verified.")
    if not ((task.get("manifest") or {}).get("gate")):
        m_present = (task.get("manifest_meta") or {}).get("present")
        md.append(
            "- Repo gates (gate=0/0): .devloop/manifest.json defines no gate commands."
            if m_present else
            "- Repo gates (gate=0/0): no .devloop/manifest.json at base_sha — project test/lint suite was NOT auto-run by the engine."
        )
    if v.get("no_checks_reason"):
        md.append(f"- No checks: {v['no_checks_reason']}")
    if pi := v.get("pending_inputs"):
        md.append(f"- Out-of-tree inputs: pending queue {pi['count']} data-only file(s), digest `{pi['digest']}` (hash-bound during checks; full scratch isolation is Phase B).")
    if (bpi := (acc.get("base") or {}).get("pending_inputs")) and bpi != v.get("pending_inputs"):
        md.append(f"- Out-of-tree inputs (red@base): pending queue {bpi['count']} data-only file(s), digest `{bpi['digest']}` (hash-bound during base check).")
    md += ["", "## 5. Review coverage", "", f"Rounds: {task['round']}; council runs: {(task.get('budgets') or {}).get('council_runs', 0)}; "
           f"regression_only skipped: {(task.get('metrics') or {}).get('regression_only_skipped', 0)}.", "",
           "| slot | family/model | jobs by scope | raised | fixed_without_evidence | withdrawn_without_evidence | late_blockers |", "|---|---|---|---|---|---|---|"]
    for s, st in sorted((state["stats"].get("slots") or {}).items()):
        if s not in task["slots"]:
            continue
        md.append(f"| {s} | {st['family']}/{st['model']} | {cell(json.dumps(st.get('scopes') or {}))} | {st.get('raised_important', 0)} | "
                  f"{st.get('fixed_without_evidence', 0)} | {st.get('withdrawn_without_evidence', 0)} | {st.get('late_blockers', 0)} |")
    md += ["", "## 6. Finding closure", "", "| id | severity/class | file:line | status | close_source | votes | human words |", "|---|---|---|---|---|---|---|"]
    for f in task["findings"]:
        md.append(f"| {f['id']} | {f['severity']}/{cell(f.get('class'))} | {cell(f['file'])}:{cell(f.get('line'))} | {f['status']} | "
                  f"{cell(f.get('close_source'))} | {cell(vote_pattern(f) if f.get('council_votes') else '')} | {cell(f.get('waived_by'))} |")
    sup, har = task.get("suppression") or {}, task.get("harness") or {}
    md += ["", "## 7. Residuals, follow-ups, approvals", ""]
    md += [f"- Residual: {f['id']} ({f['severity']}) {f['summary']}" for f in residual or []]
    md += [f"- Follow-up (non-binding): {x['id']} {x['summary']} [{x['votes']}]" for x in task.get("followups") or []]
    if task.get("sensitive_hits"):
        md.append(f"- Sensitive/protected: {task['sensitive_hits']} approved by: {cell((ap.get('sensitive:' + str(task.get('candidate_tree'))) or {}).get('user_said'))}")
    if task.get("sensitive_audit_notice"):
        md.append(f"- Sensitive audit notice (soft globs, no hard halt): {task['sensitive_audit_notice']}")
    if har.get("digest"):
        md.append(f"- Harness drift {[d['path'] for d in har['drift']]} approval harness:{har['digest']}: {cell(harness_approval_quotes(har, ap))}")
    if sup.get("digest"):
        md.append(f"- Suppressions {[(h['file'], h['token'], h['net']) for h in sup['hits']]} approval suppress:{sup['digest']}: {cell((ap.get('suppress:' + sup['digest']) or {}).get('user_said'))}")
    md += [f"- Allow-listed suppression: {h['file']} {h['token']} +{h['net']}" for h in sup.get("allowed") or []]
    if task.get("rule_or_test_hits"):
        md.append(f"- Rule/test/config files touched: {task['rule_or_test_hits']}")
    md += [f"- Technical debt (`shortcut:`): {s['file']}:{s['line']} {s['text']}" for s in task.get("shortcuts") or []]
    atomic_write(base / "evidence.md", "\n".join(md) + "\n")
    verify_rows: list[dict[str, Any]] = []
    if int(task.get("verify_rev") or 0) >= 1:
        vchecks = list(v.get("checks") or [])
        for vr in task.get("active_verify") or []:
            chk = next((c for c in vchecks if (c.get("kind") or "sh") == "sh" and c.get("cmd") == vr["cmd"]), {})
            verify_rows.append({
                "name": vr["name"], "cmd": vr["cmd"],
                "covers": list(vr.get("covers") or []),
                "matched": list(vr.get("matched") or [])[:20],
                "outcome": chk.get("outcome"),
                "rc": chk.get("rc"),
                "duration_s": chk.get("duration_s"),
                "artifacts": [
                    {"rel": a["rel"], "sha256": a["sha256"], "bytes": a["bytes"]}
                    for a in sorted((chk.get("artifacts") or []), key=lambda x: str(x.get("rel") or ""))
                ],
            })
    path = base / "evidence.json"
    atomic_json(path, {
        "run_id": run_id, "task_uid": task["task_uid"], "task_ref": task_ref(task),
        "task_dir": task["task_dir"] if contract_mode(task) == "dir" else None, "verdict": verdict, "reason": reason,
        "candidate_tree": task.get("candidate_tree"), "pinned_ref": task.get("evidence_ref"), "work_sha": fin.get("work_sha"),
        "round": task["round"], "base_sha": task["base_sha"], "residual_obligations": residual or [], "advice": task.get("advice") or [],
        "verification": v, "verify": verify_rows, "acceptance": acc, "suppression": sup, "harness": har, "shortcuts": task.get("shortcuts") or [],
        "followups": task.get("followups") or [], "sensitive_audit_notice": task.get("sensitive_audit_notice") or [],
        "user_request": {k: ur.get(k) for k in ("status", "sha256")},
        "roster_selection": rs,
        "council": {f["id"]: f.get("council_votes") for f in task["findings"] if f.get("council_votes")},
        "findings": [{k: f.get(k) for k in ("id", "severity", "class", "file", "line", "summary", "status", "close_source", "waived_by")} for f in task["findings"]],
        "trailer": rev2_trailer(state) if verdict == "PASS" else None, "evidence_md": str(base / "evidence.md"),
    })
    return str(path)


# ---------------------------------------------------------------------------
# Roles, overrides, heterogeneity
# ---------------------------------------------------------------------------

def is_routing_group(raw: Any) -> bool:
    return str(raw or "").strip().lower().startswith(("group/", "auto/"))

def norm_model_id(raw: Any) -> str:
    low = str(raw or "").strip().lower()
    if not low or is_routing_group(low):
        return ""
    base = low.split("/")[-1]
    return re.sub(r"\[\d+[mk]\]$", "", base)

def role_models(role: dict[str, Any] | None) -> set[str]:
    if not isinstance(role, dict):
        return set()
    out: set[str] = set()
    for t in [role.get("target"), *((role.get("targets") or {}).values())]:
        if isinstance(t, dict) and t.get("model"):
            if m := norm_model_id(t["model"]):
                out.add(m)
    return out

def infer_family(provider_id: str, model: str, cfg: dict[str, Any]) -> str | None:
    low = (model or "").strip().lower()
    if not low or is_routing_group(low):
        return None
    base = low.split("/")[-1]
    if base.startswith(("gpt-", "o1", "o3", "o4", "codex")):
        return "gpt"
    if base.startswith("claude-"):
        return "claude"
    if base.startswith("gemini-"):
        return "gemini"
    for fam in cfg.get("families", {}).values():
        for k in ("t3_target", "t3_high_target", "t3_orchestrator_target", "t3_reviewer_target", "t3_reviewer_high_target"):
            t = fam.get(k)
            if t and t.get("providerInstanceId") == provider_id and t.get("model") == model:
                return fam.get("family")
    return None

def make_slot(family: str, cfg: dict[str, Any], role_kind: str, use_high: bool = False) -> dict[str, Any]:
    fcfg = cfg.get("families", {}).get(family)
    if not fcfg:
        halt("UNKNOWN_FAMILY", family=family)
    is_rev = role_kind.startswith("reviewer")
    if role_kind == "orchestrator" and "t3_orchestrator_target" in fcfg:
        med_src = fcfg["t3_target"]
        high_src = fcfg.get("t3_high_target") or med_src
        target = json.loads(json.dumps(fcfg["t3_orchestrator_target"]))
    elif is_rev:
        med_src = fcfg.get("t3_reviewer_target") or fcfg["t3_target"]
        if "t3_reviewer_high_target" in fcfg:
            high_src = fcfg["t3_reviewer_high_target"]
        elif "t3_reviewer_target" in fcfg:
            high_src = fcfg["t3_reviewer_target"]
        else:
            high_src = fcfg.get("t3_high_target") or med_src
        target = json.loads(json.dumps(high_src if use_high else med_src))
    else:
        med_src = fcfg["t3_target"]
        high_src = fcfg.get("t3_high_target") or med_src
        target = json.loads(json.dumps(high_src if use_high else med_src))
    for cand_t in (target, med_src, high_src):
        inferred = infer_family(cand_t.get("providerInstanceId", ""), cand_t.get("model", ""), cfg)
        if not inferred or inferred != fcfg.get("family"):
            halt("INVALID_OR_MISMATCHED_CONFIG_TARGET", slot=role_kind, declared=fcfg.get("family"), inferred=inferred, model=cand_t.get("model"))
    out: dict[str, Any] = {
        "family": fcfg["family"],
        "role_type": "reviewer" if is_rev else role_kind,
        "target": target,
        # v4 effort tiering picks per job: medium by default, high for high-risk R1 and council.
        "targets": {"medium": json.loads(json.dumps(med_src)), "high": json.loads(json.dumps(high_src))},
        "quota_sources": json.loads(json.dumps(fcfg.get("quota_sources", []))),
        "same_family_distinct_model": False,
    }
    if isinstance(fcfg.get("instances"), list) and fcfg["instances"]:
        insts = json.loads(json.dumps(fcfg["instances"]))
        if any(not isinstance(it, dict) or not str(it.get("providerInstanceId") or "").strip() or not isinstance(it.get("quota_sources"), list) or not it["quota_sources"] for it in insts):
            halt("INVALID_CONFIG_INSTANCES", family=family)
        out["instances"] = insts
    return out

def apply_overrides(roles: dict[str, Any], targets: list[str], sources: list[str], cfg: dict[str, Any]) -> None:
    for spec in targets:
        if "=" not in spec or len(spec.split("=", 1)[1].split(":")) < 2:
            halt("INVALID_OVERRIDE_TARGET", spec=spec)
        slot, rhs = spec.split("=", 1)
        if slot not in roles:
            halt("UNKNOWN_OVERRIDE_SLOT", slot=slot)
        parts = rhs.split(":")
        prov, model = parts[0].strip(), parts[1].strip()
        opts = {
            k.strip(): v.strip()
            for kv in (parts[2].split(",") if len(parts) >= 3 and parts[2].strip() else [])
            if "=" in kv for k, v in [kv.split("=", 1)]
        }
        fam = infer_family(prov, model, cfg)
        if not fam:
            halt("AMBIGUOUS_OR_GROUP_TARGET_FAMILY", slot=slot, model=model)
        roles[slot]["family"] = fam
        roles[slot]["target"] = {"providerInstanceId": prov, "model": model, "options": opts}
        roles[slot]["targets"] = {"medium": dict(roles[slot]["target"]), "high": dict(roles[slot]["target"])}
        roles[slot].pop("instances", None)
        roles[slot].pop("active_instance_id", None)
        if fam in cfg.get("families", {}):
            roles[slot]["quota_sources"] = json.loads(json.dumps(cfg["families"][fam].get("quota_sources", [])))

    for spec in sources:
        if "=" not in spec or len(spec.split("=", 1)[1].split(":")) < 2:
            halt("INVALID_OVERRIDE_SOURCE", spec=spec)
        slot, rhs = spec.split("=", 1)
        if slot not in roles:
            halt("UNKNOWN_OVERRIDE_SLOT", slot=slot)
        parts = rhs.split(":")
        src: dict[str, Any] = {"provider": parts[0].strip(), "kind": parts[1].strip()}
        if len(parts) >= 3 and parts[2].strip():
            ex = parts[2].strip()
            if ex == "allow_unmetered":
                src["allow_unmetered"] = True
            elif src["kind"] == "balance":
                try:
                    src["floor"] = float(ex)
                except ValueError:
                    halt("INVALID_BALANCE_FLOOR", spec=spec)
            else:
                src["pool"] = ex
        roles[slot]["quota_sources"] = [src]
        roles[slot].pop("instances", None)
        roles[slot].pop("active_instance_id", None)

def build_code_author_models(roles: dict[str, Any], imp_mode: str, code_authors: list[str]) -> dict[str, set[str]]:
    imp = roles.get("implementer") or {}
    orch = roles.get("orchestrator") or {}
    out: dict[str, set[str]] = {}
    for fam in code_authors:
        mods: set[str] = set()
        if imp.get("family") == fam:
            mods |= role_models(imp)
            if imp_mode == "self" and orch.get("family") == fam:
                mods |= role_models(orch)
        out[fam] = mods
    return out

def build_plan_author_models(roles: dict[str, Any], imp_mode: str, plan_authors: list[str]) -> dict[str, set[str]]:
    orch = roles.get("orchestrator") or {}
    imp = roles.get("implementer") or {}
    out: dict[str, set[str]] = {}
    for fam in plan_authors:
        mods: set[str] = set()
        if orch.get("family") == fam:
            mods |= role_models(orch)
            if imp_mode == "self" and imp.get("family") == fam:
                mods |= role_models(imp)
        out[fam] = mods
    return out

def check_heterogeneity(
    code_authors: list[str], rev_roles: dict[str, dict[str, Any]], *,
    author_models: dict[str, set[str]] | None = None, risk: str = "normal", allow_same_family: bool = False,
) -> list[str]:
    errs: list[str] = []
    authors = set(code_authors)
    seen: dict[str, str] = {}
    same_fam_slots: list[str] = []
    cross_fam_slots: list[str] = []
    if not rev_roles:
        return ["no reviewer slots configured"]
    if risk == "high" and len(rev_roles) < 2:
        errs.append(f"high risk requires at least 2 reviewers, got {sorted(rev_roles)}")
    for sname, s in rev_roles.items():
        fam = s.get("family")
        raw_models = [str((t or {}).get("model") or "") for t in [s.get("target"), *((s.get("targets") or {}).values())] if isinstance(t, dict)]
        model = str((s.get("target") or {}).get("model") or "")
        if not fam or not model or any(is_routing_group(m) for m in raw_models if m):
            errs.append(f"{sname}: invalid family or group target {model!r}")
            continue
        if fam in seen:
            errs.append(f"{sname} shares family '{fam}' with {seen[fam]}")
            continue
        seen[fam] = sname
        if fam in authors:
            slot_allowed = bool(allow_same_family or s.get("same_family_distinct_model"))
            amods = (author_models or {}).get(fam) or set()
            smods = role_models(s)
            if not slot_allowed:
                errs.append(f"{sname} family '{fam}' intersects code_author_families {sorted(authors)}")
            elif not amods:
                errs.append(f"{sname}: cannot verify distinct model against author family '{fam}' with unknown model")
            elif not smods or (smods & amods):
                errs.append(f"{sname} model {sorted(smods)} overlaps author model {sorted(amods)} in family '{fam}'")
            elif same_fam_slots:
                errs.append(f"{sname}: at most 1 same-family distinct-model reviewer allowed (already {same_fam_slots[0]})")
            elif len(rev_roles) == 1 and not allow_same_family:
                errs.append(f"{sname}: single-reviewer same-family requires explicit --allow-same-family-model")
            else:
                same_fam_slots.append(sname)
        else:
            cross_fam_slots.append(sname)
    if risk == "high" and len(cross_fam_slots) < 1:
        errs.append("high risk requires at least 1 strictly cross-family reviewer")
    return errs

def select_p2_slots(
    plan_authors: list[str], rev_names: list[str], roles: dict[str, Any], needed: int, risk: str,
    plan_author_models: dict[str, set[str]] | None = None,
) -> list[str]:
    cross = [s for s in rev_names if roles[s]["family"] not in plan_authors]
    same_dist = [
        s for s in rev_names
        if s not in cross and roles[s].get("same_family_distinct_model")
        and bool((plan_author_models or {}).get(roles[s]["family"]))
        and not (role_models(roles[s]) & ((plan_author_models or {}).get(roles[s]["family"]) or set()))
    ]
    if risk == "high" and len(cross) < 1:
        halt("HETEROGENEITY_VIOLATION", detail=f"High-risk plan review needs >=1 strictly cross-family reviewer disjoint from {plan_authors}")
    eligible = cross + same_dist
    if risk != "high":
        needed = max(1, min(needed, len(eligible)))
    if len(eligible) < needed:
        halt("HETEROGENEITY_VIOLATION", detail=f"Need {needed} plan reviewer(s) disjoint from {plan_authors}, found {eligible}")
    return eligible[:needed]


# ---------------------------------------------------------------------------
# Quota evaluation (D1 per-account & per-source isolation + instance pools)
# ---------------------------------------------------------------------------

def parse_magpie_quota(raw: str) -> tuple[list[Any] | None, str | None]:
    ad = quota.get_parser_adapter("magpie_json")
    assert ad is not None
    return ad.parse(raw)

def parse_agy_usage(
    raw: str, *, provider: str = "agy-cli", kind: str = "subscription",
) -> tuple[list[dict[str, Any]] | None, str | None]:
    ad = quota.get_parser_adapter("agy_usage_json")
    assert ad is not None
    ctx = quota.QuotaParseContext(provider=provider, kind=kind, requested_targets=((provider, kind),))
    return ad.parse(raw, ctx)

parse_balance = quota.parse_balance

_QUOTA_RETRY_SLEEP_S = 0.5
_AGY_QUOTA_PROVIDERS = quota.AGY_QUOTA_PROVIDERS
_AGY_QUOTA_CMD = ["agy", "-p", "/usage", "--output-format", "json"]
_AGY_QUOTA_TIMEOUT_S = 20
_AGY_SYNTHETIC_SSH = "127.0.0.1 0 127.0.0.1 0"
_MAX_QUOTA_HTTP_BYTES = 1_048_576
_RETRYABLE_HTTP_CODES = frozenset({408, 429, 500, 502, 503, 504})
_AGY_UNSET_ENV = (
    "GEMINI_HOME",
    "AGY_ACP_FORCE_FILE_STORAGE",
    "ANTIGRAVITY_APP_DATA_DIR",
    "ANTIGRAVITY_LS_ADDRESS",
    "ANTIGRAVITY_CSRF_TOKEN",
    "ANTIGRAVITY_AGENT",
    "ANTIGRAVITY_CONVERSATION_ID",
    "ANTIGRAVITY_TRAJECTORY_ID",
    "ANTIGRAVITY_PROJECT_ID",
    "ANTIGRAVITY_SOURCE_METADATA",
    "ANTIGRAVITY_AGENTAPI_EXE",
    "ANTIGRAVITY_LS_VERSION",
)

def build_agy_quota_env() -> dict[str, str | None]:
    env: dict[str, str | None] = {k: None for k in _AGY_UNSET_ENV}
    env.update({k: None for k in os.environ if k.startswith(("ANTIGRAVITY_", "AGY_ACP_"))})
    env["BROWSER"] = "true"
    env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
    if os.environ.get("SSH_CONNECTION", "").strip() == _AGY_SYNTHETIC_SSH:
        env["SSH_CONNECTION"] = None
    return env

def _coerce_exc_text(val: str | bytes | None) -> str:
    if isinstance(val, bytes):
        return val.decode("utf-8", errors="replace")
    return val or ""


class QuotaTransportResult(NamedTuple):
    payload: str | None
    error: str | None = None
    retryable: bool = False


class QuotaTransport(Protocol):
    def fetch(self) -> QuotaTransportResult:
        ...


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)


def http_open(req: urllib.request.Request, timeout: float = 15.0) -> Any:
    opener = urllib.request.build_opener(_NoRedirectHandler())
    return opener.open(req, timeout=timeout)


class FileQuotaTransport:
    def __init__(self, path: Path) -> None:
        self.path = path

    def fetch(self) -> QuotaTransportResult:
        if not self.path.exists():
            return QuotaTransportResult(None, f"Missing {self.path}", False)
        try:
            return QuotaTransportResult(self.path.read_text(encoding="utf-8"), None, False)
        except (OSError, UnicodeDecodeError) as exc:
            return QuotaTransportResult(None, f"Failed reading {self.path}: {exc}", False)


class CliQuotaTransport:
    def __init__(
        self,
        argv: list[str],
        *,
        timeout_s: float = 30.0,
        env_fn: Callable[[], dict[str, str | None]] | None = None,
        stdin_text: str | None = None,
        auth_error_detector: Callable[[str], bool] | None = None,
        auth_error_message: str = "CLI authentication required",
        binary_label: str | None = None,
    ) -> None:
        self.argv = list(argv)
        self.timeout_s = timeout_s
        self.env_fn = env_fn
        self.stdin_text = stdin_text
        self.auth_error_detector = auth_error_detector
        self.auth_error_message = auth_error_message
        self.binary_label = binary_label or (argv[0] if argv else "cli")

    def fetch(self) -> QuotaTransportResult:
        env_override = self.env_fn() if self.env_fn is not None else None
        try:
            r = run_cmd(self.argv, env=env_override, stdin_text=self.stdin_text, timeout=int(math.ceil(self.timeout_s)))
        except OSError as exc:
            is_enoent = isinstance(exc, FileNotFoundError) or exc.errno == errno.ENOENT
            msg = f"{self.binary_label} binary unavailable: {exc}" if is_enoent else str(exc)
            return QuotaTransportResult(None, msg, not is_enoent)
        except subprocess.TimeoutExpired as exc:
            captured = f"{_coerce_exc_text(exc.stdout)}\n{_coerce_exc_text(exc.stderr)}"
            if self.auth_error_detector and self.auth_error_detector(captured):
                return QuotaTransportResult(None, self.auth_error_message, False)
            return QuotaTransportResult(None, str(exc), True)
        combined_out = f"{r.stdout or ''}\n{r.stderr or ''}"
        if r.returncode != 0:
            if self.auth_error_detector and self.auth_error_detector(combined_out):
                return QuotaTransportResult(None, self.auth_error_message, False)
            detail = (r.stderr or r.stdout or "").strip()[:200]
            return QuotaTransportResult(None, f"rc={r.returncode}" + (f": {detail}" if detail else ""), True)
        return QuotaTransportResult(r.stdout, None, True)


class HttpQuotaTransport:
    def __init__(
        self,
        url: str,
        *,
        method: str = "GET",
        headers: dict[str, str] | None = None,
        token_env: str | None = None,
        header_env: dict[str, str] | None = None,
        timeout_s: float = 15.0,
    ) -> None:
        self.url = url
        self.method = method
        self.headers = dict(headers or {})
        self.token_env = token_env
        self.header_env = dict(header_env or {})
        self.timeout_s = timeout_s

    def fetch(self) -> QuotaTransportResult:
        req_headers = {"Accept": "application/json", **self.headers}
        if self.token_env:
            tok = (os.environ.get(self.token_env) or "").strip()
            if not tok:
                return QuotaTransportResult(None, f"Missing env var {self.token_env} for HTTP quota transport", False)
            if "\r" in tok or "\n" in tok:
                return QuotaTransportResult(None, f"Invalid control characters in env var {self.token_env}", False)
            try:
                tok.encode("latin-1")
            except UnicodeEncodeError:
                return QuotaTransportResult(None, f"Non-latin-1 characters in env var {self.token_env}", False)
            req_headers["Authorization"] = f"Bearer {tok}"
        for hname, env_name in self.header_env.items():
            hval = (os.environ.get(env_name) or "").strip()
            if not hval:
                return QuotaTransportResult(None, f"Missing env var {env_name} for HTTP quota transport", False)
            if "\r" in hval or "\n" in hval:
                return QuotaTransportResult(None, f"Invalid control characters in env var {env_name}", False)
            try:
                hval.encode("latin-1")
            except UnicodeEncodeError:
                return QuotaTransportResult(None, f"Non-latin-1 characters in env var {env_name}", False)
            req_headers[hname] = hval

        try:
            req = urllib.request.Request(self.url, headers=req_headers, method=self.method)
            with http_open(req, timeout=self.timeout_s) as resp:
                status = int(getattr(resp, "status", 200) or 200)
                if 300 <= status < 400:
                    return QuotaTransportResult(None, f"HTTP redirect ({status}) refused on quota endpoint", False)
                if status >= 400:
                    return QuotaTransportResult(None, f"HTTP {status} from quota endpoint", status in _RETRYABLE_HTTP_CODES)
                raw_bytes = resp.read(_MAX_QUOTA_HTTP_BYTES + 1)
        except urllib.error.HTTPError as exc:
            code = int(exc.code)
            if 300 <= code < 400:
                return QuotaTransportResult(None, f"HTTP redirect ({code}) refused on quota endpoint", False)
            return QuotaTransportResult(None, f"HTTP {code} from quota endpoint", code in _RETRYABLE_HTTP_CODES)
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            return QuotaTransportResult(None, f"HTTP quota transport error: {type(reason).__name__}", True)
        except ValueError:
            return QuotaTransportResult(None, "HTTP quota transport rejected request: invalid header or URL", False)

        if len(raw_bytes) > _MAX_QUOTA_HTTP_BYTES:
            return QuotaTransportResult(None, f"HTTP quota response exceeds {_MAX_QUOTA_HTTP_BYTES} bytes", False)
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            return QuotaTransportResult(None, "HTTP quota response is not valid UTF-8", False)
        return QuotaTransportResult(text, None, True)


def _build_custom_transport(tspec: dict[str, Any]) -> QuotaTransport:
    tkind = tspec["kind"]
    if tkind == "file":
        return FileQuotaTransport(Path(tspec["path"]))
    if tkind == "cli":
        sanitize = bool(tspec.get("sanitize_agy_env"))
        return CliQuotaTransport(
            tspec["argv"],
            timeout_s=float(tspec.get("timeout_s", 30.0)),
            env_fn=build_agy_quota_env if sanitize else None,
            stdin_text=tspec.get("stdin_text"),
            auth_error_detector=quota.is_agy_auth_error if sanitize else None,
            auth_error_message="agy CLI authentication required" if sanitize else "CLI authentication required",
        )
    return HttpQuotaTransport(
        tspec["url"],
        method=tspec.get("method", "GET"),
        headers=tspec.get("headers"),
        token_env=tspec.get("token_env"),
        header_env=tspec.get("header_env"),
        timeout_s=float(tspec.get("timeout_s", 15.0)),
    )


def execute_quota_channel(
    transport: QuotaTransport,
    adapter: quota.QuotaParserAdapter,
    ctx: quota.QuotaParseContext,
    *,
    channel_id: str | None = None,
    retry_once: bool = True,
) -> tuple[list[Any] | None, str | None]:
    """Run decoupled `Transport.fetch() -> Adapter.parse()` with bounded transient retry and channel attribution."""
    t_res = transport.fetch()
    err: str | None = t_res.error
    retryable = t_res.retryable
    if t_res.payload is not None and err is None:
        parsed, perr = adapter.parse(t_res.payload, ctx)
        if parsed is not None and perr is None:
            return _stamp_channel_entries(parsed, channel_id), None
        err = perr
        if perr and adapter.is_non_retryable_error(perr):
            retryable = False
    if not (retry_once and retryable):
        return None, err or "quota channel failed"
    if _QUOTA_RETRY_SLEEP_S > 0:
        time.sleep(_QUOTA_RETRY_SLEEP_S)
    t_res2 = transport.fetch()
    if t_res2.payload is None or t_res2.error is not None:
        return None, t_res2.error or err or "quota channel failed"
    parsed2, perr2 = adapter.parse(t_res2.payload, ctx)
    if parsed2 is None or perr2 is not None:
        return None, perr2 or err or "quota parse failed"
    return _stamp_channel_entries(parsed2, channel_id), None


def _stamp_channel_entries(entries: list[Any], channel_id: str | None) -> list[Any]:
    if not channel_id:
        return list(entries)
    return [{**e, "_channel_id": channel_id} if isinstance(e, dict) else e for e in entries]


def _instance_share_key(s: dict[str, Any], qpol: dict[str, Any] | None = None) -> tuple[str, str, str]:
    cid = quota.source_channel_id(s, qpol)
    merged, _ = quota.effective_source_config(s, qpol)
    prov = str(merged.get("provider") or s.get("provider") or "").strip()
    eff_kind = str(merged.get("kind") or s.get("kind") or "subscription").strip()
    kind_bucket = "balance" if eff_kind == "balance" else "subscription_or_plan"
    return (cid, prov, kind_bucket)


def _annotate_instance_sources(
    insts: list[Any], rtype: str, qpol: dict[str, Any] | None = None,
) -> list[tuple[str, list[dict[str, Any]]]]:
    multi = len(insts) > 1
    per_inst_raw: list[tuple[str, list[dict[str, Any]]]] = []
    share_counts: dict[tuple[str, str, str], int] = {}
    for inst in insts:
        if not isinstance(inst, dict):
            continue
        iid = str(inst.get("providerInstanceId") or "").strip()
        srcs = [s for s in (inst.get("quota_sources") or []) if isinstance(s, dict)]
        per_inst_raw.append((iid, srcs))
        for skey in {_instance_share_key(s, qpol) for s in srcs}:
            share_counts[skey] = share_counts.get(skey, 0) + 1
    annotated: list[tuple[str, list[dict[str, Any]]]] = []
    for iid, srcs in per_inst_raw:
        out_srcs: list[dict[str, Any]] = []
        for s in srcs:
            skey = _instance_share_key(s, qpol)
            out_srcs.append({
                **s,
                "_role_type": rtype,
                "_multi_instance": multi,
                "_shared_multi_channel": bool(multi and share_counts.get(skey, 0) > 1),
            })
        annotated.append((iid, out_srcs))
    return annotated


def collect_slot_sources(slots: list[dict[str, Any] | None], qpol: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for slot in slots:
        if not isinstance(slot, dict):
            continue
        rtype = str(slot.get("role_type") or "reviewer")
        insts = slot.get("instances")
        if isinstance(insts, list) and insts:
            for _, srcs in _annotate_instance_sources(insts, rtype, qpol):
                out.extend(srcs)
        else:
            out.extend({**s, "_role_type": rtype} for s in (slot.get("quota_sources") or []) if isinstance(s, dict))
    return out

def _quota_source_matches_entry(src: dict[str, Any], entry: dict[str, Any], qpol: dict[str, Any]) -> bool:
    merged, err = quota.effective_source_config(src, qpol)
    if err:
        return False
    prov = merged.get("provider")
    if not prov or entry.get("provider") != prov:
        return False
    exp_cid = quota.source_channel_id(src, qpol)
    if entry.get("_channel_id") not in (None, exp_cid):
        return False
    exp_kind, user_filter = merged.get("kind"), merged.get("user")
    if exp_kind == "balance":
        return False
    if user_filter and entry.get("user") != user_filter:
        return False
    if exp_kind:
        allowed_kinds = {"subscription", "plan"} if exp_kind == "subscription" else {exp_kind}
        if entry.get("kind") not in allowed_kinds:
            return False
    return True

def _entry_usable_for_source(src: dict[str, Any], entry: dict[str, Any], qpol: dict[str, Any], now: dt.datetime) -> bool:
    rtype = str(src.get("_role_type") or "reviewer")
    return eval_quota_source(src, [entry], rtype, qpol, now)["state"] in ("OK", "WAIT")

def quota_source_missing_provider(
    src: dict[str, Any], raw_entries: list[Any], qpol: dict[str, Any], now: dt.datetime | None = None,
) -> str | None:
    merged, err = quota.effective_source_config(src, qpol)
    if err:
        return None
    prov = merged.get("provider")
    if not prov or merged.get("kind") == "balance":
        return None
    ts = now or now_utc()
    rtype = str(src.get("_role_type") or "reviewer")
    if eval_quota_source(src, raw_entries, rtype, qpol, ts)["state"] in ("OK", "WAIT"):
        return None
    return str(prov)

def _merge_quota_entries(
    base: list[Any], extra: list[Any], required_sources: list[dict[str, Any]], qpol: dict[str, Any], now: dt.datetime,
) -> list[Any]:
    """Merge usable subscription/plan dict entries keyed by `(provider, kind, user, name, _channel_id)` while preserving balance entries."""
    out = list(base)
    for ne in extra:
        if not (
            isinstance(ne, dict) and ne.get("provider") and ne.get("kind") != "balance"
            and not ne.get("error") and isinstance(ne.get("windows"), list)
        ):
            continue
        matched_srcs = [s for s in required_sources if _quota_source_matches_entry(s, ne, qpol)]
        check_srcs = matched_srcs or [{"provider": ne["provider"], "kind": ne.get("kind") or "subscription", "user": ne.get("user")}]
        if not any(_entry_usable_for_source(s, ne, qpol, now) for s in check_srcs):
            continue
        nkey = (ne.get("provider"), ne.get("kind"), ne.get("user"), ne.get("name"), ne.get("_channel_id"))
        match_idx: int | None = None
        for idx, oe in enumerate(out):
            if not (isinstance(oe, dict) and oe.get("kind") != "balance"):
                continue
            okey = (oe.get("provider"), oe.get("kind"), oe.get("user"), oe.get("name"), oe.get("_channel_id"))
            if okey == nkey:
                match_idx = idx
                oe_usable = any(_entry_usable_for_source(s, oe, qpol, now) for s in check_srcs)
                if ne.get("user") is not None or ne.get("name") is not None or not oe_usable:
                    break
        if match_idx is not None:
            oe = out[match_idx]
            if any(
                _entry_usable_for_source(s, oe, qpol, now) and not _entry_usable_for_source(s, ne, qpol, now)
                for s in check_srcs
            ):
                continue
            out[match_idx] = ne
        elif ne not in out:
            out.append(ne)
    return out

def _strip_agy_subscription_entries(entries: list[Any]) -> list[Any]:
    return [
        e for e in entries
        if not (isinstance(e, dict) and e.get("provider") in _AGY_QUOTA_PROVIDERS and e.get("kind") != "balance")
    ]

def _fetch_magpie_channel(
    magpie_sources: list[dict[str, Any]], pol: dict[str, Any], *, adapter_name: str = "magpie_json", channel_id: str = "builtin:magpie",
) -> tuple[list[Any] | None, str | None]:
    ad = quota.get_parser_adapter(adapter_name)
    if ad is None:
        return None, f"Unknown quota parser adapter {adapter_name!r}"
    targets = tuple(dict.fromkeys(
        (str(m.get("provider") or ""), str(m.get("kind") or "subscription"))
        for s in magpie_sources for m, e in [quota.effective_source_config(s, pol)] if not e and m.get("provider")
    ))
    ctx = quota.QuotaParseContext(requested_targets=targets)
    t1 = CliQuotaTransport(["magpie", "quota", "--json"], timeout_s=30.0, binary_label="magpie")
    res1 = t1.fetch()
    if res1.payload is None or res1.error is not None:
        return None, f"magpie quota failed: {res1.error}"
    raw_entries, err = ad.parse(res1.payload, ctx)
    if err or raw_entries is None:
        return None, err
    entries = _stamp_channel_entries(_strip_agy_subscription_entries(raw_entries), channel_id)
    if not magpie_sources or adapter_name != "magpie_json":
        return entries, None
    now = now_utc()
    missing_srcs = [s for s in magpie_sources if quota_source_missing_provider(s, entries, pol, now)]
    missing_provs = list(dict.fromkeys(str(s["provider"]) for s in missing_srcs if s.get("provider")))
    if not missing_provs:
        return entries, None
    if _QUOTA_RETRY_SLEEP_S > 0:
        time.sleep(_QUOTA_RETRY_SLEEP_S)
    res2 = t1.fetch()
    now = now_utc()
    if res2.payload is not None and res2.error is None:
        retry_entries, err2 = ad.parse(res2.payload, ctx)
        if not err2 and retry_entries is not None:
            stamped2 = _stamp_channel_entries(_strip_agy_subscription_entries(retry_entries), channel_id)
            entries = _merge_quota_entries(entries, stamped2, magpie_sources, pol, now)
    missing_srcs = [s for s in magpie_sources if quota_source_missing_provider(s, entries, pol, now)]
    missing_provs = list(dict.fromkeys(str(s["provider"]) for s in missing_srcs if s.get("provider")))
    if missing_provs:
        t3 = CliQuotaTransport(["magpie", "quota", *missing_provs, "--json"], timeout_s=30.0, binary_label="magpie")
        res3 = t3.fetch()
        now = now_utc()
        if res3.payload is not None and res3.error is None:
            targeted_entries, err3 = ad.parse(res3.payload, ctx)
            if not err3 and targeted_entries is not None:
                stamped3 = _stamp_channel_entries(_strip_agy_subscription_entries(targeted_entries), channel_id)
                entries = _merge_quota_entries(entries, stamped3, magpie_sources, pol, now)
    return entries, None

def _source_error_entries(
    srcs: list[dict[str, Any]], pol: dict[str, Any], channel_id: str, error_msg: str,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str | None]] = set()
    for s in srcs:
        merged, _ = quota.effective_source_config(s, pol)
        prov = str(merged.get("provider") or s.get("provider") or "").strip()
        eff_kind = str(merged.get("kind") or s.get("kind") or "subscription").strip()
        user_val = merged.get("user") if isinstance(merged.get("user"), str) else None
        if not prov or (prov, eff_kind, user_val) in seen:
            continue
        seen.add((prov, eff_kind, user_val))
        out.append({
            "provider": prov,
            "kind": eff_kind,
            **({"user": user_val} if user_val else {}),
            "_channel_id": channel_id,
            "error": error_msg,
        })
    return out

def fetch_quota(
    required_sources: list[dict[str, Any]] | None = None, qpol: dict[str, Any] | None = None,
) -> tuple[list[Any] | None, str | None]:
    pol = qpol if isinstance(qpol, dict) else {}
    req = list(required_sources or [])
    if qfile := os.environ.get("DEV_LOOP_QUOTA_FILE"):
        adapter_name = (os.environ.get("DEV_LOOP_QUOTA_ADAPTER") or "magpie_json").strip() or "magpie_json"
        ad = quota.get_parser_adapter(adapter_name)
        if ad is None:
            return None, f"Unknown quota parser adapter {adapter_name!r}"
        targets = tuple(dict.fromkeys(
            (str(m.get("provider") or ""), str(m.get("kind") or "subscription"))
            for s in req for m, e in [quota.effective_source_config(s, pol)] if not e and m.get("provider")
        ))
        f_res = FileQuotaTransport(Path(qfile)).fetch()
        if f_res.payload is None or f_res.error is not None:
            return None, f_res.error
        return ad.parse(f_res.payload, quota.QuotaParseContext(requested_targets=targets))

    if not req:
        return _fetch_magpie_channel([], pol)

    # Group required sources by deterministic channel_id so identical (transport, adapter) channels coalesce.
    grouped: dict[str, tuple[dict[str, Any], list[dict[str, Any]]]] = {}
    for s in req:
        ch = quota.normalize_source_channel(s, pol)
        cid = ch["channel_id"]
        if cid not in grouped:
            grouped[cid] = (ch, [s])
        else:
            grouped[cid][1].append(s)

    combined: list[Any] = []
    backend_errors: list[str] = []
    any_channel_succeeded = False
    has_scoped_or_config_err = False

    for cid, (ch, srcs) in grouped.items():
        mode = ch["mode"]
        if mode == "invalid":
            has_scoped_or_config_err = True
            combined.extend(_source_error_entries(srcs, pol, cid, str(ch["error"] or "Invalid quota channel")))
            continue

        if mode == "builtin_magpie":
            m_entries, m_err = _fetch_magpie_channel(srcs, pol, adapter_name=str(ch["adapter"]), channel_id=cid)
            if m_entries is not None and m_err is None:
                any_channel_succeeded = True
                combined.extend(m_entries)
            else:
                msg = m_err or "magpie quota failed"
                backend_errors.append(msg)
                combined.extend(_source_error_entries(srcs, pol, cid, msg))
            continue

        if mode == "builtin_agy":
            unscoped_srcs: list[dict[str, Any]] = []
            scoped_errs: list[dict[str, Any]] = []
            for s in srcs:
                merged, _ = quota.effective_source_config(s, pol)
                u_val = merged.get("user") if isinstance(merged.get("user"), str) else None
                if u_val or s.get("_multi_instance"):
                    has_scoped_or_config_err = True
                    why = (
                        f"agy /usage cannot verify user {u_val!r}; omit user filter or set DEV_LOOP_QUOTA_FILE"
                        if u_val
                        else "agy /usage reads a single global CLI login and cannot distinguish multiple instances"
                    )
                    scoped_errs.extend(_source_error_entries([s], pol, cid, why))
                else:
                    unscoped_srcs.append(s)
            if unscoped_srcs:
                ad = quota.get_parser_adapter(str(ch["adapter"]))
                assert ad is not None
                targets = tuple(dict.fromkeys(
                    (str(m["provider"]), str(m["kind"]))
                    for s in unscoped_srcs for m, _ in [quota.effective_source_config(s, pol)]
                ))
                t_agy = CliQuotaTransport(
                    _AGY_QUOTA_CMD,
                    timeout_s=float(_AGY_QUOTA_TIMEOUT_S),
                    env_fn=build_agy_quota_env,
                    stdin_text="",
                    auth_error_detector=quota.is_agy_auth_error,
                    auth_error_message="agy CLI authentication required",
                    binary_label="agy",
                )
                ctx = quota.QuotaParseContext(
                    provider=targets[0][0], kind=targets[0][1], requested_targets=targets,
                )
                a_entries, a_err = execute_quota_channel(t_agy, ad, ctx, channel_id=cid, retry_once=True)
                if a_entries is not None and a_err is None:
                    any_channel_succeeded = True
                    combined.extend(a_entries)
                else:
                    msg = f"agy /usage failed: {a_err}"
                    backend_errors.append(msg)
                    combined.extend(_source_error_entries(unscoped_srcs, pol, cid, msg))
            combined.extend(scoped_errs)
            continue

        # Custom transport + adapter channel
        ad = quota.get_parser_adapter(str(ch["adapter"]))
        assert ad is not None
        targets_custom = tuple(dict.fromkeys(
            (str(m["provider"]), str(m["kind"]))
            for s in srcs for m, e in [quota.effective_source_config(s, pol)] if not e and m.get("provider")
        ))
        first_p, first_k = targets_custom[0] if targets_custom else ("", "subscription")
        ctx_c = quota.QuotaParseContext(provider=first_p, kind=first_k, requested_targets=targets_custom)
        t_custom = _build_custom_transport(ch["transport"])
        c_entries, c_err = execute_quota_channel(t_custom, ad, ctx_c, channel_id=cid, retry_once=True)
        if c_entries is not None and c_err is None:
            any_channel_succeeded = True
            combined.extend(c_entries)
        else:
            msg = c_err or "custom quota channel failed"
            backend_errors.append(msg)
            combined.extend(_source_error_entries(srcs, pol, cid, msg))

    if not any_channel_succeeded and not has_scoped_or_config_err and backend_errors:
        return None, "; ".join(backend_errors)
    return combined, None

def eval_quota_source(src: dict[str, Any], raw_entries: list[Any], role_type: str, policy: dict[str, Any], now: dt.datetime) -> dict[str, Any]:
    ch = quota.normalize_source_channel(src, policy)
    prov = ch["provider"] or str(src.get("provider") or "")
    if ch["error"] is not None:
        return {"state": "HALT", "provider": prov, "reason": "INVALID_QUOTA_CHANNEL", "details": [ch["error"]]}
    merged, _ = quota.effective_source_config(src, policy)
    exp_kind, pool_filter, user_filter = merged.get("kind"), merged.get("pool"), merged.get("user")
    exp_cid = ch["channel_id"]
    entries = [e for e in raw_entries if isinstance(e, dict)]
    matching = [
        e for e in entries
        if e.get("provider") == prov
        and e.get("_channel_id") in (None, exp_cid)
        and (not user_filter or e.get("user") == user_filter)
    ]
    if exp_kind:
        allowed_kinds = {"subscription", "plan"} if exp_kind == "subscription" else {exp_kind}
        matching = [e for e in matching if e.get("kind") in allowed_kinds]
    if not matching:
        if exp_kind == "balance" and merged.get("allow_unmetered"):
            return {"state": "OK", "provider": prov, "warnings": ["unmetered_allowed"]}
        return {"state": "HALT", "provider": prov, "reason": "PROVIDER_NOT_FOUND"}

    def _live_identity_err(lbl: str, e: dict[str, Any]) -> str | None:
        if e.get("_channel_id") is None:
            return None
        is_singleton = bool(e.get("singleton_login") or e.get("_agy_global_cli") or ch["singleton_login"])
        if is_singleton and (user_filter or src.get("_multi_instance")):
            return f"{lbl}: singleton CLI login cannot verify per-user filter or distinguish multiple instances"
        if src.get("_shared_multi_channel") and not user_filter:
            return f"{lbl}: shared quota channel cannot distinguish multiple instances without per-user filter"
        return None

    kind = exp_kind or matching[0].get("kind") or "subscription"
    if kind == "balance":
        floors, ready, low, errs = policy.get("balance_floors", {}), 0, [], []
        for idx, e in enumerate(matching):
            lbl = f"{prov}#{idx}"
            if id_err := _live_identity_err(lbl, e):
                errs.append(id_err)
                continue
            if e.get("error"):
                errs.append(f"{lbl}: {e['error']}")
                continue
            if e.get("balance") is None:
                if merged.get("allow_unmetered"):
                    ready += 1
                else:
                    errs.append(f"{lbl}: missing balance")
                continue
            amt, cur = parse_balance(e.get("balance"))
            if amt is None or cur is None:
                errs.append(f"{lbl}: unparseable balance {e.get('balance')!r}")
                continue
            fl = float(merged.get("floor", floors.get(cur, floors.get("default", 0.0))))
            if amt > fl:
                ready += 1
            else:
                low.append(f"{lbl}: {e['balance']} <= {fl} {cur}")
        if ready:
            return {"state": "OK", "provider": prov, "warnings": errs}
        return {"state": "HALT", "provider": prov, "reason": "INSUFFICIENT_BALANCE" if low else "BALANCE_READ_ERROR", "details": low + errs}

    ignored = {w.lower() for w in policy.get("ignored_windows", [])}
    rfl = policy.get("role_floors", {}).get(role_type, {"5h": 10.0, "7d": 8.0})
    f5, f7 = float(merged.get("floor_5h", rfl.get("5h", 10.0))), float(merged.get("floor_7d", rfl.get("7d", 8.0)))
    f_unk, ready_n, waits, errs = max(f5, f7), 0, [], []

    for idx, e in enumerate(matching):
        lbl = f"{prov}#{idx}"
        if id_err := _live_identity_err(lbl, e):
            errs.append(id_err)
            continue
        if src.get("_multi_instance") and (e.get("singleton_login") or e.get("_agy_global_cli")):
            errs.append(f"{lbl}: singleton CLI login cannot distinguish multiple instances")
            continue
        if e.get("error") or not isinstance(e.get("windows"), list):
            errs.append(f"{lbl}: {e.get('error') or 'windows not a list'}")
            continue
        local_errs, resets, missing_reset, seen_coded, has_unlim = [], [], False, 0, False
        for w in e["windows"]:
            if not isinstance(w, dict):
                local_errs.append(f"{lbl}: non-object window")
                continue
            wn = str(w.get("name") or "")
            if wn.lower() in ignored:
                continue
            if pool_filter:
                wp = w.get("pool")
                if (wp is not None and wp != pool_filter) or (wp is None and pool_filter.lower() not in wn.lower()):
                    continue
            if w.get("unlimited") is True:
                has_unlim = True
                continue
            seen_coded += 1
            rem = w.get("remaining")
            if isinstance(rem, bool) or not isinstance(rem, (int, float)) or not math.isfinite(float(rem)):
                local_errs.append(f"{lbl}/{wn}: bad remaining={rem!r}")
                continue
            low_n = wn.lower()
            fl = f5 if ("5 hour" in low_n or "five hour" in low_n or "5h" in low_n) else (f7 if ("7 day" in low_n or "7d" in low_n or "week" in low_n) else f_unk)
            if not (float(rem) > 0.0 and float(rem) >= fl):
                ra = parse_iso(w.get("resetsAt"))
                if ra is None:
                    missing_reset = True
                else:
                    resets.append(ra)
        if local_errs:
            errs.extend(local_errs)
        elif seen_coded == 0:
            if has_unlim:
                ready_n += 1
            else:
                errs.append(f"{lbl}: no applicable windows")
        elif not resets and not missing_reset:
            ready_n += 1
        elif resets and not missing_reset:
            unlock = max(resets)
            if unlock <= now:
                errs.append(f"{lbl}: stale resetsAt {unlock.isoformat()}")
            else:
                waits.append(unlock)
        else:
            errs.append(f"{lbl}: blocked window missing resetsAt")

    if ready_n:
        return {"state": "OK", "provider": prov, "ready_accounts": ready_n, "warnings": errs}
    if waits:
        return {"state": "WAIT", "provider": prov, "unlock_at": min(waits), "warnings": errs}
    return {"state": "HALT", "provider": prov, "reason": "QUOTA_UNAVAILABLE_OR_ERROR", "details": errs}

def apply_slot_instance(slot: dict[str, Any], inst_id: str) -> None:
    slot["active_instance_id"] = inst_id
    if isinstance(slot.get("target"), dict):
        slot["target"]["providerInstanceId"] = inst_id
    for tk in ("medium", "high"):
        if isinstance((slot.get("targets") or {}).get(tk), dict):
            slot["targets"][tk]["providerInstanceId"] = inst_id

def eval_slot_quota(
    slot: dict[str, Any] | None, entries: list[Any], policy: dict[str, Any], now: dt.datetime, *, mutate_instance: bool = False,
) -> dict[str, Any]:
    if not slot:
        return {"state": "HALT", "reason": "UNKNOWN_OR_UNCONFIGURED_SLOT", "warnings": []}
    insts = slot.get("instances")
    if isinstance(insts, list) and insts:
        warnings: list[str] = []
        waits: list[dt.datetime] = []
        inst_halts: list[dict[str, Any]] = []
        chosen_id: str | None = None
        for iid, srcs in _annotate_instance_sources(insts, slot["role_type"], policy):
            res = [eval_quota_source(src, entries, slot["role_type"], policy, now) for src in srcs]
            for r in res:
                warnings.extend(r.get("warnings") or [])
            if any(r["state"] == "OK" for r in res):
                if chosen_id is None:
                    chosen_id = iid
            else:
                iw = [r["unlock_at"] for r in res if r["state"] == "WAIT" and r["unlock_at"] > now]
                if iw:
                    waits.append(min(iw))
                else:
                    inst_halts.append({"instance": iid, "sources": res})
        if chosen_id is not None:
            if mutate_instance:
                apply_slot_instance(slot, chosen_id)
            return {"state": "OK", "instance": chosen_id, "warnings": warnings}
        if waits:
            return {"state": "WAIT", "unlock_at": min(waits), "warnings": warnings}
        return {"state": "HALT", "reason": "INSTANCE_POOL_EXHAUSTED", "instances": inst_halts, "warnings": warnings}
    sources = slot.get("quota_sources") or []
    if not sources:
        return {"state": "HALT", "reason": "UNKNOWN_OR_UNCONFIGURED_SLOT", "warnings": []}
    res = [eval_quota_source(src, entries, slot["role_type"], policy, now) for src in sources]
    warnings = [w for r in res for w in (r.get("warnings") or [])]
    if any(r["state"] == "OK" for r in res):
        return {"state": "OK", "warnings": warnings}
    wlist = [r["unlock_at"] for r in res if r["state"] == "WAIT" and r["unlock_at"] > now]
    if wlist:
        return {"state": "WAIT", "unlock_at": min(wlist), "warnings": warnings}
    return {"state": "HALT", "sources": res, "warnings": warnings}

def select_task_roster(
    cfg: dict[str, Any], imp_fam: str, risk: str, base_roles: dict[str, Any], imp_mode: str,
    plan_authors: list[str], *, allow_same_family_cli: bool = False,
) -> tuple[list[tuple[str, bool]], dict[str, Any]]:
    """Static task-boundary reviewer selection (round=0 only). Never runs mid-task."""
    default_fams = list(cfg["review_order_by_author_family"].get(imp_fam, []))
    primary = [(f, False) for f in default_fams]
    qpol = cfg.get("quota_policy") or {}
    rpol = cfg.get("review_policy") or {}
    allow_sf_fb = bool(rpol.get("allow_same_family_distinct_model_fallback", False) or allow_same_family_cli)
    allow_single_fb = bool(rpol.get("allow_normal_single_reviewer_fallback", False))
    if not (allow_sf_fb or allow_single_fb) or len(default_fams) < 2:
        return primary, {"mode": "primary", "reason": "fallback_disabled"}
    probe_fams = list(dict.fromkeys([*default_fams, *([imp_fam] if imp_fam in cfg.get("families", {}) else [])]))
    probe_slots = [make_slot(f, cfg, "reviewer_probe", use_high=(risk == "high")) for f in probe_fams]
    entries, err = fetch_quota(collect_slot_sources(probe_slots, qpol), qpol)
    if err or entries is None:
        return primary, {"mode": "primary", "reason": "quota_fetch_error_deferred"}
    now = now_utc()
    threshold_s = int(qpol.get("fallback_wait_threshold_seconds", 7200))

    def probe_usable(fam: str) -> tuple[bool, str]:
        probe = make_slot(fam, cfg, "reviewer_probe", use_high=(risk == "high"))
        sq = eval_slot_quota(probe, entries, qpol, now, mutate_instance=False)
        if sq["state"] == "OK":
            return True, "ok"
        if sq["state"] == "WAIT":
            wait_s = max(0, int((sq["unlock_at"] - now).total_seconds()))
            return wait_s <= threshold_s, f"wait:{wait_s}s"
        return False, f"halt:{sq.get('reason') or 'quota_exhausted'}"

    cross_eval = {f: probe_usable(f) for f in default_fams}
    if all(ok for ok, _ in cross_eval.values()):
        short_waits = {f: why for f, (ok, why) in cross_eval.items() if ok and why != "ok"}
        return primary, {"mode": "primary", "reason": "primary_short_wait_sleep" if short_waits else "all_primary_ok",
                         **({"short_waits": short_waits} if short_waits else {})}

    usable_cross = [f for f in default_fams if cross_eval[f][0]]
    blocked_cross = {f: cross_eval[f][1] for f in default_fams if not cross_eval[f][0]}
    code_amods = build_code_author_models(base_roles, imp_mode, [imp_fam])
    plan_amods = build_plan_author_models(base_roles, imp_mode, plan_authors)
    same_probe = make_slot(imp_fam, cfg, "reviewer_probe", use_high=(risk == "high")) if imp_fam in cfg.get("families", {}) else None
    same_mods = role_models(same_probe) if same_probe else set()
    author_union = (code_amods.get(imp_fam) or set()) | ((plan_amods.get(imp_fam) or set()) if imp_fam in plan_authors else set())
    same_distinct_ok = bool(
        same_probe and same_mods and bool(code_amods.get(imp_fam))
        and (imp_fam not in plan_authors or bool(plan_amods.get(imp_fam)))
        and not (same_mods & author_union)
    )
    same_usable, same_why = probe_usable(imp_fam) if same_distinct_ok else (False, "same_model_or_unavailable")

    if len(usable_cross) >= 1 and allow_sf_fb and same_usable and same_probe is not None:
        return [(usable_cross[0], False), (imp_fam, True)], {
            "mode": "degraded", "tier": "cross_plus_same_family_distinct_model",
            "blocked": blocked_cross, "threshold_seconds": threshold_s,
            "selected": [usable_cross[0], f"{imp_fam}:{same_probe['target']['model']}"],
        }
    if risk != "high" and allow_single_fb and len(usable_cross) >= 1:
        return [(usable_cross[0], False)], {
            "mode": "degraded", "tier": "normal_single_cross_family",
            "blocked": blocked_cross, "threshold_seconds": threshold_s,
            "selected": [usable_cross[0]],
        }
    if risk != "high" and allow_same_family_cli and same_usable and same_probe is not None:
        return [(imp_fam, True)], {
            "mode": "degraded", "tier": "normal_single_same_family_distinct_model",
            "blocked": blocked_cross, "threshold_seconds": threshold_s,
            "selected": [f"{imp_fam}:{same_probe['target']['model']}"],
        }
    return primary, {"mode": "primary_unmet", "blocked": blocked_cross, "same_family_probe": same_why, "threshold_seconds": threshold_s}

def eval_quota_gate(state: dict[str, Any], needed_slots: list[str]) -> dict[str, Any]:
    slot_objs = [state["roles"].get(sname) for sname in dict.fromkeys(needed_slots)]
    entries, err = fetch_quota(collect_slot_sources(slot_objs, state["quota_policy"]), state["quota_policy"])
    if err or entries is None:
        return {"decision": "HALT", "reason": "QUOTA_FETCH_FAILED", "detail": err}
    now, policy, roles = now_utc(), state["quota_policy"], state["roles"]
    halts, waits = [], {}
    warnings = ["Ignored non-object entry in magpie quota output"] if any(not isinstance(e, dict) for e in entries) else []
    for sname in dict.fromkeys(needed_slots):
        slot = roles.get(sname)
        sq = eval_slot_quota(slot, entries, policy, now, mutate_instance=True)
        warnings.extend(sq.get("warnings") or [])
        if sq["state"] == "OK":
            continue
        if sq["state"] == "WAIT":
            waits[sname] = sq["unlock_at"]
        elif "sources" in sq:
            halts.append({"slot": sname, "sources": sq["sources"]})
        else:
            halts.append({"slot": sname, "reason": sq.get("reason", "UNKNOWN_OR_UNCONFIGURED_SLOT"),
                          **({"instances": sq["instances"]} if "instances" in sq else {})})
    if halts:
        return {"decision": "HALT", "reason": "QUOTA_SLOT_HALT", "halts": halts, "warnings": warnings}
    if not waits:
        return {"decision": "PASS", "warnings": warnings}

    raw_reset = max(waits.values())
    slot_resets = {k: v.astimezone().isoformat(timespec="seconds") for k, v in waits.items()}
    last = state.get("pause", {}).get("last_slot_resets") or {}
    if any(last.get(k) == v for k, v in slot_resets.items()):
        return {"decision": "HALT", "reason": "REPEATED_RESET_AT_SPIN_GUARD", "slot_resets": slot_resets}
    if raw_reset <= now:
        return {"decision": "HALT", "reason": "STALE_RESET_AT", "slot_resets": slot_resets}
    wake_at = raw_reset + dt.timedelta(seconds=int(policy.get("wakeup_buffer_seconds", 120)))
    max_wait = int(policy.get("max_single_wait_seconds", 21600))
    if (wake_at - now).total_seconds() > max_wait:
        return {"decision": "HALT", "reason": "WAIT_EXCEEDS_MAX_SINGLE_WAIT", "wait_seconds": int((wake_at - now).total_seconds()), "slot_resets": slot_resets}
    fb = int(policy.get("fallback_wakeup_offset_seconds", 3600))
    return {
        "decision": "SLEEP", "wake_at": wake_at.astimezone().isoformat(timespec="seconds"),
        "fallback_wake_at": (wake_at + dt.timedelta(seconds=fb)).astimezone().isoformat(timespec="seconds"),
        "slot_resets": slot_resets, "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# Prompt rendering & relaxed ingest
# ---------------------------------------------------------------------------

def plan_snapshot_dir(repo: Path, state: dict[str, Any], snap_id: str | int) -> Path:
    seg = f"plan-r{snap_id}" if isinstance(snap_id, int) else f"plan-{snap_id}"
    return rt_dir(repo) / state["run_id"] / state["task"]["task_uid"] / seg

def snapshot_plan(repo: Path, state: dict[str, Any], snap_id: str | int) -> None:
    task_dir = state["task"]["task_dir"]
    if errs := validate_contract_files(repo, task_dir, policy.P2_CONTRACT_DOCS):
        halt("INVALID_CONTRACT_FILE", task_dir=task_dir, errors=errs)
    dst = plan_snapshot_dir(repo, state, snap_id)
    for name in policy.P2_CONTRACT_DOCS:
        sp, _ = safe_task_file(repo, task_dir, name)
        if sp is not None:
            atomic_write_bytes(dst / name, sp.read_bytes())
        elif (dst / name).exists():
            (dst / name).unlink()

def plan_changes(repo: Path, state: dict[str, Any], job: dict[str, Any]) -> tuple[dict[str, set[int]], str]:
    """Contract docs changed since the job's bound baseline snapshot -> changed line numbers, plus a unified diff."""
    task = state["task"]
    snap_id: str | int | None = job.get("base_plan_snap")
    label_r = int(job.get("base_plan_round") or max(1, int(job.get("round") or 2) - 1))
    if snap_id is not None:
        snap = plan_snapshot_dir(repo, state, snap_id)
        if not snap.is_dir():
            halt("PLAN_SNAPSHOT_MISSING", job_id=job.get("job_id"), base_plan_snap=snap_id,
                 recovery="Required baseline plan snapshot is missing; abort and restart the run.")
        if rev2(state):
            exp_fp = job.get("base_plan_fp")
            if not exp_fp:
                slot = job.get("slot")
                base_fps = {
                    j["fingerprint"]
                    for j in (task.get("jobs") or {}).values()
                    if j.get("mode") == "plan" and j.get("status") == "ingested"
                    and j.get("plan_snap") == snap_id and j.get("fingerprint")
                    and (not slot or j.get("slot") == slot)
                }
                if len(base_fps) == 1:
                    exp_fp = next(iter(base_fps))
            if not exp_fp:
                halt("PLAN_SNAPSHOT_MISSING", job_id=job.get("job_id"), base_plan_snap=snap_id,
                     recovery="Delta plan job has no verifiable baseline fingerprint; abort and restart the run.")
            try:
                actual_fp = "plan4-" + plan_hasher(snap, policy.P2_CONTRACT_DOCS).hexdigest()[:32]
            except OSError as e:
                halt("PLAN_SNAPSHOT_MISSING", job_id=job.get("job_id"), base_plan_snap=snap_id,
                     detail=str(e),
                     recovery="Baseline plan snapshot is incomplete or corrupted; abort and restart the run.")
            if actual_fp != exp_fp:
                halt("PLAN_SNAPSHOT_MISSING", job_id=job.get("job_id"), base_plan_snap=snap_id,
                     expected_fp=exp_fp, actual_fp=actual_fp,
                     recovery="Baseline plan snapshot is incomplete or corrupted; abort and restart the run.")
    elif rev2(state):
        halt("PLAN_SNAPSHOT_MISSING", job_id=job.get("job_id"), base_plan_snap=None,
             recovery="Delta plan job has no bound baseline snapshot; abort and restart the run.")
    else:
        snap = plan_snapshot_dir(repo, state, 1)
    changed: dict[str, set[int]] = {}
    chunks: list[str] = []
    if cerrs := validate_contract_files(repo, task["task_dir"], policy.P2_CONTRACT_DOCS):
        halt("INVALID_CONTRACT_FILE", task_dir=task["task_dir"], errors=cerrs)
    for name in policy.P2_CONTRACT_DOCS:
        old_p = snap / name
        new_p, _ = safe_task_file(repo, task["task_dir"], name)
        old = old_p.read_text(encoding="utf-8", errors="replace") if old_p.is_file() else ""
        new = new_p.read_text(encoding="utf-8", errors="replace") if new_p is not None else ""
        if old != new:
            rel = f"{task['task_dir']}/{name}"
            changed[rel] = policy.changed_lines(old, new)
            chunks.extend(difflib.unified_diff(old.splitlines(True), new.splitlines(True), f"a/{rel} (R{label_r})", f"b/{rel}"))
    return changed, "".join(chunks)

def job_target(state: dict[str, Any], slot: str, mode: str, rnd: int, scope: str) -> dict[str, Any]:
    role = state["roles"][slot]
    if not is_v4(state) or not role.get("targets"):
        return role["target"]
    high = mode == "council" or (state["task"]["risk"] == "high" and rnd <= 1 and scope in ("plan", "full"))
    return role["targets"]["high" if high else "medium"]

def task_check_scripts(state: dict[str, Any]) -> list[str]:
    """Registered check scripts living in task dirs: excluded from the product diff, but still reviewable."""
    auth = auth_dirs(state)
    return sorted(p for p in policy.registered_paths(state["task"].get("registered_checks") or []) if is_under_any(p, auth))

def json_skeleton(job: dict[str, Any]) -> str:
    if job["mode"] == "council":
        body: dict[str, Any] = {"votes": {fid: {"vote": "uphold|dismiss|defer", "rationale": ""} for fid in job["required_ids"]}}
    else:
        body = {"dispositions": {fid: {"status": "fixed|still_open|withdrawn", "evidence": ""} for fid in job["required_ids"]}, "new": []}
    return "```json\n" + json.dumps(body, ensure_ascii=False, indent=2) + "\n```"

def _single_line(raw: Any) -> str:
    return " ".join(str(raw if raw is not None else "").replace("\r\n", "\n").replace("\r", "\n").splitlines()).strip()

def _indent_lines(raw: Any, pad: str = "    ") -> str:
    lines = str(raw if raw is not None else "").replace("\r\n", "\n").replace("\r", "\n").splitlines()
    return ("\n" + pad).join(lines).strip() if lines else ""

_REPLAY_REQ_HEADER_RX = re.compile(r"^- \*\*[PF]\d+-\d+\*\*")

def _guard_non_required_block(text: str, *, allow_first_line: bool = False) -> str:
    if not text:
        return ""
    out: list[str] = []
    for idx, ln in enumerate(text.replace("\r\n", "\n").replace("\r", "\n").split("\n")):
        if not (allow_first_line and idx == 0) and _REPLAY_REQ_HEADER_RX.match(ln):
            out.append("    " + ln)
        else:
            out.append(ln)
    return "\n".join(out)

def council_anchor_excerpts(
    repo: Path, state: dict[str, Any], job: dict[str, Any], f: dict[str, Any],
    seen_lines: dict[tuple[str, str], set[int]],
) -> str:
    task = state["task"]
    fp = str(job.get("fingerprint") or "")
    is_plan_council = fp.startswith("plan")
    raw_anchors: list[tuple[str, int | None]] = []
    if f.get("file"):
        f_resolved = policy.resolve_plan_path(f["file"], task["task_dir"])
        fln = policy.ref_line(f["file"]) if f_resolved == "user_request" else (policy.line_of(f.get("line")) or policy.ref_line(f["file"]))
        raw_anchors.append((str(f["file"]), fln))
    if f.get("evidence_ref"):
        raw_anchors.append((str(f["evidence_ref"]), policy.ref_line(f["evidence_ref"])))
    if not is_plan_council and f.get("caller_of"):
        raw_anchors.append((str(f["caller_of"]), None))

    reg_paths = policy.registered_paths(check_cmds(task)) if not is_plan_council else set()
    p4_dirs = p4_task_dirs(state) if not is_plan_council else []
    visited: set[tuple[str, str, int | None]] = set()
    parts: list[str] = []
    for raw_p, ln in raw_anchors:
        text: str | None = None
        rev_key = ""
        p = ""
        label = ""
        if is_plan_council:
            rp = policy.resolve_plan_path(raw_p, task["task_dir"])
            kind = policy.classify_plan_artifact(rp, task["task_dir"])
            if kind == "contract":
                rel = rp[len(task["task_dir"].rstrip("/")) + 1:]
                sp, serr = safe_task_file(repo, task["task_dir"], rel)
                if not serr and sp is not None:
                    p, text = rp, sp.read_text(encoding="utf-8", errors="replace")
                    rev_key, label = f"contract:{task['task_dir']}", f"`{_single_line(rp)}` (task contract)"
            elif kind == "repo" and git_has(repo, task["base_sha"], rp):
                p, text = rp, git_text(repo, task["base_sha"], rp)
                rev_key, label = f"base:{task['base_sha']}", f"`{_single_line(rp)}` @ base `{task['base_sha'][:12]}`"
        else:
            # P4 code council: findings authored in P2 (`mode == "plan"`) classify via P2 rules first so contract/non-repo
            # references never fall through to same-named product files in candidate_tree; only `repo` anchors query candidate_tree.
            if f.get("mode") == "plan":
                rp = policy.resolve_plan_path(raw_p, task["task_dir"])
                p_kind = policy.classify_plan_artifact(rp, task["task_dir"])
                if p_kind == "contract":
                    rel = rp[len(task["task_dir"].rstrip("/")) + 1:]
                    sp, serr = safe_task_file(repo, task["task_dir"], rel)
                    if not serr and sp is not None:
                        p, text = rp, sp.read_text(encoding="utf-8", errors="replace")
                        rev_key, label = f"contract:{task['task_dir']}", f"`{_single_line(rp)}` (frozen contract)"
                    elif (f"contract:{task['task_dir']}", rp, ln) not in visited:
                        visited.add((f"contract:{task['task_dir']}", rp, ln))
                        parts.append(
                            f"\n  - Anchor target: `{_single_line(rp)}` "
                            f"(line {ln or 1}, task contract file absent — inspect `{_single_line(task['task_dir'])}/`)"
                        )
                        continue
                elif p_kind == "repo":
                    np = policy.norm_path(raw_p)
                    if np and (not is_under_any(np, p4_dirs) or np in reg_paths) and git_has(repo, fp, np):
                        p, text = np, git_text(repo, fp, np)
                        rev_key, label = f"cand:{fp}", f"`{_single_line(np)}` @ candidate `{fp[:12]}`"
            else:
                np = policy.norm_path(raw_p)
                if np and (not is_under_any(np, p4_dirs) or np in reg_paths) and git_has(repo, fp, np):
                    p, text = np, git_text(repo, fp, np)
                    rev_key, label = f"cand:{fp}", f"`{_single_line(np)}` @ candidate `{fp[:12]}`"
        if text is None or not p or (rev_key, p, ln) in visited:
            continue
        visited.add((rev_key, p, ln))
        lines = text.splitlines()
        total = len(lines)
        if total <= 1 or ln is None or ln < 1 or ln > total:
            parts.append(f"\n  - Anchor target: {label} (line {ln or 1}, {total} line(s) total — read via inspect command above)")
            continue
        start, end = max(1, ln - 3), min(total, ln + 3)
        prior = seen_lines.setdefault((rev_key, p), set())
        cand_set = set(range(start, end + 1))
        if len(prior | cand_set) >= total:
            start = end = ln
            cand_set = {ln}
        if len(prior | cand_set) >= total:
            parts.append(f"\n  - Anchor target: {label} (line {ln}, {total} line(s) total — read via inspect command above)")
            continue
        prior.update(cand_set)
        snippet = "\n".join(f"    > {i}| {lines[i - 1][:200]}" for i in range(start, end + 1))
        parts.append(f"\n  - Anchor excerpt ({label}, lines {start}-{end} of {total}):\n{snippet}")
    return "".join(parts)

def finding_line(
    f: dict[str, Any], *, repo: Path | None = None, state: dict[str, Any] | None = None,
    job: dict[str, Any] | None = None, seen_lines: dict[tuple[str, str], set[int]] | None = None,
    is_required: bool = True,
) -> str:
    f_file, f_line = _single_line(f.get("file", "")), _single_line(f.get("line", ""))
    loc = f"{f_file}:{f_line}" if f_line else f_file
    cls_tok = _single_line(f.get("class", ""))
    cls = f" `{cls_tok}`" if cls_tok else ""
    fid, fmode, fsev = _single_line(f.get("id", "")), _single_line(f.get("mode", "")), _single_line(f.get("severity", ""))
    head_prefix = f"- **{fid}**" if is_required else f"- Finding `{fid}`"
    line = (f"{head_prefix} (`{fmode}`, `{fsev}`{cls}, `{loc}`): {_indent_lines(f.get('summary', ''))}\n"
            f"  - Scenario: {_indent_lines(f.get('failure_scenario', ''))}")
    if f.get("caller_of"):
        line += f"\n  - Caller broken by changed file: `{_indent_lines(f['caller_of'])}`"
    if f.get("evidence_ref"):
        line += f"\n  - Evidence ref: `{_indent_lines(f['evidence_ref'])}`"
    if f.get("fix"):
        line += f"\n  - Preferred fix: {_indent_lines(f['fix'])}"
    if f.get("verify_by"):
        line += f"\n  - **Verify by**: {_indent_lines(f['verify_by'])}"
    if f.get("carry_to_p4") and (job is None or job.get("mode") != "plan"):
        carry_kind = "split technical plan risk (1v1 council split)" if f.get("council_split") else "consensus technical plan risk"
        line += (
            f"\n  - **Carried P2 Obligation**: {carry_kind} carried from P2; "
            "verify against the candidate code and dispose (`fixed` / `still_open` / `withdrawn`)."
        )
    if f.get("close_evidence"):
        line += f"\n  - Last still_open note: {_indent_lines(f['close_evidence'])}"
    if proof := f.get("dispute_proof"):
        parts = [f"`{_single_line(c['path'])}:{_single_line(c['lines'])}` (sha256 {c['sha256'][:12]}, from {_single_line(c.get('source') or proof['source']['kind'])} {str(c.get('rev') or proof['source']['rev'])[:12]}):\n"
                 + "\n".join(f"    > {x}" for x in c["excerpt"].splitlines()) for c in proof.get("cites") or []]
        parts += [f"`{_single_line(c['cmd'])}` exited {c['rc']} on tree {c['tree_before'][:12]} (log `{_single_line(c['log'])}`)" for c in proof.get("checks") or []]
        line += "\n  - **Engine-verified dispute evidence**:\n" + "\n".join(f"    - {p}" for p in parts)
        line += f"\n  - Implementer prose (unverified): {_indent_lines(f.get('dispute_evidence') or proof.get('claim'))}"
    elif f.get("dispute_evidence"):
        line += f"\n  - **Implementer Dispute Evidence**: {_indent_lines(f['dispute_evidence'])}"
    elif repo is not None and state is not None and job is not None and job.get("mode") == "council":
        line += council_anchor_excerpts(repo, state, job, f, seen_lines if seen_lines is not None else {})
    if f.get("repro"):
        line += f"\n  - Reviewer repro (rendered only, never executed): {_indent_lines(f['repro'])}"
    return _guard_non_required_block(line, allow_first_line=is_required)

def user_request_block(state: dict[str, Any]) -> str:
    ur = state.get("user_request") or {}
    if ur.get("status") != "given":
        return "\n## Clarified Goal\nUser request: NOT PROVIDED.\n"
    numbered = "\n".join(f"{i}| {ln}" for i, ln in enumerate(ur["text"].splitlines(), 1))
    return (f"\n## Clarified Goal (normalized from user intent, frozen at kickoff; sha256 {ur['sha256'][:12]}; cite as `user_request:<line>`)\n"
            f"```text\n{numbered}\n```\n")

def verification_summary(task: dict[str, Any], rev: bool) -> str:
    v = task.get("verification") or {}
    checks = [c for c in v.get("checks") or [] if check_passed(c)] if rev else v.get("checks") or []
    head = (f"{len(checks)}/{len(checks)} checks passed (" + ", ".join(f"`{c['cmd']}`" for c in checks) + ")"
            if checks else (f"none ({v['no_checks_reason']})" if v.get("no_checks_reason") else ""))
    parts = [head]
    if v.get("attestations"):
        parts.append("implementer claims (unverified): " + "; ".join(v["attestations"]))
    out = " | ".join(p for p in parts if p) or "none"
    if rev:
        acc = task.get("acceptance") or {}
        red = {red_cmd(it) for it in acc.get("items") or [] if it["kind"] == "red"}
        lines: list[str] = []
        for c in checks:
            lbl = (
                "red(assert) at base -> green on this candidate"
                if c.get("kind") == "pytest" and c["cmd"] in red and c.get("outcome") == "green"
                else f"exit 0 on this candidate ({c['kind']}; no red->green claim)"
            )
            log_ref = c.get("view_log") or c.get("log")
            arts = [
                f"`{a.get('view_rel') or a.get('rel') or a['path']}` sha256 {a['sha256'][:12]}"
                for a in (c.get("artifacts") or [])
            ]
            meta_parts = ([f"log `{log_ref}`"] if log_ref else []) + (["artifacts: " + ", ".join(arts)] if arts else [])
            tail = f" ({'; '.join(meta_parts)})" if meta_parts else ""
            lines.append(f"  - [{', '.join(c.get('sources') or [])}] `{c['cmd']}`: {lbl}{tail}")
        if acc.get("status") != "frozen":
            lines.append("  - PRD acceptance is NOT engine-verified (acceptance=none).")
        if not ((task.get("manifest") or {}).get("gate")):
            lines.append("  - Repo gates: none configured at base_sha (gate=0/0).")
        out += ("\n" + "\n".join(lines)) if lines else ""
    return out

def suppression_block(task: dict[str, Any]) -> str:
    sup = task.get("suppression") or {}
    rows = [f"- `{h['file']}` +{h['net']} `{h['token']}` (lines {h['lines']}){' — allow-listed by base manifest' if ok else ''}"
            for ok, key in ((False, "hits"), (True, "allowed")) for h in sup.get(key) or []]
    rows += [f"- audit only: `{a['file']}:{a['line']}` {a['text']}" for a in sup.get("audit") or []]
    return ("\n## Suppressions Added By This Candidate (engine-scanned)\n" + "\n".join(rows) + "\n") if rows else ""

def shortcut_block(task: dict[str, Any]) -> str:
    rows = [f"- `{s['file']}:{s['line']}` {s['text']}" + ("" if s["has_trigger"] else " (no upgrade trigger given)") for s in task.get("shortcuts") or []]
    return ("\n## Declared Shortcuts (technical debt the implementer flagged; judge whether each limit is acceptable)\n" + "\n".join(rows) + "\n") if rows else ""

def acceptance_tests_block(repo: Path, state: dict[str, Any], job: dict[str, Any], diff_inlined: bool) -> str:
    if not rev2(state):
        return ""
    task = state["task"]
    if job["mode"] == "plan" and job["scope"] in ("plan", "delta"):
        acc = task.get("acceptance_pre") or acceptance_spec(repo, task)[0]
        files = sorted((acc.get("files") or {}).keys())
        heading = "Frozen Red Acceptance Tests (engine-verified red at base; audit assertion strength)"
    elif job["mode"] == "code" and job["scope"] == "full":
        acc = task.get("acceptance") or {}
        all_red = sorted((acc.get("files") or {}).keys())
        inlined_prod = (
            (set(task.get("product_diff") or []) - set(auth_dirs(state))) | set(task_check_scripts(state))
            if diff_inlined else set()
        )
        files = [f for f in all_red if f not in inlined_prod]
        heading = "Frozen Red Acceptance Tests (unchanged since kickoff, red at base -> green on candidate; audit for vacuous/weak assertions)"
    else:
        return ""
    if not files:
        return ""
    chunks: list[str] = []
    used = 0
    for f in files:
        fp, ferr = safe_repo_file(repo, f)
        if ferr or fp is None:
            continue
        raw = fp.read_text(encoding="utf-8", errors="replace")
        sha12 = (file_sha(fp) or "")[:12]
        numbered = "\n".join(f"{i}| {ln}" for i, ln in enumerate(raw.splitlines(), 1))
        entry = f"### `{f}` (sha256 `{sha12}`)\n```text\n{numbered}\n```\n"
        eb = len(entry.encode("utf-8"))
        if used + eb <= ACCEPTANCE_INLINE_LIMIT:
            chunks.append(entry)
            used += eb
        else:
            chunks.append(f"- `{f}` (sha256 `{sha12}`): exceeds inline cap; read directly from `{f}`.\n")
    return f"\n## {heading}\n" + "".join(chunks) if chunks else ""

def rework_context_block(state: dict[str, Any], job: dict[str, Any]) -> str:
    if not is_v4(state) or job.get("mode") != "code" or job.get("scope") not in ("delta", "regression_only"):
        return ""
    task = state["task"]
    prod = [_single_line(p) for p in (task.get("product_diff") or [])]
    prod_str = ", ".join(f"`{p}`" for p in prod) if prod else "none"
    rows = [
        f"- Full task product diff (`base..candidate`, {len(prod)} file(s)): {prod_str} "
        f"(inspect full stat: `git diff --stat {task['base_sha']}^{{tree}} {job['fingerprint']}`)"
    ]
    if job.get("impact"):
        rows.append("- Regression-check triggers: " + "; ".join(_single_line(x) for x in job["impact"]))
    if rev2(state) and int(task.get("p4_progress_rev") or 0) >= 1:
        if hspots := policy.p4_hotspots(task["findings"], int(task.get("round") or 0)):
            hs_str = ", ".join(
                f"`{_single_line(h['file'])}` (`{_single_line(h.get('class') or 'any')}`, rounds {h['rounds']})"
                for h in hspots
            )
            rows.append(f"- Recurring churn hotspots (`Attack-the-Premise` flagged): {hs_str}")
    req_set = set(job.get("required_ids") or [])
    peers = [
        f for f in task["findings"]
        if f.get("status") in ("open", "disputed", "recheck_failed", "deferred_to_p4") and f.get("id") not in req_set
    ]
    if peers:
        rows.append("- Concurrent rework targets in other slots (context only — do NOT include in `dispositions`):")
        for pf in peers:
            pfile, pline = _single_line(pf.get("file", "")), _single_line(pf.get("line", ""))
            ploc = f"{pfile}:{pline}" if pline else pfile
            rows.append(
                f"  - Peer target `{_single_line(pf.get('id', ''))}` "
                f"(`{_single_line(pf.get('mode', 'code'))}`, `{_single_line(pf.get('severity', ''))}`, `{ploc}`): "
                f"{_indent_lines(pf.get('summary', ''))}"
            )
    return _guard_non_required_block("\n## Rework & Impact Context\n" + "\n".join(rows) + "\n", allow_first_line=False)

V4_BLOCK_PLACEHOLDERS = frozenset({
    "{{decisions_block}}", "{{checklist_block}}", "{{inline_diff_block}}",
    "{{acceptance_tests_block}}", "{{rework_context_block}}", "{{task_docs_note}}",
})
IMPLEMENTER_PLACEHOLDERS = frozenset({
    "{{implement_phase}}", "{{task_dir}}", "{{task_docs_note}}", "{{base_sha}}",
    "{{user_request_block}}", "{{base_review_md_block}}", "{{decisions_block}}",
    "{{gates_and_boundaries_block}}", "{{hotspot_block}}", "{{work_items_block}}",
})
JOB_PLACEHOLDERS = frozenset({
    "{{review_job_id}}", "{{slot}}", "{{round}}", "{{review_scope}}", "{{task_dir}}", "{{base_sha}}",
    "{{max_rounds}}", "{{candidate_tree}}", "{{diff_command}}", "{{verification_summary}}",
    "{{contract_drift_notice}}", "{{base_review_md_block}}", "{{required_findings_block}}", "{{taste_block}}",
    "{{json_skeleton}}", "{{user_request_block}}", "{{suppression_block}}", "{{shortcut_block}}",
}) | V4_BLOCK_PLACEHOLDERS


def render_v4_blocks(repo: Path, state: dict[str, Any], job: dict[str, Any]) -> dict[str, str]:
    task = state["task"]
    out = {
        "{{decisions_block}}": "", "{{checklist_block}}": "", "{{inline_diff_block}}": "",
        "{{acceptance_tests_block}}": "", "{{rework_context_block}}": "", "{{task_docs_note}}": "",
    }
    if not is_v4(state):
        return out
    if contract_mode(task) == "goal":
        out["{{task_docs_note}}"] = " (goal-only mode: Clarified Goal below is the binding contract; no separate design.md)"
    paths = list(task.get("product_diff") or []) + [f"{task['task_dir']}/{n}" for n in policy.P2_CONTRACT_DOCS]
    base = base_ledger(repo, task)
    fmt = lambda es: "\n".join(f"- **{_single_line(e['id'])}** `{_single_line(e['kind'])}` {json.dumps(e.get('match') or {}, ensure_ascii=False)}: {_indent_lines(e['text'])}" for e in es)  # noqa: E731
    if rev2(state):
        binding = [e for e in base if ledger.is_settling(e)]
        context = [e for e in base + ledger.read(repo) if e not in binding]
        blocks = []
        if entries := ledger.relevant(binding, paths)[-20:]:
            blocks.append(_guard_non_required_block(
                f"\n## Decision Ledger (binding at base `{task['base_sha'][:12]}`; do not re-raise settled items unless you set `\"reopens\": \"<DEC-id>\"` with new `evidence`)\n" + fmt(entries) + "\n"
            ))
        if entries := ledger.relevant(list({e["id"]: e for e in context}.values()), paths)[-20:]:
            blocks.append(_guard_non_required_block("\n## Ledger context (NOT binding; raise findings freely)\n" + fmt(entries) + "\n"))
        out["{{decisions_block}}"] = "".join(blocks)
    elif entries := ledger.relevant(base + [e for e in ledger.read(repo) if e["kind"] == "do" and e not in base], paths)[-20:]:
        out["{{decisions_block}}"] = _guard_non_required_block(
            "\n## Decision Ledger (binding; do not re-raise settled items unless you set `\"reopens\": \"<DEC-id>\"` with new `evidence`)\n" + fmt(entries) + "\n"
        )
    if job["mode"] == "code" and job["scope"] == "full":
        items = [f"  - Advice `{_single_line(a['id'])}` (`{_single_line(a.get('file', ''))}`): {_indent_lines(a.get('summary', ''))}" for a in task.get("plan_advice") or []]
        if items:
            out["{{checklist_block}}"] = _guard_non_required_block(
                "\n## P2 Plan Advice Checklist (non-blocking unless the code actually violates the plan contract)\n" + "\n".join(items) + "\n"
            )
    out["{{rework_context_block}}"] = rework_context_block(state, job)
    diff_inlined = False
    if job["mode"] == "code" and job["scope"] != "recheck":
        excl = [f":(exclude){d}" for d in auth_dirs(state)]
        base_args = ["git", "diff", "--no-renames", "--no-ext-diff", "--no-textconv", job["from_tree"] or f"{task['base_sha']}^{{tree}}", job["fingerprint"], "--"]
        r = run_cmd([*base_args, ".", *excl], cwd=repo)
        if r.returncode == 0 and (scripts := task_check_scripts(state)):
            r2 = run_cmd([*base_args, *(f":(literal){x}" for x in scripts)], cwd=repo)
            r = subprocess.CompletedProcess(r.args, r2.returncode, r.stdout + r2.stdout, r2.stderr)
        if r.returncode == 0 and len(r.stdout.encode()) <= INLINE_DIFF_LIMIT:
            out["{{inline_diff_block}}"] = f"\n## Inline Diff\n```diff\n{r.stdout}```\n"
            diff_inlined = True
        elif r.returncode == 0:
            spill = (safe_view_path(repo, state["run_id"], task["task_uid"], "jobs", f"{job['job_id']}.diff")
                     if is_native_layout(state) else Path(job["prompt_path"]).with_name(f"{job['job_id']}.diff"))
            atomic_write(spill, r.stdout)
            shared_spill = rt_dir(repo) / state["run_id"] / task["task_uid"] / "jobs" / f"{job['job_id']}.diff"
            if shared_spill.resolve() != spill.resolve():
                atomic_write(shared_spill, r.stdout)
            out["{{inline_diff_block}}"] = f"\n## Diff\nDiff exceeds 40KB; read it from `{spill}`.\n"
    elif job["mode"] == "plan" and job["scope"] == "delta":
        prev_r = int(job.get("base_plan_round") or max(1, int(job["round"]) - 1))
        _, udiff = plan_changes(repo, state, job)
        out["{{inline_diff_block}}"] = f"\n## Plan Changes Since R{prev_r} (`diff -u`)\n```diff\n{udiff or '(no contract-doc changes)'}\n```\n"
    out["{{acceptance_tests_block}}"] = acceptance_tests_block(repo, state, job, diff_inlined)
    return out

def render_implementer_prompt(
    repo: Path, state: dict[str, Any], action: str, *,
    plan_items: list[dict[str, Any]] | None = None,
    open_findings: list[dict[str, Any]] | None = None,
    reason: str | None = None,
) -> str:
    task = state["task"]
    tmpl = (PROMPTS_DIR / "implement.md").read_text(encoding="utf-8")
    rev_md = run_cmd(["git", "show", f"{task['base_sha']}:REVIEW.md"], cwd=repo)
    base_review = f"\n## Project REVIEW.md (frozen from base {task['base_sha'][:12]})\n{rev_md.stdout.strip()}\n" if rev_md.returncode == 0 and rev_md.stdout.strip() else ""
    v4_blocks = render_v4_blocks(repo, state, {"mode": "implement", "scope": "implement", "required_ids": []})
    acc = task.get("acceptance") or (task.get("acceptance_pre") or acceptance_spec(repo, task)[0])
    gates = (task.get("manifest") or {}).get("gate") or []
    gate_lines = [
        "- Manifest gates: " + (", ".join(f"`{_single_line(g['name'])}` (`{_single_line(g['cmd'])}`)" for g in gates) if gates else "none configured at base_sha (gate=0/0)")
    ]
    vrules = ((task.get("manifest") or {}).get("verify") or []) if int(task.get("verify_rev") or 0) >= 1 else []
    if vrules:
        v_strs = [
            f"`{_single_line(v['name'])}` (`{_single_line(v['cmd'])}`, covers={v.get('covers') or []}"
            + (f", artifacts={v['artifacts']}" if v.get("artifacts") else "") + ")"
            for v in vrules
        ]
        gate_lines.append("- Manifest runtime verify rules (write artifacts under `$DEVLOOP_ARTIFACT_DIR`): " + "; ".join(v_strs))
    acc_items = acc.get("items") or []
    if acc_items:
        acc_strs = [red_cmd(it) if it["kind"] == "red" else f"pass: {it['cmd']}" for it in acc_items]
        gate_lines.append("- Frozen acceptance checks: " + "; ".join(f"`{_single_line(x)}`" for x in acc_strs))
    red_files = sorted((acc.get("files") or {}).keys())
    if red_files:
        gate_lines.append("- Frozen `red:` test files (READ-ONLY — never edit): " + ", ".join(f"`{_single_line(p)}`" for p in red_files))
    reg_chks = task.get("registered_checks") or []
    if reg_chks:
        gate_lines.append("- Registered monotonic `--check` commands: " + "; ".join(f"`{_single_line(c)}`" for c in reg_chks))
    prot = protected_globs(task)
    gate_lines.append("- Protected globs (require explicit human approval if touched): " + ", ".join(f"`{_single_line(g)}`" for g in prot))
    preauth = preauth_globs(repo, state)
    if preauth:
        gate_lines.append("- Pre-authorized sensitive scope: " + ", ".join(f"`{_single_line(g)}`" for g in preauth))
    sens = list(state.get("sensitive_globs") or [])
    if sens:
        gate_lines.append("- Sensitive globs (avoid touching outside declared scope): " + ", ".join(f"`{_single_line(g)}`" for g in sens))

    work_rows: list[str] = []
    hotspot_rows: list[str] = []
    if action == "IMPLEMENT":
        phase_lbl = "IMPLEMENT (initial)"
        for it in plan_items or []:
            tag = (
                "CARRIED P2 OBLIGATION (P4 will verify)"
                if it.get("carried_from_p2")
                else ("OBLIGATION (P4 will verify)" if it.get("obligation") else "ADVICE")
            )
            vby = f" | Verify by: `{_indent_lines(it['verify_by'])}`" if it.get("verify_by") else ""
            fix_s = f" | Fix: {_indent_lines(it['fix'])}" if it.get("fix") else ""
            work_rows.append(f"  - [{tag}] `{_single_line(it.get('id', ''))}` (`{_single_line(it.get('file', ''))}`): {_indent_lines(it.get('summary', ''))}{fix_s}{vby}")
        if not work_rows:
            work_rows.append("- Implement all requirements in the Clarified Goal and Task docs above, and verify against required gates/acceptance.")
    else:
        phase_lbl = f"REWORK (round {task['round']}, reason={reason})" if reason else f"REWORK (round {task['round'] + 1})"
        if rev2(state) and int(task.get("p4_progress_rev") or 0) >= 1:
            for h in policy.p4_hotspots(task["findings"], int(task.get("round") or 0)):
                hotspot_rows.append(
                    f"- Hotspot `{_single_line(h['file'])}` (class `{_single_line(h.get('class') or 'any')}`, "
                    f"rounds {h['rounds']}, {h['total_findings']} findings): **Attack-the-Premise** — stop incremental "
                    "point-patching; inspect the full control/data-flow invariant and replace the brittle design at its root."
                )
        if reason == "GATE_REJECTED_REWORK":
            _, har, _, sup = unapproved_gate_items(task)
            if har:
                work_rows.append("- Unapproved harness drift to revert/clean on candidate `" + str(task.get("candidate_tree") or "")[:12] + "`: "
                                 + ", ".join(f"`{_single_line(d['path'])}`" for d in har))
            if sup:
                work_rows.append("- Unapproved suppression/slop hits to remove on candidate `" + str(task.get("candidate_tree") or "")[:12] + "`: "
                                 + ", ".join(f"`{_single_line(h['file'])}` (+{h['net']} `{_single_line(h['token'])}` lines {h['lines']})" for h in sup))
        for f in open_findings or []:
            work_rows.append(finding_line(f, is_required=False))
        if not work_rows:
            work_rows.append("- Resolve the rejected gate/check issues on the working tree and verify all required checks.")

    hotspot_block = (
        "\n### Hotspot Guidance (Attack-the-Premise)\n" + _guard_non_required_block("\n".join(hotspot_rows)) + "\n"
        if hotspot_rows else ""
    )
    for k, val in {
        "{{implement_phase}}": phase_lbl,
        "{{task_dir}}": task["task_dir"],
        "{{task_docs_note}}": v4_blocks["{{task_docs_note}}"],
        "{{base_sha}}": task["base_sha"],
        "{{user_request_block}}": user_request_block(state) if rev2(state) else "",
        "{{base_review_md_block}}": base_review,
        "{{decisions_block}}": v4_blocks["{{decisions_block}}"],
        "{{gates_and_boundaries_block}}": _guard_non_required_block("\n".join(gate_lines)),
        "{{hotspot_block}}": hotspot_block,
        "{{work_items_block}}": _guard_non_required_block("\n".join(work_rows)),
    }.items():
        tmpl = tmpl.replace(k, val)
    return tmpl

def mint_implementer_prompt(
    repo: Path, state: dict[str, Any], action: str, *,
    plan_items: list[dict[str, Any]] | None = None,
    open_findings: list[dict[str, Any]] | None = None,
    reason: str | None = None,
) -> dict[str, str]:
    task = state["task"]
    tuid = task["task_uid"]
    shared_jdir = rt_dir(repo) / state["run_id"] / tuid / "jobs"
    shared_jdir.mkdir(parents=True, exist_ok=True)
    if is_native_layout(state):
        assert_view_ready(repo)
        pub_jdir = safe_view_path(repo, state["run_id"], tuid, "jobs")
        pub_jdir.mkdir(parents=True, exist_ok=True)
    else:
        pub_jdir = shared_jdir
    if action == "IMPLEMENT":
        fp_raw = state_plan_fp(repo, state) if task.get("needs_p2") else task["base_sha"]
        fp12 = fp_raw.split("-", 1)[-1][:12]
        fname = f"{tuid}-implement.prompt.md"
        req_id = f"dev-loop:{state['run_id']}:{tuid}-implement-{fp12}"
    elif reason == "GATE_REJECTED_REWORK":
        cand12 = str(task.get("candidate_tree") or "none")[:12]
        stem = f"{tuid}-rework-r{task['round']}-gate-{cand12}"
        fname = f"{stem}.prompt.md"
        req_id = f"dev-loop:{state['run_id']}:{stem}"
    else:
        cand12 = str(task.get("candidate_tree") or "none")[:12]
        stem = f"{tuid}-rework-r{task['round'] + 1}-{cand12}"
        fname = f"{stem}.prompt.md"
        req_id = f"dev-loop:{state['run_id']}:{stem}"
    pp = safe_view_path(repo, state["run_id"], tuid, "jobs", fname) if is_native_layout(state) else (pub_jdir / fname)
    prompt_text = render_implementer_prompt(repo, state, action, plan_items=plan_items, open_findings=open_findings, reason=reason)
    atomic_write(pp, prompt_text)
    if pub_jdir != shared_jdir:
        atomic_write(shared_jdir / fname, prompt_text)
    return {"prompt_path": str(pp), "client_request_id": req_id}

def render_job_prompt(repo: Path, state: dict[str, Any], job: dict[str, Any]) -> str:
    task, fam = state["task"], state["roles"][job["slot"]]["family"]
    tmpl = (PROMPTS_DIR / {"plan": "plan-review.md", "council": "council.md"}.get(job["mode"], "review.md")).read_text(encoding="utf-8")
    taste = (PROMPTS_DIR / "taste.md").read_text(encoding="utf-8") if fam == "gpt" and (PROMPTS_DIR / "taste.md").exists() else ""
    rev_md = run_cmd(["git", "show", f"{task['base_sha']}:REVIEW.md"], cwd=repo)
    base_review = f"\n## Project REVIEW.md (frozen from base {task['base_sha'][:12]})\n{rev_md.stdout.strip()}\n" if rev_md.returncode == 0 and rev_md.stdout.strip() else ""

    by_id = {f["id"]: f for f in task["findings"]}
    seen_council_lines: dict[tuple[str, str], set[int]] = {}
    req_lines = [
        finding_line(by_id[fid], repo=repo, state=state, job=job, seen_lines=seen_council_lines, is_required=True)
        for fid in job["required_ids"] if fid in by_id
    ]

    rev = rev2(state)
    drift = (
        f"\n> **CONTRACT DRIFT AUDIT**: This diff modifies test/spec/rule files ({', '.join(task['rule_or_test_hits'][:10])}). "
        "Verify no assertion or rule was weakened to hide a defect.\n"
    ) if job["mode"] == "code" and task.get("rule_or_test_hits") else ""

    diff_cmd = ""
    if job["mode"] == "council":
        diff_cmd = (
            f"git show {job['fingerprint']}:<path>` | `git diff --no-renames --no-ext-diff --no-textconv {task['base_sha']}^{{tree}} {job['fingerprint']} -- <path>"
            if not job["fingerprint"].startswith("plan")
            else f"read `{task['task_dir']}/` contract docs and `git show {task['base_sha']}:<path>"
        )
    if job["mode"] == "code":
        excl = " ".join(shlex.quote(f":(exclude){d}") for d in auth_dirs(state))
        diff_cmd = (
            f"git show {job['fingerprint']}:<path> (recheck disputed IDs only)" if job["scope"] == "recheck"
            else f"git diff --no-renames --no-ext-diff --no-textconv {job['from_tree'] or task['base_sha'] + '^{tree}'} {job['fingerprint']} -- . {excl}"
        )
        if is_v4(state) and job["scope"] != "recheck" and (scripts := task_check_scripts(state)):
            diff_cmd += f"` and registered check scripts: `git diff --no-ext-diff {job['from_tree'] or task['base_sha'] + '^{tree}'} {job['fingerprint']} -- {' '.join(shlex.quote(f':(literal){x}') for x in scripts)}"

    for k, val in {
        "{{review_job_id}}": job["job_id"], "{{slot}}": job["slot"], "{{round}}": str(job["round"]),
        "{{review_scope}}": job["scope"], "{{task_dir}}": task["task_dir"], "{{base_sha}}": task["base_sha"],
        "{{max_rounds}}": str(max_rounds_for(state)),
        "{{candidate_tree}}": job["fingerprint"], "{{diff_command}}": diff_cmd,
        "{{verification_summary}}": verification_summary(task, rev),
        "{{contract_drift_notice}}": drift, "{{base_review_md_block}}": base_review,
        "{{required_findings_block}}": "\n".join(req_lines) or "None.", "{{taste_block}}": taste,
        "{{json_skeleton}}": json_skeleton(job), **render_v4_blocks(repo, state, job),
        "{{user_request_block}}": user_request_block(state) if rev else "",
        "{{suppression_block}}": suppression_block(task) if rev and job["mode"] != "plan" else "",
        "{{shortcut_block}}": shortcut_block(task) if rev and job["mode"] != "plan" else "",
    }.items():
        tmpl = tmpl.replace(k, val)
    return tmpl

def is_review_payload(obj: Any, mode: str = "code") -> bool:
    if not isinstance(obj, dict):
        return False
    if mode == "council":
        return isinstance(obj.get("votes"), dict)
    if "new" not in obj and "dispositions" not in obj:
        return False
    if "new" in obj and not isinstance(obj["new"], list):
        return False
    if "dispositions" in obj and not isinstance(obj["dispositions"], (dict, list)):
        return False
    return True

def extract_last_json(raw: str, mode: str = "code") -> tuple[dict[str, Any] | None, bool]:
    for m in reversed(list(re.finditer(r"```(?:jsonc?)?\s*\n(.*?)```", raw, re.I | re.S))):
        try:
            obj = json.loads(m.group(1).strip())
            if is_review_payload(obj, mode):
                return obj, bool(raw[m.end():].strip())
        except json.JSONDecodeError:
            continue
    # Bare JSON: only decode complete top-level values at container depth 0, skipping inline markdown code spans
    # and balanced arrays/objects, and never descending into unclosed/malformed JSON containers.
    dec, i, n, depth, in_str, esc, last = json.JSONDecoder(), 0, len(raw), 0, False, False, None
    while i < n:
        ch = raw[i]
        if depth > 0:
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            elif ch == '"':
                in_str = True
            elif ch in "{[":
                depth += 1
            elif ch in "}]":
                depth -= 1
            i += 1
            continue
        if ch == "`":
            bs = 0
            while i - 1 - bs >= 0 and raw[i - 1 - bs] == "\\":
                bs += 1
            if bs % 2 == 0:
                k = 1
                while i + k < n and raw[i + k] == "`":
                    k += 1
                nl = raw.find("\n", i + k)
                limit = n if nl == -1 else nl
                j = i + k
                while j < limit:
                    if raw[j] == "`":
                        m_end = j
                        while m_end < limit and raw[m_end] == "`":
                            m_end += 1
                        if m_end - j == k:
                            i = m_end
                            break
                        j = m_end
                    else:
                        j += 1
                else:
                    i += k
                continue
        if ch in "{[":
            try:
                obj, end = dec.raw_decode(raw, i)
            except json.JSONDecodeError:
                line_before = raw[raw.rfind("\n", 0, i) + 1:i].strip()
                line_after = raw[i + 1:].split("\n", 1)[0].lstrip(" \t")
                next_any = raw[i + 1:].lstrip()[:1]
                if (
                    ch == "["
                    or line_after[:1] in ('"', "}", "{", "[", ",", ":")
                    or ":" in line_after.split("}", 1)[0]
                    or (not line_before and next_any == '"')
                ):
                    depth = 1
                i += 1
                continue
            if isinstance(obj, dict) and is_review_payload(obj, mode):
                last = obj
            i = end
            continue
        i += 1
    return (last, True) if last is not None else (None, False)

def slot_stat(state: dict[str, Any], slot: str) -> dict[str, Any]:
    s = state["stats"].setdefault("slots", {})
    if slot not in s:
        role = state["roles"][slot]
        s[slot] = {
            "family": role["family"], "model": role["target"]["model"], "jobs": 0, "scopes": {},
            "raised_important": 0, "fixed_after_rework": 0, "withdrawn_after_dispute": 0,
            "human_waived": 0, "unverified_dropped": 0, "verdict_mismatch": 0,
            "ingest_repairs": 0, "hard_rejects": 0, "latency_sum_s": 0.0,
        }
    s[slot].setdefault("repair_cosmetic", 0)
    s[slot].setdefault("repair_semantic", 0)
    return s[slot]

def new_finding_record(job: dict[str, Any], fid: str, sev: str, fpath: str, summary: str, scenario: str, it: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": fid, "mode": job["mode"], "slot": job["slot"], "round": job["round"], "severity": sev,
        "file": fpath, "line": str(it.get("line") if it.get("line") is not None else "").strip(),
        "summary": summary, "failure_scenario": scenario,
        "fix": str(it.get("fix") or it.get("recommendation") or "").strip(),
        "reviewed_fp": job["fingerprint"],
        "status": "open", "dispute_evidence": None, "dispute_count": 0, "close_evidence": None,
        "created_at": iso_now(), "closed_at": None,
    }

def next_finding_num(task: dict[str, Any], prefix: str) -> int:
    pool = [f["id"] for f in task["findings"]] + [a["id"] for a in (task.get("plan_advice") or []) + (task.get("advice") or [])]
    used = [int(i[len(prefix):]) for i in pool if i.startswith(prefix) and i[len(prefix):].isdigit()]
    return (max(used) + 1) if used else 1

def apply_new_v3(state: dict[str, Any], job: dict[str, Any], raw_new: list[Any], rep: dict[str, int], unverified: list[dict[str, Any]]) -> list[str]:
    task, sstat = state["task"], slot_stat(state, job["slot"])
    added, prefix = [], f"{'P' if job['mode'] == 'plan' else 'F'}{job['round']}-"
    next_num = next_finding_num(task, prefix)
    for it in raw_new:
        if not isinstance(it, dict):
            rep["semantic"] += 1
            continue
        sev = SEV_MAP.get(str(it.get("severity") or "important").strip().lower())
        if sev is None:
            sev, rep["semantic"] = "important", rep["semantic"] + 1
        if sev not in BLOCKING_SEV:
            continue
        fpath = str(it.get("file") or "").strip()
        summary = str(it.get("summary") or it.get("title") or it.get("message") or "").strip()
        scenario = str(it.get("failure_scenario") or it.get("scenario") or it.get("impact") or "").strip()
        if not fpath:
            if job["mode"] == "plan" and summary:
                fpath, rep["semantic"] = task["task_dir"], rep["semantic"] + 1
            else:
                sstat["unverified_dropped"] += 1
                unverified.append({"severity": sev, "summary": summary or "(empty)"})
                continue
        if not scenario:
            scenario, rep["semantic"] = summary or f"Defect at {fpath}", rep["semantic"] + 1
        if not summary:
            summary, rep["semantic"] = scenario[:80], rep["semantic"] + 1
        fid = f"{prefix}{next_num}"
        next_num += 1
        task["findings"].append(new_finding_record(job, fid, sev, fpath, summary, scenario, it))
        added.append(fid)
        sstat["raised_important"] += 1
    return added

def p4_task_dirs(state: dict[str, Any]) -> list[str]:
    """Effective task_dirs passed to policy.p4_decide (includes off-tree task_dir for ephemeral/goal modes)."""
    task = state["task"]
    auth = auth_dirs(state)
    return auth if contract_mode(task) == "dir" else list(dict.fromkeys([*auth, task["task_dir"]]))

def apply_new_v4(repo: Path, state: dict[str, Any], job: dict[str, Any], raw_new: list[Any], rep: dict[str, int], unverified: list[dict[str, Any]]) -> list[str]:
    """v4: never promote, backfill or synthesize evidence; classify via policy; settle via the decision ledger."""
    task, sstat, plan = state["task"], slot_stat(state, job["slot"]), job["mode"] == "plan"
    added, prefix, aprefix = [], f"{'P' if plan else 'F'}{job['round']}-", f"{'PA' if plan else 'FA'}{job['round']}-"
    next_num, next_adv = next_finding_num(task, prefix), next_finding_num(task, aprefix)
    entries = base_ledger(repo, task)  # only rules committed at base_sha may settle findings (REVIEW.md trust boundary)
    base_has = lambda p: git_has(repo, task["base_sha"], p)  # noqa: E731
    changed = plan_changes(repo, state, job)[0] if plan and job["scope"] == "delta" else None
    rework: set[str] | None = None
    if not plan:  # None = fail closed (treated as rework-anchored)
        files, _err = diff_files(repo, job["from_tree"] or git_out(repo, "rev-parse", f"{task['base_sha']}^{{tree}}"), job["fingerprint"])
        rework = set(files) if files is not None else None

    def record_advice(rec: dict[str, Any], decision: str, reason: str) -> None:
        nonlocal next_adv
        (task["plan_advice"] if plan else task["advice"]).append({
            **rec, "id": f"{aprefix}{next_adv}", "decision": decision, "reason": reason, "job_id": job["job_id"], "status": decision})
        next_adv += 1

    for it in raw_new:
        if not isinstance(it, dict):
            rep["semantic"] += 1
            continue
        text = lambda *keys: next((it[k].strip() for k in keys if isinstance(it.get(k), str) and it[k].strip()), "")  # noqa: E731
        raw_sev = text("severity").lower()
        sev = SEV_MAP.get(raw_sev)
        fpath = text("file")
        fpath = policy.resolve_plan_path(fpath, task["task_dir"]) if plan else policy.norm_path(fpath)
        summary = text("summary", "title", "message")
        scenario = text("failure_scenario") if "failure_scenario" in it else text("scenario", "impact")  # canonical key masks aliases
        if sev in ("nit", "pre_existing"):
            continue
        # Non-string or blank evidence fields are missing evidence, never coerced.
        missing = "missing_severity" if not raw_sev else "unknown_severity" if sev is None else "missing_file" if not fpath else "missing_failure_scenario" if not scenario else None
        if missing:
            rep["semantic"] += 1
            sstat["unverified_dropped"] += 1
            unverified.append({"severity": sev or raw_sev or None, "summary": summary or "(empty)", "reason": missing})
            record_advice({"severity": sev or raw_sev, "file": fpath, "summary": summary, "failure_scenario": scenario, "slot": job["slot"], "round": job["round"]}, "unverified_dropped", missing)
            continue
        if not summary:
            summary, rep["cosmetic"] = scenario[:80], rep["cosmetic"] + 1
        rec = new_finding_record(job, "", str(sev), fpath, summary, scenario, it)
        rec.update({
            "class": policy.normalize_class(it.get("class")), "evidence_ref": text("evidence_ref") or None,  # keeps its `:line`
            "caller_of": policy.norm_path(text("caller_of")) or None, "verify_by": text("verify_by") or None,
        })
        if rev2(state) and text("repro"):
            rec["repro"] = text("repro")  # rendered for later reviewers, never executed in phase A
        if plan:
            ur = state.get("user_request") or {}
            decision, reason = policy.p2_decide(rec, task_dir=task["task_dir"], rnd=job["round"], base_has=base_has, changed=changed,
                                                request_lines=len(ur.get("text", "").splitlines()) if rev2(state) and ur.get("status") == "given" else 0)
        else:
            checks = check_cmds(task) if rev2(state) else task.get("registered_checks") or []
            decision, rec["severity"], reason = policy.p4_decide(
                rec, rnd=job["round"], scope=job["scope"], product_diff=set(task.get("product_diff") or []),
                rework_changed=rework, task_dirs=p4_task_dirs(state),
                registered_checks=checks, cand_has=lambda p: git_has(repo, job["fingerprint"], p))
            if reason == "round3_late_blocker":
                metric(task, "late_blockers")
                sstat["late_blockers"] = sstat.get("late_blockers", 0) + 1
        rec["policy"] = {"decision": decision, "reason": reason}
        if decision != "blocking":
            if decision == "out_of_scope":
                metric(task, "out_of_scope_demoted")
            del rec["id"]
            record_advice(rec, decision, reason)
            continue
        rec["id"] = fid = f"{prefix}{next_num}"
        next_num += 1
        # The ledger never silences a Blocker or an irreversible risk.
        decs = [] if rec["severity"] == "blocker" or rec["class"] == "irreversible" else ledger.settling_entries(entries, fpath, rec["class"])
        if decs:
            reopened = next((d for d in decs if d["id"] == text("reopens")), None) if text("evidence") else None
            if reopened and rev2(state):
                dec_id = reopened["id"]
                rec["status"] = "ledger_settled"
                rec["ledger_id"] = dec_id
                rec["close_source"] = f"ledger:{dec_id}"
                rec["close_evidence"] = "Kept committed Decision Ledger entry (prose cannot overturn user waiver)"
                rec["reopen_evidence"] = text("evidence")
                log_event(repo, state, "ledger_reopen_rejected_prose", id=fid, ledger_id=dec_id)
            else:
                rec["status"] = "ledger_reopened" if reopened else "ledger_settled"
                rec["ledger_id"] = (reopened or decs[0])["id"]
                if not reopened and rev2(state):
                    rec["close_source"] = f"ledger:{rec['ledger_id']}@{task['base_sha'][:12]}"
                if reopened:
                    rec["reopen_evidence"] = text("evidence")
        task["findings"].append(rec)
        log_event(repo, state, "finding", id=fid, status=rec["status"], policy=rec["policy"], ledger_id=rec.get("ledger_id"))
        if rec["status"] != "ledger_settled":
            added.append(fid)
            sstat["raised_important"] += 1
    return added

def council_vote(v: Any) -> str | None:
    return policy.normalize_vote(v.get("vote") if isinstance(v, dict) else v)

def apply_council_votes(repo: Path, state: dict[str, Any], job: dict[str, Any], obj: dict[str, Any], rep: dict[str, int], warnings: list[str]) -> list[str]:
    task, fam = state["task"], state["roles"][job["slot"]]["family"]
    by_id, upheld, resolved = {f["id"]: f for f in task["findings"]}, [], []
    for fid in job["required_ids"]:
        f = by_id.get(fid)
        if not f or f["status"] != "council_pending":
            continue
        v = obj["votes"][fid]
        vote = council_vote(v)
        f.setdefault("council_votes", {})[job["slot"]] = {"vote": vote, "family": fam, "rationale": str((v or {}).get("rationale") or "") if isinstance(v, dict) else ""}
        cs = state["stats"].setdefault("council", {}).setdefault(fam, {"votes": 0, "dismiss": 0})
        cs["votes"] += 1
        cs["dismiss"] += int(vote == "dismiss")
        if vote == "uphold":
            upheld.append(fid)
        if set(f["council_slots"]) <= set(f["council_votes"]):
            resolved.append(f)
    if resolved:
        resolve_councils(repo, state, resolved)
    return upheld

def vote_pattern(f: dict[str, Any]) -> str:
    votes = sorted(v["vote"] for v in f["council_votes"].values())
    return "+".join(f"{v}×{votes.count(v)}" if votes.count(v) > 1 else v for v in dict.fromkeys(votes))

def _has_uphold_vote(f: dict[str, Any]) -> bool:
    return any((v or {}).get("vote") == "uphold" for v in (f.get("council_votes") or {}).values())

def _can_p2_defer(f: dict[str, Any]) -> bool:
    return policy.is_deferrable(f) and bool(str(f.get("verify_by") or "").strip())

def resolve_councils(repo: Path, state: dict[str, Any], fs: list[dict[str, Any]]) -> None:
    """Settle every finding whose votes completed in this batch. The single council_rework round of a max_rounds
    council is granted per batch from all outcomes at once, so settlement order can never starve a sibling."""
    task, rpol = state["task"], state["review_policy"]
    c_rev = rev2(state) and int(task.get("council_rev") or 0) >= 1
    outcomes = {}
    for f in fs:
        f_slot = f.get("slot")
        f_vote = (f.get("council_votes") or {}).get(f_slot) if f_slot else None
        filer_retracted = bool(
            c_rev
            and f_slot
            and isinstance(f_vote, dict)
            and policy.normalize_vote(f_vote.get("vote")) == "dismiss"
        )
        outcomes[f["id"]] = policy.council_decide(
            f["severity"], f.get("class"), [v["vote"] for v in f["council_votes"].values()],
            "plan" if f.get("council_phase") == "plan" else "code",
            carried=bool(f.get("carry_to_p4")),
            filer_retracted=filer_retracted,
        )
        f["council_ran"] = True
        log_event(repo, state, "council_decision", id=f["id"], votes=f["council_votes"], outcome=outcomes[f["id"]], filer_retracted=filer_retracted)
    grants = task.setdefault("batch_rework_granted", {})
    rework_outcomes = ("upheld", "blocking") if rev2(state) else ("upheld", "split", "blocking")
    for f in fs:
        if f.get("council_phase") != "plan" and f.get("council_trigger") == "max_rounds" and outcomes[f["id"]] in rework_outcomes:
            b = str(f.get("council_batch"))
            if b not in grants:
                if task["round"] < max_rounds_for(state):
                    grants[b] = True
                elif kernel.budget_left(task, "council_rework", rpol.get("council_rework_budget")) > 0:
                    kstep(repo, state, {"type": "consume", "budget": "council_rework", "limit": rpol.get("council_rework_budget")})
                    grants[b] = True
                else:
                    grants[b] = False
    plan_res_fs = [f for f in fs if f.get("council_phase") == "plan" and f.get("council_trigger") == "p2_residual"]
    if plan_res_fs:
        other_stuck = any(
            x["mode"] == "plan" and x["status"] != "council_pending"
            and (x["status"] == "ledger_reopened" or (x["status"] == "open" and x.get("needs_decision")))
            for x in task["findings"]
        )
        by_batch: dict[str, list[dict[str, Any]]] = {}
        for f in plan_res_fs:
            by_batch.setdefault(f"plan:{f.get('council_batch')}", []).append(f)
        for bkey, bfs in by_batch.items():
            if bkey in grants:
                continue
            has_aff_uphold = any(
                not _can_p2_defer(x) and outcomes[x["id"]] in ("upheld", "blocking") and _has_uphold_vote(x)
                for x in bfs
            )
            has_unreworkable = other_stuck or any(
                outcomes[x["id"]] == "split"
                or (outcomes[x["id"]] == "deferred" and not _can_p2_defer(x))
                or (outcomes[x["id"]] == "blocking" and not _has_uphold_vote(x))
                for x in bfs
            )
            if has_aff_uphold and not has_unreworkable and int(task.get("p2_split_rework_used") or 0) < 1:
                task["p2_split_rework_used"] = int(task.get("p2_split_rework_used") or 0) + 1
                grants[bkey] = True
            else:
                grants[bkey] = False
    for f in fs:
        o, src = outcomes[f["id"]], f"council:{vote_pattern(f)}"
        granted = grants.get(str(f.get("council_batch")), True)
        uphold = {"type": "council_uphold", "id": f["id"], "council_outcome": o}
        if o == "split":
            f["council_split"] = True  # persistent: a split stays critical at the round cap (OBL-A1-4)
        if o == "withdrawn":
            kstep(repo, state, {**uphold, "type": "council_withdraw", "close_source": src, "close_evidence": "Council unanimous dismiss"})
        elif f.get("council_phase") == "plan":
            r = int(task["slots"][f["slot"]]["p2_round"])
            can_defer = _can_p2_defer(f)
            p2_granted = bool(
                f.get("council_trigger") == "p2_residual"
                and grants.get(f"plan:{f.get('council_batch')}", False)
            )
            if o in ("deferred", "upheld", "blocking") and can_defer and (o == "deferred" or r >= 2):
                kstep(repo, state, {**uphold, "type": "council_defer", "verify_by": f["verify_by"]})
                metric(task, "obligations_deferred")
            else:
                kstep(repo, state, uphold)
                if o == "split":
                    f["needs_decision"] = "council_split"
                elif o == "deferred":
                    f["needs_decision"] = "plan_residual"
                elif p2_granted and o in ("upheld", "blocking"):
                    st = task["slots"][f["slot"]]
                    st["p2_round_cap"] = max(int(st.get("p2_round_cap", 2)), r + 1)
                elif r >= 2:
                    f["needs_decision"] = "plan_risk_upheld"
                # upheld/blocking inside the R1 window (or granted R3): back to open, the plan gets its REVISE_PLAN round
        elif o == "deferred":
            kstep(repo, state, {**uphold, "type": "council_settle", "close_source": src,
                                "close_evidence": "Council: no juror upheld it as blocking; non-binding follow-up recorded"})
            task.setdefault("followups", []).append({"id": f["id"], "file": f["file"], "summary": f["summary"], "votes": vote_pattern(f)})
        elif o == "split" and rev2(state) and f.get("severity") != "blocker":
            kstep(repo, state, {
                "type": "council_settle", "id": f["id"], "council_outcome": "split",
                "close_source": src,
                "close_evidence": "Council split 1v1 on non-Blocker; recorded as residual follow-up",
            })
            task.setdefault("followups", []).append({"id": f["id"], "file": f["file"], "summary": f["summary"], "votes": vote_pattern(f)})
        else:
            kstep(repo, state, uphold)
            if o == "blocking":
                f["needs_decision"] = "council_upheld_blocker" if f["severity"] == "blocker" else "irreversible_upheld"
            elif o == "split" and (f.get("council_trigger") != "max_rounds" or not granted):
                f["needs_decision"] = "council_split"
            elif o == "upheld" and f.get("council_trigger") == "max_rounds" and not granted:
                f["needs_stop"] = True

def parse_and_apply_reply(
    repo: Path, state: dict[str, Any], job: dict[str, Any], raw: str, reply_path: Path, *, reply_mtime: float | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    obj, repaired = extract_last_json(raw, job["mode"])
    if obj is None:
        want = "'votes'" if job["mode"] == "council" else "'new' or 'dispositions'"
        return None, f"NO_JSON_FOUND: no valid {job['mode']} JSON object with {want} found in reply"
    for field, expected in (("review_job_id", job["job_id"]), ("slot", job["slot"]), ("candidate_tree", job["fingerprint"])):
        if obj.get(field) and str(obj[field]).strip() != expected:
            return None, f"ECHO_MISMATCH: {field} {obj[field]!r} != {expected!r}"

    task, sstat, v4 = state["task"], slot_stat(state, job["slot"]), is_v4(state)
    rep, warnings, unverified = {"cosmetic": int(repaired), "semantic": 0}, [], []
    still_open: list[str] = []
    added: list[str] = []

    if job["mode"] == "council":
        live = [fid for fid in job["required_ids"] if any(f["id"] == fid and f["status"] == "council_pending" for f in task["findings"])]
        if bad := [fid for fid in live if council_vote(obj["votes"].get(fid)) is None]:
            # Never fabricate a vote: reject so the juror is retried (or the slot schema-halts).
            return None, f"INVALID_COUNCIL_VOTE: missing or invalid vote for {bad}"
        still_open = apply_council_votes(repo, state, job, obj, rep, warnings)
    else:
        raw_disp, disp_map = obj.get("dispositions"), {}
        if isinstance(raw_disp, dict):
            for k, v in raw_disp.items():
                if isinstance(v, dict):
                    disp_map[str(k)] = (str(v.get("status") or ""), str(v.get("evidence") or ""))
                else:
                    disp_map[str(k)] = (str(v), "")
                    rep["cosmetic"] += 1
        elif isinstance(raw_disp, list):
            rep["cosmetic"] += 1
            for it in raw_disp:
                if isinstance(it, dict) and it.get("id"):
                    disp_map[str(it["id"])] = (str(it.get("status") or ""), str(it.get("evidence") or ""))

        by_id = {f["id"]: f for f in task["findings"]}
        if extra := sorted(set(disp_map) - set(job["required_ids"])):
            rep["cosmetic"] += 1
            warnings.append(f"Ignored extra disposition IDs: {extra}")

        for fid in job["required_ids"]:
            f = by_id.get(fid)
            if not f or f["status"] in (("accepted_dispute", *kernel.CLOSED) if v4 else ("accepted_dispute",)):
                continue
            if fid not in disp_map:
                norm_st, ev, rep["semantic"] = "still_open", "missing disposition (treated as still_open)", rep["semantic"] + 1
                warnings.append(f"Missing disposition for {fid}; treated as still_open")
            else:
                raw_st, ev = disp_map[fid]
                norm_st = DISP_MAP.get(raw_st.strip().lower().replace("-", "_").replace(" ", "_"), "still_open")
                rep["cosmetic"] += int(raw_st.strip().lower() != norm_st)
            was_disp = f["status"] == "disputed"
            if norm_st in ("fixed", "withdrawn"):
                recheck_win = norm_st == "withdrawn" or (job["scope"] == "recheck" and was_disp)
                f.update({"status": "withdrawn" if recheck_win else "closed", "close_evidence": ev, "closed_at": iso_now()})
                sstat["withdrawn_after_dispute" if recheck_win else "fixed_after_rework"] += 1
                if rev2(state):  # D4: empty evidence is allowed but sourced and counted per slot
                    f["close_source"] = f"reviewer:{job['slot']}@{job['fingerprint'][:12]}/r{job['round']}"
                    if job["mode"] == "code" and job["scope"] != "recheck":
                        f["closed_in_code_round"] = int(job["round"])
                        f["closed_on_tree"] = job["fingerprint"]
                    if not ev.strip():
                        k = "withdrawn_without_evidence" if recheck_win else "fixed_without_evidence"
                        sstat[k] = sstat.get(k, 0) + 1
            else:
                still_open.append(fid)
                f["close_evidence"] = ev
                f["reviewed_fp"] = job["fingerprint"]
                if rev2(state) and job["mode"] == "code" and job["scope"] != "recheck":
                    f["still_open_rounds"] = sorted({*(int(x) for x in (f.get("still_open_rounds") or [])), int(job["round"])})
                if was_disp:
                    f["status"] = "recheck_failed"
                elif f["status"] == "deferred_to_p4":
                    kstep(repo, state, {"type": "p4_still_open", "id": fid})

        raw_new = obj.get("new") or []
        if v4 and job["mode"] == "plan" and obj.get("split") is not None:
            split, err = policy.validate_split(obj["split"])
            if split and not task.get("split"):
                task["split"] = {"status": "recommended", **split, "slot": job["slot"], "job_id": job["job_id"]}
            elif err:
                rep["semantic"] += 1
                warnings.append(f"Ignored invalid split recommendation: {err}")
        added = apply_new_v4(repo, state, job, raw_new, rep, unverified) if v4 else apply_new_v3(state, job, raw_new, rep, unverified)

    verdict = "fail" if (still_open or added) else "pass"
    mv = str(obj.get("verdict") or "").strip().lower()
    if mv in ("pass", "fail") and mv != verdict:
        sstat["verdict_mismatch"] += 1
        warnings.append(f"Model verdict {mv!r} != computed {verdict!r}; used computed.")

    created = parse_iso(job.get("created_at"))
    if created:
        mtime = reply_mtime if reply_mtime is not None else reply_path.stat().st_mtime
        replied = dt.datetime.fromtimestamp(mtime, tz=dt.timezone.utc)
        latency = (max(created, min(replied, now_utc())) - created).total_seconds()
        sstat["latency_sum_s"] = round(sstat["latency_sum_s"] + latency, 2)
        if v4:
            metric(task, "reviewer_seconds", round(latency, 2))
    sstat["jobs"] += 1
    sstat["scopes"][job["scope"]] = sstat["scopes"].get(job["scope"], 0) + 1
    sstat["ingest_repairs"] += rep["cosmetic"] + rep["semantic"]
    sstat["repair_cosmetic"] += rep["cosmetic"]
    sstat["repair_semantic"] += rep["semantic"]
    if v4:
        metric(task, "repair_cosmetic", rep["cosmetic"])
        metric(task, "repair_semantic", rep["semantic"])
        if job["mode"] == "plan":
            metric(task, "p2_jobs")
        else:
            task.setdefault("metrics", {}).setdefault("p4_jobs_by_scope", {})
            task["metrics"]["p4_jobs_by_scope"][job["scope"]] = task["metrics"]["p4_jobs_by_scope"].get(job["scope"], 0) + 1

    job.update({"status": "ingested", "ingested_at": iso_now(), "computed_verdict": verdict})
    slot_st = task["slots"][job["slot"]]
    slot_st["active_job_id"] = None
    if job["mode"] == "plan" and (not v4 or job["scope"] != "recheck"):
        # v4: a recheck only re-judges disputed IDs; it never certifies the current plan for the credential.
        slot_st["p2_done"] = True
        slot_st["p2_round"] = max(int(slot_st.get("p2_round", 0)), int(job["round"]))
        slot_st["p2_fp"] = job["fingerprint"]
        if job.get("plan_snap"):
            slot_st["p2_snap"] = job["plan_snap"]
        task["p2_reviewed_fp"] = job["fingerprint"]
    elif job["mode"] == "code":
        slot_st["covered"] = job["fingerprint"]
        if job["fingerprint"] not in task["code_reviewed_trees"]:
            task["code_reviewed_trees"].append(job["fingerprint"])

    return {
        "job_id": job["job_id"], "slot": job["slot"], "mode": job["mode"], "scope": job["scope"],
        "verdict": verdict, "added_findings": added, "still_open": still_open,
        "warnings": warnings, "unverified_warnings": unverified,
        **({"repairs": rep} if v4 else {}),
    }, None


# ---------------------------------------------------------------------------
# Router (single source of truth; auto-gates, renders prompts, auto-pauses)
# ---------------------------------------------------------------------------

def base_code_rounds(state: dict[str, Any]) -> int:
    rpol = state["review_policy"]
    high_base = min(MAX_ROUNDS_HARD_CAP, max(1, int(rpol.get("max_code_review_rounds", MAX_ROUNDS_HARD_CAP))))
    if is_v4(state) and state["task"].get("risk") != "high" and rpol.get("normal_max_code_review_rounds") is not None:
        return min(high_base, max(1, int(rpol["normal_max_code_review_rounds"])))
    return high_base

def max_rounds_for(state: dict[str, Any]) -> int:
    rpol = state["review_policy"]
    task = state["task"]
    base = base_code_rounds(state)
    granted = min(1, int((task.get("budgets") or {}).get("council_rework", 0))) if is_v4(state) else 0
    auto_r = 0
    if rev2(state) and int(task.get("p4_progress_rev") or 0) >= 1:
        auto_cap = max(base, min(6, int(rpol.get("max_auto_blocker_rounds", 4))))
        auto_r = min(max(0, auto_cap - base), max(0, int(task.get("auto_rounds") or 0)))
    return base + min(1, int(task.get("round_extensions", 0))) + granted + auto_r

def council_enabled(state: dict[str, Any]) -> bool:
    rpol = state.get("review_policy") or {}
    return state["task"].get("risk") == "high" or bool(rpol.get("normal_council_enabled", False))

def run_deadline(state: dict[str, Any]) -> dt.datetime | None:
    return parse_iso(state.get("deadline_at"))

def effective_task_deadline(state: dict[str, Any]) -> dt.datetime | None:
    deadlines = (run_deadline(state), parse_iso(state["task"].get("approve_grace_until")))
    return max((d for d in deadlines if d is not None), default=None)

def work_deadline_halt(state: dict[str, Any]) -> tuple[dict[str, Any], int] | None:
    if (deadline := effective_task_deadline(state)) and now_utc() > deadline:
        return {"status": "HALT", "action": "TIER2_HALT", "reason": "WALL_TIME_EXCEEDED", "run_id": state["run_id"]}, EXIT_HALT
    return None

def gate_or_sleep(repo: Path, state: dict[str, Any], slots: list[str], reason: str) -> tuple[dict[str, Any] | None, int | None, list[str]]:
    gate = eval_quota_gate(state, slots)
    if gate["decision"] == "HALT":
        return {"status": "HALT", "action": "TIER2_QUOTA_HALT", "run_id": state["run_id"], "gate": gate}, EXIT_HALT, []
    if gate["decision"] == "SLEEP":
        head = git_out(repo, "rev-parse", "HEAD")
        tree, err = snap_tree(repo, state, head)
        if err or not tree:
            return {"status": "HALT", "action": "TIER2_HALT", "reason": "BASELINE_SNAPSHOT_FAILED", "detail": err}, EXIT_HALT, []
        pause = state["pause"]
        gen = int(pause.get("generation", 0)) + 1
        pause.update({
            "active": True, "generation": gen, "reason": reason, "paused_at": iso_now(),
            "wake_at": gate["wake_at"], "fallback_wake_at": gate["fallback_wake_at"], "slot_resets": gate["slot_resets"],
            "baseline": {"branch": git_out(repo, "rev-parse", "--abbrev-ref", "HEAD"), "head_sha": head, "tree_sha": tree},
        })
        save_state(repo, state)
        prompt = f"dev-loop quota wake: run `python3 {Path(__file__).resolve()} wake --run {state['run_id']} --gen {gen} --owner-thread {state['owner_thread_id']}` and obey its returned action."
        return {
            "status": "SLEEP", "action": "SLEEP", "run_id": state["run_id"], "generation": gen,
            "reason": reason, "warnings": gate.get("warnings") or [],
            "schedule": {"runAt": gate["wake_at"], "fallbackRunAt": gate["fallback_wake_at"], "prompt": prompt},
        }, EXIT_SLEEP, []
    state["pause"]["last_slot_resets"] = {}
    return None, None, gate.get("warnings") or []

def pending_job_summary(state: dict[str, Any], j: dict[str, Any]) -> dict[str, Any]:
    return {
        "job_id": j["job_id"], "slot": j["slot"], "mode": j["mode"], "scope": j["scope"],
        "client_request_id": j.get("client_request_id") or f"dev-loop:{state['run_id']}:{j['job_id']}",
        "target": j.get("target") or state["roles"][j["slot"]]["target"], "prompt_path": j["prompt_path"],
        "reply_path": j["reply_path"], "required_ids": j["required_ids"],
    }

def preflight(repo: Path, state: dict[str, Any], mode: str) -> list[str]:
    """Zero-token checks before any LLM dispatch (v4)."""
    task = state["task"]
    problems: list[str] = validate_contract_files(repo, task["task_dir"])
    prd, prd_err = safe_task_file(repo, task["task_dir"], "prd.md")
    if not prd_err and (prd is None or not prd.read_text(encoding="utf-8", errors="replace").strip()):
        problems.append("prd.md missing or empty")
    for name in ("implement.jsonl", "check.jsonl"):
        p, p_err = safe_task_file(repo, task["task_dir"], name)
        if p_err or p is None:
            continue
        for i, line in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                problems.append(f"{name}:{i}: invalid JSON")
                continue
            ref = next((rec[k] for k in ("file", "path") if isinstance(rec.get(k), str) and rec[k].strip()), None) if isinstance(rec, dict) else None
            if not ref:
                problems.append(f"{name}:{i}: must be a JSON object with a non-empty string \"file\" or \"path\"")
            elif not (repo / ref.strip()).exists() and not git_has(repo, task["base_sha"], ref.strip().rstrip("/")):
                problems.append(f"{name}:{i}: referenced path {ref!r} not found")
    sc = refresh_sensitive_scope(repo, task)
    problems += sc["errors"]
    if mode == "plan":
        auth = auth_dirs(state)
        prd_text = prd.read_text(encoding="utf-8", errors="replace") if (prd is not None and not prd_err) else ""
        decl_red = declared_untracked_red_files(repo, prd_text, task["base_sha"]) if rev2(state) else set()
        if dirty := [p for p in list_dirty_paths(repo, True) if not is_under_any(p, auth) and p not in decl_red]:
            problems.append(f"dirty files outside authorized task dirs: {dirty[:10]}")
        if has_staged_changes(repo, task["base_sha"]):
            problems.append("staged changes present")
        if rev2(state) and not problems:
            problems += preverify_acceptance(repo, state)
    return problems

def preverify_acceptance(repo: Path, state: dict[str, Any]) -> list[str]:
    """Every plan dispatch: the acceptance must parse and its red items must be red at base (re-run only on change)."""
    task = state["task"]
    if (state.get("user_request") or {}).get("status") != "given":
        return ["GOAL_REQUIRED: a P2 plan review needs a clarified goal specification (`start --goal \"<clarified goal>\"`)"]
    spec, errors = acceptance_spec(repo, task)
    if errors:
        return [f"ACCEPTANCE_INVALID: {e}" for e in errors]
    if task["risk"] == "high" and not spec["items"]:
        return ["ACCEPTANCE_REQUIRED_FOR_HIGH_RISK: add an executable ```acceptance block (red:/pass:) to prd.md"]
    acc_checks = required_checks({**task, "acceptance": spec})
    if conflicts := pending_check_conflicts(repo, state, acc_checks, spec):
        return [f"PENDING_QUEUE_CHECK_CONFLICT: {json.dumps(conflicts, ensure_ascii=False)[:400]}"]
    pre = task.get("acceptance_pre")
    if pre and acc_key(spec) == acc_key(pre) and base_probe_fresh(repo, pre, pending_dirs(state)):
        if conflicts := pending_check_conflicts(repo, state, acc_checks, spec, (pre.get("base") or {}).get("results")):
            return [f"PENDING_QUEUE_CHECK_CONFLICT: {json.dumps(conflicts, ensure_ascii=False)[:400]}"]
        return []
    reason, detail = red_at_base(repo, state, spec)
    if reason:
        return [f"{reason}: {json.dumps(detail, ensure_ascii=False)[:400]}"]
    task["acceptance_pre"] = spec
    return []

def refresh_sensitive_scope(repo: Path, task: dict[str, Any]) -> dict[str, Any]:
    sc = task.setdefault("sensitive_scope", {"globs": [], "cli": [], "errors": []})
    plan: list[str] = []
    file_errs: list[str] = []
    for name in ("prd.md", "design.md"):
        p, err = safe_task_file(repo, task["task_dir"], name)
        if err:
            file_errs.append(f"sensitive_scope: {err}")
        elif p is not None:
            plan += policy.parse_sensitive_scope(p.read_text(encoding="utf-8", errors="replace"))
    sc["plan"] = list(dict.fromkeys(plan))
    sc["errors"] = file_errs + [f"sensitive_scope: {e}" for g in sc["plan"] if (e := policy.validate_scope_glob(g))]
    sc["globs"] = list(dict.fromkeys(sc.get("cli", []) + [g for g in sc["plan"] if not policy.validate_scope_glob(g)]))
    return sc

def unauthorized_hits(repo: Path, state: dict[str, Any]) -> tuple[list[str], list[str]]:
    """(sensitive hits outside the approved plan-time scope, hits a still-unapproved declared scope would cover)."""
    allowed, declared = preauth_globs(repo, state), (state["task"].get("sensitive_scope") or {}).get("globs") or []
    # Protected paths (the base manifest and its `protect` globs) only ever pass via sensitive:<tree>.
    protected = set(match_globs(state["task"]["sensitive_hits"], protected_globs(state["task"]))) if rev2(state) else set()
    hits = [h for h in state["task"]["sensitive_hits"] if h in protected or not policy.scope_covers(h, allowed)]
    return hits, ([h for h in hits if h not in protected and policy.scope_covers(h, declared)] if not allowed else [])

def split_sensitive_hits(repo: Path, state: dict[str, Any]) -> tuple[list[str], list[str], list[str]]:
    """Return (protected_hits, soft_sensitive_hits, coverable_soft_hits)."""
    hits, coverable = unauthorized_hits(repo, state)
    if not rev2(state):
        return hits, [], coverable
    prot_set = set(match_globs(state["task"].get("sensitive_hits") or [], protected_globs(state["task"])))
    return [h for h in hits if h in prot_set], [h for h in hits if h not in prot_set], coverable

def compute_needs_p2(
    repo: Path, task_dir: str, risk: str, rpol: dict[str, Any], v4: bool, sensitive_cli: list[str] | None = None,
) -> tuple[bool, int]:
    """Return (needs_p2, p2_reviewer_count) honoring slim normal-risk P2 policy."""
    has_design = bool(task_dir) and (repo / task_dir / "design.md").is_file()
    if risk == "high":
        return True, max(1, int(rpol.get("p2_high_risk_reviewers", 1)))
    p2_def = int(rpol.get("p2_default_reviewers", 1))
    if not v4:
        return has_design, max(1, p2_def)
    if p2_def > 0:
        return has_design, p2_def
    if sensitive_cli:
        return True, 1
    if task_dir:
        for name in ("prd.md", "design.md"):
            p, err = safe_task_file(repo, task_dir, name)
            if not err and p is not None and policy.parse_sensitive_scope(p.read_text(encoding="utf-8", errors="replace")):
                return True, 1
    if has_design:
        spec, _ = acceptance_spec(repo, {"task_dir": task_dir})
        if not spec["items"]:
            return True, 1
    return False, 0

def is_irreversible_plan_hard_stop(task: dict[str, Any], state: dict[str, Any], f: dict[str, Any]) -> bool:
    """Keep PLAN_RISK_UNRESOLVED hard stop ONLY for irreversible findings upheld by council or high-risk council-unavailable."""
    if f.get("class") != "irreversible":
        return False
    if f.get("council_ran") and (_has_uphold_vote(f) or f.get("council_outcome") == "blocking"):
        return True
    return task.get("risk") == "high" and (bool(f.get("residual_error")) or bool(council_unavailable(state)))

def protected_globs(task: dict[str, Any]) -> list[str]:
    return [MANIFEST_REL, *((task.get("manifest") or {}).get("protect") or [])]

def preauth_globs(repo: Path, state: dict[str, Any]) -> list[str]:
    task = state["task"]
    sc = task.get("sensitive_scope") or {}
    return list(sc.get("globs") or []) if f"sensitive-scope:{state_plan_fp(repo, state)}" in task["approvals"] else []

GATE_DRIFT_GATES = ("TIER2_HARNESS_DRIFT", "TIER2_SUPPRESSION", "TIER2_SUPPRESSION_AND_HARNESS")

def unapproved_gate_items(task: dict[str, Any]) -> tuple[str | None, list[dict[str, Any]], str | None, list[dict[str, Any]]]:
    har = task.get("harness") or {}
    sup = task.get("suppression") or {}
    ap = task.get("approvals") or {}
    hd = har.get("digest")
    sd = sup.get("digest")
    unapproved_har = unapproved_harness_items(har, ap)
    need_har = bool(hd) and bool(unapproved_har)
    need_sup = bool(sd) and f"suppress:{sd}" not in ap
    return (
        hd if need_har else None,
        unapproved_har if need_har else [],
        sd if need_sup else None,
        list(sup.get("hits") or []) if need_sup else [],
    )

def gate_drift_decision(state: dict[str, Any]) -> tuple[dict[str, Any], int] | None:
    if not rev2(state):
        return None
    task = state["task"]
    cand = task.get("candidate_tree")
    if not cand or task.get("free_rework_from") == cand:
        return None
    har = task.get("harness") or {}
    sup = task.get("suppression") or {}
    hd, har_drift, sd, sup_hits = unapproved_gate_items(task)
    need_har, need_sup = bool(hd), bool(sd)
    if not (need_har or need_sup):
        return None
    approve_ts: list[str] = []
    reasons: list[str] = []
    extra: dict[str, Any] = {"candidate_tree": cand}
    if need_har:
        approve_ts.append(f"harness:{hd}")
        what_h = [x["path"] for x in har_drift]
        reasons.append(f"Lint/test harness differs from base (config, gate scripts, red-test harness or pytest environment): {what_h}")
        extra["harness"] = {**har, "unapproved": what_h}
    if need_sup:
        approve_ts.append(f"suppress:{sd}")
        what_s = [f"{h['file']}: +{h['net']} {h['token']}" for h in sup_hits]
        reasons.append(f"New suppression, silent-except, excuse or test-weakening markers not allow-listed by the base manifest: {what_s}")
        extra["suppression"] = sup
    gate = (
        "TIER2_SUPPRESSION_AND_HARNESS" if (need_har and need_sup)
        else "TIER2_HARNESS_DRIFT" if need_har
        else "TIER2_SUPPRESSION"
    )
    rework_t = f"rework-gate:{cand}"
    lbl = (
        "approve exact harness and suppression content" if (need_har and need_sup)
        else "approve exact harness content" if need_har
        else "approve exact suppression content"
    )
    return needs_decision(
        state, gate, [], [*approve_ts, rework_t], reasons,
        [(lbl, approve_ts), ("reject and rework (no review round spent)", [rework_t])],
        **extra,
    )

def needs_decision(state: dict[str, Any], gate: str, findings: list[dict[str, Any]], targets: list[str], reasons: list[str],
                   options: list[tuple[str, list[str]]] | None = None, /, **legacy: Any) -> tuple[dict[str, Any], int]:
    """One batched human decision card. Mutually exclusive choices are separate options, each one approve command."""
    run_id = state["run_id"]
    items = [{k: f.get(k) for k in ("id", "severity", "class", "status", "file", "line", "summary")} for f in findings]
    opts = options if options is not None else ([("approve", targets)] if targets else [])
    return {
        "status": "HALT", "action": "NEEDS_DECISION", "gate": gate, "run_id": run_id,
        "decision_card": {
            "reasons": reasons, "items": items, "approve_targets": targets,
            "options": [{"label": label, "targets": ts, "command": f"loop.py approve --run {run_id} --target {','.join(ts)} --user-said \"<quote>\""} for label, ts in opts],
        }, **legacy,
    }, EXIT_HALT

def council_voters(state: dict[str, Any]) -> list[str]:
    authors = set(state["code_author_families"] if state["task"]["candidate_tree"] else state["plan_author_families"])
    return [s for s in state["reviewer_names"] if state["roles"][s]["family"] not in authors]

def council_unavailable(state: dict[str, Any]) -> str | None:
    if len(council_voters(state)) < 2:  # a lone reviewer re-judging its own finding is not a council
        return "INSUFFICIENT_COUNCIL_QUORUM"
    if kernel.budget_left(state["task"], "council_runs", state["review_policy"].get("max_council_runs")) <= 0:
        return "COUNCIL_BUDGET_EXHAUSTED"
    return None

def open_council(repo: Path, state: dict[str, Any], fids: list[str], trigger: str) -> str | None:
    """Move findings to council adjudication by every heterogeneous non-author reviewer. Returns an error or None."""
    task = state["task"]
    if err := council_unavailable(state):
        return err
    phase, voters, limit = "code" if task["candidate_tree"] else "plan", council_voters(state), state["review_policy"].get("max_council_runs")
    kstep(repo, state, {"type": "consume", "budget": "council_runs", "limit": limit})
    metric(task, "council_runs")
    for fid in fids:
        kstep(repo, state, {"type": "council_open", "id": fid})
        next(f for f in task["findings"] if f["id"] == fid).update(council_slots=voters, council_votes={}, council_trigger=trigger,
                                                                    council_phase=phase, council_batch=task["budgets"]["council_runs"])
        log_event(repo, state, "council_open_trigger", id=fid, trigger=trigger)
    return None

def p2_split_rework_ok(task: dict[str, Any], f: dict[str, Any]) -> bool:
    """D1 for P2: a split vote may always be revised inside the slot's cap; past R2 only one bounded extra revision per task."""
    slot = task["slots"][f["slot"]]
    return int(slot["p2_round"]) < int(slot.get("p2_round_cap", 2)) or int(task.get("p2_split_rework_used") or 0) < 1

def p2_rework_eligible(task: dict[str, Any], f: dict[str, Any]) -> bool:
    if f.get("mode") != "plan" or f.get("status") != "open" or not p2_split_rework_ok(task, f):
        return False
    nd = f.get("needs_decision")
    return nd == "council_split" or (nd == "plan_risk_upheld" and _has_uphold_vote(f))

def council_specs(state: dict[str, Any], fingerprint: str, rnd: int) -> list[dict[str, Any]]:
    pend = [f for f in state["task"]["findings"] if f["status"] == "council_pending"]
    specs = []
    for s in state["reviewer_names"]:
        if req := [f["id"] for f in pend if s in f.get("council_slots", []) and s not in f.get("council_votes", {})]:
            specs.append({"mode": "council", "scope": "council", "slot": s, "round": rnd, "fingerprint": fingerprint, "from_tree": None, "required_ids": req})
    return specs

def issue_p2_credential(repo: Path, state: dict[str, Any], plan_fp: str) -> None:
    task = state["task"]
    carried_ids = [f["id"] for f in task["findings"] if f.get("mode") == "plan" and f.get("status") == "open" and f.get("carry_to_p4")]
    task["p2_credential"] = {
        "base_sha": task["base_sha"], "plan_fp": plan_fp, "slots": list(task["p2_slots"]),
        "slot_fps": {s: task["slots"][s]["p2_fp"] for s in task["p2_slots"]}, "issued_at": iso_now(),
        "carried_obligations": carried_ids,
    }
    if not any(f["mode"] == "plan" for f in task["findings"]):
        metric(task, "p2_autopass")
    sc = refresh_sensitive_scope(repo, task)
    # Explicit --sensitive-scope + a clean P2 Risk Gate pass pre-authorizes the scope for every rework tree of this plan.
    if sc["globs"] and set(sc["globs"]) <= set(sc.get("cli") or []):
        task["approvals"][f"sensitive-scope:{plan_fp}"] = {"user_said": "explicit --sensitive-scope + P2 Risk Gate pass", "approved_at": iso_now()}
    log_event(repo, state, "p2_credential", **task["p2_credential"])

def task_stats_row(state: dict[str, Any], terminal: str) -> dict[str, Any]:
    task = state["task"]
    m = task.get("metrics") or {}
    keys = ("p2_jobs", "p2_autopass", "obligations_deferred", "regression_only_skipped", "out_of_scope_demoted",
            "council_runs", "human_interrupts", "repair_cosmetic", "repair_semantic")
    council = state["stats"].get("council") or {}
    row = {
        "ts": iso_now(), "run_id": state["run_id"], "row": "task", "task_uid": task["task_uid"],
        "task_ref": task_ref(task), "task_dir": task["task_dir"] if contract_mode(task) == "dir" else None,
        "terminal_state": terminal, "rounds": task["round"], **{k: m.get(k, 0) for k in keys},
        "p4_jobs_by_scope": m.get("p4_jobs_by_scope", {}), "reviewer_minutes": round(float(m.get("reviewer_seconds", 0)) / 60, 2),
        "council_dismiss_rate": {f: round(c["dismiss"] / c["votes"], 2) for f, c in council.items() if c.get("votes")},
    }
    if rev2(state):
        row.update({"policy_rev": state.get("policy_rev"), "layout": state.get("layout", "legacy"),
                    "acceptance": (task.get("acceptance") or {}).get("status", "none"),
                    "attempts": task.get("attempt", 0), "council_split": sum(bool(f.get("council_split")) for f in task["findings"]),
                    "suppressions": len((task.get("suppression") or {}).get("hits") or []), "late_blockers": m.get("late_blockers", 0)})
    return row

def append_stats(repo: Path, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    with SharedLock(repo):
        sp = rt_dir(repo) / "stats.jsonl"
        sp.parent.mkdir(parents=True, exist_ok=True)
        existing: set[tuple[Any, Any, Any]] = set()
        if sp.is_file():
            for line in sp.read_text(encoding="utf-8", errors="ignore").splitlines():
                try:
                    rec = json.loads(line)
                    if isinstance(rec, dict):
                        existing.add((rec.get("run_id"), rec.get("slot"), rec.get("task_uid")))
                except json.JSONDecodeError:
                    pass
        to_write: list[dict[str, Any]] = []
        for r in rows:
            k = (r.get("run_id"), r.get("slot"), r.get("task_uid"))
            if k not in existing:
                existing.add(k)
                to_write.append(r)
        if to_write:
            with open(sp, "a", encoding="utf-8") as fh:
                for row in to_write:
                    fh.write(json.dumps(row, ensure_ascii=False) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
        return to_write

def flush_pending_stats(repo: Path, state: dict[str, Any]) -> None:
    """Flush any durable pending task stats rows (e.g. from `split`) to stats.jsonl and clear them once durable."""
    pend = state.get("pending_stats") or []
    if not pend:
        return
    append_stats(repo, pend)
    state["pending_stats"] = []
    save_state(repo, state)

def stop_with_evidence(repo: Path, state: dict[str, Any], residual: list[dict[str, Any]], reason: str) -> tuple[dict[str, Any], int]:
    task = state["task"]
    if rev2(state) and (errs := kernel.check_invariants(task)):
        halt("KERNEL_INVARIANT_VIOLATED", violations=errs)  # before any ref or evidence write
    # Separate namespace: finish-run's cleanup of refs/dev-loop/<run>/ must not drop the evidence tree.
    cand = task.get("candidate_tree")
    ref = pin_tree_ref(repo, state["run_id"], task["task_uid"], cand, "refs/dev-loop-evidence") if cand else None
    task["evidence_ref"] = ref
    task["terminal_reason"] = reason
    path = rt_dir(repo) / state["run_id"] / task["task_uid"] / "evidence.json"
    if rev2(state):
        write_evidence(repo, state, "STOPPED_WITH_EVIDENCE", residual, reason)
    else:
        atomic_json(path, {
            "run_id": state["run_id"], "task_uid": task["task_uid"], "task_dir": task["task_dir"], "reason": reason,
            "candidate_tree": cand, "pinned_ref": ref, "round": task["round"], "base_sha": task["base_sha"],
            "residual_obligations": residual, "advice": task.get("advice") or [], "verification": task.get("verification"),
            "council": {f["id"]: f.get("council_votes") for f in task["findings"] if f.get("council_votes")},
        })
    kstep(repo, state, {"type": "terminal", "state": "STOPPED_WITH_EVIDENCE", "reason": reason})
    task["evidence_path"] = str(path)
    save_state(repo, state)
    flush_pending_stats(repo, state)
    append_stats(repo, [task_stats_row(state, "STOPPED_WITH_EVIDENCE")])
    return stopped_payload(state), EXIT_OK

def stopped_payload(state: dict[str, Any]) -> dict[str, Any]:
    task = state["task"]
    return {
        "status": "OK", "action": "STOPPED_WITH_EVIDENCE", "run_id": state["run_id"], "task_dir": task["task_dir"],
        "candidate_tree": task.get("candidate_tree"), "evidence_path": task.get("evidence_path"),
        **({"reason": task.get("terminal_reason")} if task.get("terminal_reason") else {}),
        "message": "Task stopped with pinned evidence (not a PASS). Review evidence_path and run `finish-run`.",
    }

def mint_jobs(repo: Path, state: dict[str, Any], specs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    task = state["task"]
    tuid = task["task_uid"]
    shared_jdir = rt_dir(repo) / state["run_id"] / tuid / "jobs"
    shared_jdir.mkdir(parents=True, exist_ok=True)
    if is_native_layout(state):
        assert_view_ready(repo)
        pub_jdir = safe_view_path(repo, state["run_id"], tuid, "jobs")
        pub_jdir.mkdir(parents=True, exist_ok=True)
    else:
        pub_jdir = shared_jdir
    plan_snap_id: str | None = None
    if is_v4(state) and any(sp["mode"] == "plan" and sp["scope"] != "recheck" for sp in specs):
        task["plan_snap_seq"] = int(task.get("plan_snap_seq") or 0) + 1
        plan_snap_id = f"s{task['plan_snap_seq']}"
        snapshot_plan(repo, state, plan_snap_id)
    minted = []
    for sp in specs:
        task["job_seq"] = int(task.get("job_seq", 0)) + 1
        jid = f"{tuid}-j{task['job_seq']}-{sp['mode']}-r{sp['round']}-{sp['slot']}-{sp['scope']}"
        if is_native_layout(state):
            pp = safe_view_path(repo, state["run_id"], tuid, "jobs", f"{jid}.prompt.md")
            rp = safe_view_path(repo, state["run_id"], tuid, "jobs", f"{jid}.reply.md")
        else:
            pp, rp = pub_jdir / f"{jid}.prompt.md", pub_jdir / f"{jid}.reply.md"
        job = {
            "job_id": jid, "mode": sp["mode"], "scope": sp["scope"], "slot": sp["slot"], "round": sp["round"],
            "client_request_id": f"dev-loop:{state['run_id']}:{jid}",
            "fingerprint": sp["fingerprint"], "from_tree": sp.get("from_tree"), "required_ids": sp["required_ids"],
            "prompt_path": str(pp), "reply_path": str(rp), "status": "pending", "created_at": iso_now(), "ingested_at": None,
        }
        if is_v4(state):
            job["target"] = job_target(state, sp["slot"], sp["mode"], sp["round"], sp["scope"])
            if sp.get("impact"):
                job["impact"] = sp["impact"]
            if sp["mode"] == "plan" and sp["scope"] != "recheck":
                job["plan_snap"] = plan_snap_id
                if sp["scope"] == "delta":
                    slot_st = task["slots"][sp["slot"]]
                    job["base_plan_snap"] = slot_st.get("p2_snap")
                    job["base_plan_fp"] = slot_st.get("p2_fp")
                    job["base_plan_round"] = int(slot_st.get("p2_round") or max(1, int(sp["round"]) - 1))
        prompt_text = render_job_prompt(repo, state, job)
        atomic_write(pp, prompt_text)
        if pub_jdir != shared_jdir:
            pub_spill_str = str(pub_jdir / f"{jid}.diff")
            shared_prompt = prompt_text.replace(f"`{pub_spill_str}`", f"`{jid}.diff`")
            atomic_write(shared_jdir / f"{jid}.prompt.md", shared_prompt)
        if rev2(state):  # machine-readable replay input in SHARED: no prompt scraping, real filters even after GC
            rework = diff_files(repo, sp.get("from_tree"), sp["fingerprint"])[0] if sp["mode"] == "code" and sp.get("from_tree") else None
            atomic_json(shared_jdir / f"{jid}.meta.json", {
                "policy_rev": state.get("policy_rev"), "job_id": jid, "mode": sp["mode"], "scope": sp["scope"], "slot": sp["slot"],
                "round": sp["round"], "task_ref": task_ref(task), "task_dir": task["task_dir"],
                "auth_dirs": list(state.get("authorized_task_dirs") or []), "p4_task_dirs": p4_task_dirs(state),
                "base_sha": task["base_sha"], "from_tree": sp.get("from_tree"), "fingerprint": sp["fingerprint"], "required_ids": sp["required_ids"],
                "product_diff": task.get("product_diff"), "rework_files": rework,
                "required_checks": [{k: r[k] for k in ("cmd", "kind", "sources")} for r in required_checks(task)], "status": "pending"})
        task["jobs"][jid] = job
        task["slots"][sp["slot"]]["active_job_id"] = jid
        minted.append(pending_job_summary(state, job))
        log_event(repo, state, "dispatch", job_id=jid, scope=sp["scope"], required_ids=sp["required_ids"], target=job.get("target"))
    save_state(repo, state)
    return minted

def dispatch_review_specs(repo: Path, state: dict[str, Any], mode: str, specs: list[dict[str, Any]], peek: bool, extra: dict[str, Any]) -> tuple[dict[str, Any], int]:
    task = state["task"]
    max_rej = int(state["review_policy"].get("max_hard_rejects", 2))
    blocked = [
        {"slot": sp["slot"], "rejects": task["hard_rejects"][rkey]}
        for sp in specs
        if task["hard_rejects"].get(rkey := f"{sp['mode']}:{sp['round']}:{sp['fingerprint']}:{sp['slot']}", 0) >= max_rej
    ]
    if blocked:
        return {"status": "HALT", "action": "TIER2_SCHEMA_HALT", "run_id": state["run_id"], "mode": mode, "blocked": blocked, **extra}, EXIT_HALT
    if stop := work_deadline_halt(state):
        return stop
    if peek:
        return {"status": "OK", "action": "REVIEW_NEEDED", "run_id": state["run_id"], "mode": mode, "slots": [x["slot"] for x in specs], **extra}, EXIT_OK
    if is_v4(state) and mode in ("plan", "code") and (problems := preflight(repo, state, mode)):
        return {"status": "OK", "action": "FIX_PREFLIGHT", "run_id": state["run_id"], "mode": mode, "problems": problems,
                "message": "Fix these before any reviewer tokens are spent, then run `loop.py next`."}, EXIT_OK
    stop, code, warns = gate_or_sleep(repo, state, [x["slot"] for x in specs] + ["orchestrator"], f"Quota floor before {mode} review")
    if stop:
        return stop, code or EXIT_HALT
    return {"status": "OK", "action": "REVIEW", "run_id": state["run_id"], "mode": mode, "jobs": mint_jobs(repo, state, specs), "quota_warnings": warns, **extra}, EXIT_OK

def _verify_waive_plan_fp(repo: Path, state: dict[str, Any], cur_fp: str, waive_guard: dict[str, Any]) -> None:
    task = state["task"]
    drifted_slots = [
        s for s in task["p2_slots"]
        if task["slots"][s].get("p2_fp") and not matches_plan_fp(repo, task["task_dir"], task["slots"][s]["p2_fp"], cur_fp)
    ]
    if drifted_slots or cur_fp != waive_guard["expected_fp"]:
        _EVENTS.clear()
        halt(
            "PLAN_MODIFIED_DURING_WAIVE",
            ids=waive_guard["ids"], drifted_slots=drifted_slots, plan_fp=cur_fp,
            recovery="Plan contract docs were edited since P2 review. Revert prd.md/design.md/check.jsonl before waiving with dispute:<ID>, or use rework:<ID> where available so reviewers verify the edited plan.",
        )

def route(
    repo: Path, state: dict[str, Any], peek: bool = False, *, waive_guard: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], int]:
    global _ACTIVE_WAIVE_GUARD
    was_stopped = state["task"].get("terminal_state") == "STOPPED_WITH_EVIDENCE"
    prev_guard = _ACTIVE_WAIVE_GUARD
    if waive_guard is not None and not peek:
        _ACTIVE_WAIVE_GUARD = waive_guard
    try:
        payload, code = _route(repo, state, peek, waive_guard=waive_guard)
        if waive_guard is not None and not peek and not waive_guard.get("saved"):
            if not waive_guard.get("final_verified"):
                _verify_waive_plan_fp(repo, state, state_plan_fp(repo, state), waive_guard)
                waive_guard["final_verified"] = True
            save_state(repo, state)
            waive_guard["saved"] = True
    finally:
        _ACTIVE_WAIVE_GUARD = prev_guard
        _EVENTS.clear()  # mutations route did not save (e.g. a skip before FIX_PREFLIGHT) must not reach the log
    act = str(payload.get("action") or "")
    if not peek and not (act == "STOPPED_WITH_EVIDENCE" and was_stopped) and (
            act in ("NEEDS_DECISION", "STOPPED_WITH_EVIDENCE", "SPLIT_TASK") or act.startswith("TIER2")):
        # An observation, not a state mutation: appended directly.
        _append_event(rt_dir(repo) / "runs" / f"{state['run_id']}.events.jsonl",
                      {"ts": iso_now(), "run_id": state["run_id"], "task_uid": state["task"].get("task_uid"), "kind": "escalation",
                       "action": act, "gate": payload.get("gate"), "reason": payload.get("reason")})
    return payload, code

def _route(
    repo: Path, state: dict[str, Any], peek: bool = False, *, waive_guard: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], int]:
    run_id, task, v4 = state["run_id"], state["task"], is_v4(state)
    cached_plan_fp: str | None = None

    def current_plan_fp() -> str:
        nonlocal cached_plan_fp
        if cached_plan_fp is None:
            cached_plan_fp = state_plan_fp(repo, state)
            if waive_guard is not None and not waive_guard.get("saved"):
                _verify_waive_plan_fp(repo, state, cached_plan_fp, waive_guard)
        return cached_plan_fp
    if state.get("status") != "active":
        return {"status": "OK", "action": "DONE", "run_id": run_id, "run_status": state.get("status")}, EXIT_OK
    if state["pause"].get("active"):
        return {"status": "OK", "action": "PAUSED", "run_id": run_id, "pause": state["pause"]}, EXIT_OK
    if task.get("schema_halted"):
        return {"status": "HALT", "action": "TIER2_SCHEMA_HALT", "run_id": run_id, "schema_halted": task["schema_halted"]}, EXIT_HALT
    if v4 and task.get("terminal_state") == "STOPPED_WITH_EVIDENCE":
        return stopped_payload(state), EXIT_OK

    fin = task["finish"]
    if fin["stage"] == "done":
        if state.get("queue") and state["tasks_completed"] < state["budget"]["max_tasks_per_run"]:
            if (deadline := run_deadline(state)) and now_utc() > deadline:
                return {"status": "OK", "action": "FINISH_RUN", "run_id": run_id, "tasks_completed": state["tasks_completed"], "wall_time_exceeded": True}, EXIT_OK
            if dirty := dirty_paths(repo, state):
                msg = ("Commit uncommitted Trellis archive/journal files before advancing to the next task."
                       if finish_mode(task) == "trellis" else "Commit uncommitted files before advancing to the next task.")
                return {
                    "status": "HALT", "action": "TIER2_COMMIT_TRELLIS_BEFORE_NEXT", "run_id": run_id,
                    "next_task_dir": state["queue"][0], "dirty_files": dirty,
                    "message": msg,
                }, EXIT_HALT
            nxt_dir = state["queue"][0]
            _, nxt_ref, nxt_fmode = derive_contract_meta(repo, nxt_dir, state.get("user_request"))
            return {"status": "OK", "action": "START_NEXT", "run_id": run_id, "next_task_dir": nxt_dir,
                    "task_ref": nxt_ref, "finish_mode": nxt_fmode, "tasks_completed": state["tasks_completed"]}, EXIT_OK
        return {"status": "OK", "action": "FINISH_RUN", "run_id": run_id, "tasks_completed": state["tasks_completed"]}, EXIT_OK
    if fin["stage"] == "hook_modified_tree":
        return {
            "status": "HALT", "action": "TIER2_HOOK_MODIFIED_TREE", "reason": "HOOK_MODIFIED_TREE",
            "run_id": run_id, "work_sha": fin["work_sha"], "base_sha": task["base_sha"],
            "candidate_tree": task["candidate_tree"], "committed_tree": fin.get("committed_tree"),
            "recovery": f"git reset --mixed {task['base_sha']} && re-run loop.py snapshot so hook edits are verified & reviewed.",
        }, EXIT_HALT
    if rev2(state) and task.get("hook_recovery_tree") and task.get("hook_recovery_tree") == task.get("candidate_tree"):
        return {
            "status": "OK", "action": "FIX_CHECKS", "reason": "HOOK_MODIFIED_TREE_REVERIFY",
            "run_id": run_id, "base_sha": task["base_sha"], "candidate_tree": task["candidate_tree"],
            "hook_recoveries": int(task.get("hook_recoveries") or 0),
            "message": "Commit hook modified the committed tree and was auto-reset; re-run `loop.py snapshot` to verify & review the hook-edited tree.",
        }, EXIT_OK
    if fin["stage"] == "archive_mutated_head":
        return {
            "status": "TAMPERED", "action": "TIER2_HALT", "reason": "ARCHIVE_MUTATED_HEAD",
            "run_id": run_id, "work_sha": fin.get("work_sha"),
            "expected_head": fin.get("expected_head"), "actual_head": fin.get("actual_head"),
            "expected_branch": fin.get("expected_branch"), "actual_branch": fin.get("actual_branch"),
            "recovery": f"Archive subcommand mutated HEAD/branch before close_guard. Reset to {fin.get('expected_head')} or `finish-run --abort`.",
        }, EXIT_TAMPERED
    if fin["stage"] in ("commit", "archive", "journal"):
        wsha = find_finish_work_sha(repo, state)
        if fin["stage"] == "commit" and commit_hook_modified_tree(repo, state, wsha):
            return {"status": "OK", "action": "FINISH_TASK", "run_id": run_id, "resume_stage": "commit"}, EXIT_OK
        if rev2(state) and (probs := close_guard(repo, state, work_sha=wsha)):
            if rv_kind := finish_reverify_kind(repo, state, wsha):
                legacy_only = rv_kind in ("legacy_probe", "in_progress") and not close_guard(repo, state, work_sha=wsha, allow_legacy_probe=True)
                return {
                    "status": "OK", "action": "FIX_CHECKS", "reason": "VERIFICATION_STALE",
                    "run_id": run_id, "resume_stage": fin["stage"], "work_sha": wsha,
                    **(
                        {"drifted_files": ["<legacy_probe_schema_rev>"]}
                        if legacy_only else {"problems": probs}
                    ),
                    "recovery": (
                        f"Re-run `loop.py snapshot --run {run_id} --actor-family <family>` to refresh the verification credential under probe rev {PROBE_SCHEMA_REV}, then resume `finish-task`."
                        if legacy_only
                        else f"Verification credential or recorded artifacts are stale ({probs[0]}); re-run `loop.py snapshot --run {run_id} --actor-family <family>` to re-verify the pinned candidate, then resume `finish-task`."
                    ),
                }, EXIT_OK
            return {"status": "HALT", "action": "TIER2_HALT", "reason": "CLOSE_GUARD_FAILED",
                    "run_id": run_id, "resume_stage": fin["stage"], "work_sha": wsha, "problems": probs}, EXIT_HALT
        return {"status": "OK", "action": "FINISH_TASK", "run_id": run_id, "resume_stage": fin["stage"]}, EXIT_OK

    # P2 Plan review (v4: Risk Gate)
    p2_carried_in_route: list[tuple[dict[str, Any], Any]] = []
    if task["needs_p2"] and not task["candidate_tree"]:
        slots = task["slots"]
        if plan_fail := [f for f in task["findings"] if f["mode"] == "plan" and f["status"] == "recheck_failed"]:
            if not v4:
                legacy = {
                    "mode": "plan", "findings": plan_fail, "approval_targets": [f"dispute:{f['id']}" for f in plan_fail],
                    "rework_targets": [f"rework:{f['id']}" for f in plan_fail if int(slots[f["slot"]]["p2_round"]) < 2],
                }
                return {"status": "HALT", "action": "TIER2_DISPUTE", "run_id": run_id, **legacy}, EXIT_HALT
            c_ok = council_enabled(state) and not council_unavailable(state)
            to_c = [f for f in plan_fail if c_ok and not f.get("council_ran")]
            if peek:
                if to_c:
                    return {"status": "OK", "action": "COUNCIL_NEEDED", "run_id": run_id, "mode": "plan", "finding_ids": [f["id"] for f in to_c]}, EXIT_OK
                return {"status": "OK", "action": "REVISE_PLAN", "run_id": run_id, "task_dir": task["task_dir"], "open_findings": plan_fail}, EXIT_OK
            for f in plan_fail:
                f["status"] = "open"
                if f in to_c:
                    log_event(repo, state, "recheck_failed_to_council", id=f["id"], mode="plan")
                else:
                    log_event(repo, state, "recheck_failed_upheld", id=f["id"], mode="plan")
            if to_c:
                open_council(repo, state, [f["id"] for f in to_c], "recheck_failed")
            save_state(repo, state)
            if waive_guard is not None:
                waive_guard["saved"] = True
            return _route(repo, state, peek, waive_guard=waive_guard)
        if rev2(state) and (p2_reopened := [f for f in task["findings"] if f["mode"] == "plan" and f["status"] == "ledger_reopened"]):
            if peek:
                return {"status": "OK", "action": "LEDGER_REOPEN_SETTLE_PENDING", "run_id": run_id, "mode": "plan", "finding_ids": [f["id"] for f in p2_reopened]}, EXIT_OK
            for f in p2_reopened:
                dec_id = str(f.get("ledger_id") or "unknown")
                f["status"] = "ledger_settled"
                f["ledger_id"] = dec_id
                f["close_source"] = f"ledger:{dec_id}"
                f["close_evidence"] = "Kept committed Decision Ledger entry (prose cannot overturn user waiver)"
                f["needs_decision"] = None
                log_event(repo, state, "ledger_reopen_rejected_prose", id=f["id"], ledger_id=dec_id)
            save_state(repo, state)
            if waive_guard is not None:
                waive_guard["saved"] = True
            return _route(repo, state, peek, waive_guard=waive_guard)
        if pend_p2 := [j for j in task["jobs"].values() if j["mode"] in ("plan", "council") and j["status"] == "pending"]:
            return {"status": "OK", "action": "AWAIT_REPLIES", "run_id": run_id, "mode": "plan", "pending_jobs": [pending_job_summary(state, j) for j in pend_p2]}, EXIT_OK
        if v4 and contract_mode(task) != "goal" and (split := task.get("split")) and split.get("status") == "recommended" and not any(f["status"] in kernel.LIVE for f in task["findings"]):
            return {
                "status": "OK", "action": "SPLIT_TASK", "run_id": run_id, "task_dir": task["task_dir"], "split": split,
                "message": "Create 2-3 child task dirs (prd.md + task.json with \"parent\": \"<this task dir>\"), then run "
                           "`loop.py split --run <id> --children <d1,d2>`; or `loop.py split --run <id> --decline --reason <why>`.",
            }, EXIT_OK
        cur_fp = current_plan_fp()
        p2_slots = task["p2_slots"]
        initial = [
            {
                "mode": "plan", "scope": "plan", "slot": s, "round": 1, "fingerprint": cur_fp,
                "required_ids": [f["id"] for f in task["findings"] if f["mode"] == "plan" and f["slot"] == s and f["status"] == "open"],
            }
            for s in p2_slots if int(slots[s]["p2_round"]) < 1
        ]
        if initial:
            return dispatch_review_specs(repo, state, "plan", initial, peek, {})

        rechecks = []
        for s in p2_slots:
            disp_fs = [f for f in task["findings"] if f["mode"] == "plan" and f["slot"] == s and f["status"] == "disputed"]
            if disp_fs:
                rfp = disp_fs[0].get("reviewed_fp") or slots[s]["p2_fp"] or cur_fp
                rechecks.append({"mode": "plan", "scope": "recheck", "slot": s, "round": int(slots[s]["p2_round"]), "fingerprint": rfp, "required_ids": [f["id"] for f in disp_fs]})
        if rechecks:
            return dispatch_review_specs(repo, state, "plan", rechecks, peek, {})

        if v4:
            p2_cr = max(2, max((int(slots[s]["p2_round"]) for s in p2_slots), default=2))
            if specs := council_specs(state, cur_fp, p2_cr):
                return dispatch_review_specs(repo, state, "council", specs, peek, {})
            urgent_decide = [
                f for f in task["findings"]
                if f["mode"] == "plan"
                and (f["status"] == "ledger_reopened" or (f["status"] == "open" and f.get("needs_decision") == "council_split"))
            ]
        else:
            urgent_decide = []

        open_plan_active = [
            f for f in task["findings"]
            if f["mode"] == "plan" and f["status"] == "open" and not f.get("carry_to_p4") and not f.get("needs_decision")
        ]
        if open_plan_active and not urgent_decide:
            revisit = [s for s in p2_slots if int(slots[s]["p2_round"]) < int(slots[s].get("p2_round_cap", 2)) and any(f["slot"] == s for f in open_plan_active)]
            if any(matches_plan_fp(repo, task["task_dir"], slots[s]["p2_fp"], cur_fp) for s in revisit):
                if stop := work_deadline_halt(state):
                    return stop
                return {"status": "OK", "action": "REVISE_PLAN", "run_id": run_id, "task_dir": task["task_dir"], "open_findings": open_plan_active}, EXIT_OK
            if revisit:
                # v4: a clean slot that only saw the old plan re-checks the revision too, without exceeding its round cap.
                stale = [s for s in p2_slots if s not in revisit and slots[s]["p2_fp"] != cur_fp] if v4 else []
                delta = [
                    {"mode": "plan", "scope": "delta", "slot": s,
                     "round": (int(slots[s]["p2_round"]) + 1 if s in revisit else min(int(slots[s]["p2_round"]) + 1, int(slots[s].get("p2_round_cap", 2)))),
                     "fingerprint": cur_fp, "required_ids": [f["id"] for f in open_plan_active if f["slot"] == s]}
                    for s in [*revisit, *stale]
                ]
                return dispatch_review_specs(repo, state, "plan", delta, peek, {})
            if not v4:
                return {
                    "status": "HALT", "action": "TIER2_PLAN_UNRESOLVED", "run_id": run_id, "mode": "plan",
                    "open_findings": open_plan_active, "approval_targets": [f"dispute:{f['id']}" for f in open_plan_active],
                }, EXIT_HALT
            # v4 end of P2 R2+: every residual gets a transition, council, or unified decide evaluation.
            if peek:
                return {"status": "OK", "action": "P2_RESIDUAL_PENDING", "run_id": run_id, "open_findings": open_plan_active}, EXIT_OK
            to_council = [f["id"] for f in open_plan_active if policy.p2_residual(f) == "council"]
            for f in open_plan_active:
                if (disp := policy.p2_residual(f)) == "defer":
                    kstep(repo, state, {"type": "auto_defer", "id": f["id"], "verify_by": f["verify_by"]})  # reviewer prose: rendered, never executed
                    metric(task, "obligations_deferred")
                elif disp == "decide":
                    f["needs_decision"] = "plan_residual"
            if to_council:
                err = open_council(repo, state, to_council, "p2_residual") if council_enabled(state) else "NORMAL_COUNCIL_DISABLED"
                if err:
                    for f in task["findings"]:
                        if f["id"] in to_council:
                            f.update(needs_decision="plan_residual", residual_error=err)
            save_state(repo, state)
            if waive_guard is not None:
                waive_guard["saved"] = True
            return _route(repo, state, peek, waive_guard=waive_guard)

        if v4 and (decide := [f for f in task["findings"] if f["mode"] == "plan" and (f["status"] == "ledger_reopened" or (f["status"] == "open" and f.get("needs_decision")))]):
            ur = state.get("user_request") or {}
            ur_lines = len(ur.get("text", "").splitlines()) if rev2(state) and ur.get("status") == "given" else 0
            split_rec = bool((task.get("split") or {}).get("status") == "recommended" and contract_mode(task) != "goal")
            all_p2_covered = all(slots[s]["p2_fp"] == cur_fp for s in p2_slots)
            allow_split_carry = int(task.get("council_rev") or 0) >= 1
            eligible_carry = [
                f for f in decide
                if rev2(state) and f["status"] == "open" and not p2_rework_eligible(task, f)
                and policy.p2_can_carry_to_p4(
                    f, task_dir=task["task_dir"], request_lines=ur_lines, risk=task["risk"],
                    split_recommended=split_rec, allow_split_carry=allow_split_carry,
                )[0]
            ]
            stuck = [f for f in decide if f not in eligible_carry]
            if stuck:
                irrev_stuck = [f for f in stuck if is_irreversible_plan_hard_stop(task, state, f)] if rev2(state) else stuck
                if irrev_stuck:
                    waive = [f"dispute:{f['id']}" for f in decide]
                    rework = [f"rework:{f['id']}" for f in decide if p2_rework_eligible(task, f)]
                    reasons = [f"{f['id']}: {f.get('needs_decision') or f['status']}" + (f" ({f['residual_error']})" if f.get("residual_error") else "") for f in decide]
                    if (res_err := next((f["residual_error"] for f in stuck if f.get("residual_error")), None)) and all(f.get("residual_error") for f in stuck):
                        hdr = f"Locked plan risk open after P2 R2; council unavailable ({res_err})."
                    else:
                        hdr = "Plan risk needs a human call (waive with dispute:<ID>, revise the plan where offered, or abort)."
                    return needs_decision(
                        state, "PLAN_RISK_UNRESOLVED", decide, waive + rework,
                        [hdr, *reasons],
                        [("waive", waive)] + ([("revise the plan", rework)] if rework else []),
                    )
                past_cap = [f for f in stuck if int(slots[f["slot"]]["p2_round"]) >= int(slots[f["slot"]].get("p2_round_cap", 2))]
                can_revise = all(
                    p2_rework_eligible(task, f) or int(slots[f["slot"]]["p2_round"]) < int(slots[f["slot"]].get("p2_round_cap", 2))
                    for f in stuck
                ) and (not past_cap or int(task.get("p2_split_rework_used") or 0) < 1)
                if can_revise:
                    if peek:
                        return {"status": "OK", "action": "REVISE_PLAN", "run_id": run_id, "task_dir": task["task_dir"],
                                "open_findings": stuck, "p2_auto_revise_pending": True}, EXIT_OK
                    if past_cap:
                        task["p2_split_rework_used"] = int(task.get("p2_split_rework_used") or 0) + 1
                        for s in dict.fromkeys(f["slot"] for f in past_cap):
                            slots[s]["p2_round_cap"] = int(slots[s]["p2_round"]) + 1
                    for f in stuck:
                        f["needs_decision"] = None
                    log_event(repo, state, "p2_auto_revise", ids=[f["id"] for f in stuck],
                              p2_split_rework_used=int(task.get("p2_split_rework_used") or 0))
                    save_state(repo, state)
                    if waive_guard is not None:
                        waive_guard["saved"] = True
                    return _route(repo, state, peek, waive_guard=waive_guard)
                if peek:
                    return {"status": "OK", "action": "STOPPED_WITH_EVIDENCE_PENDING", "run_id": run_id,
                            "open_findings": stuck, "reason": "plan_risk_unresolved_budget_exhausted"}, EXIT_OK
                return stop_with_evidence(repo, state, stuck, "plan_risk_unresolved_budget_exhausted")
            if not all_p2_covered:
                if waive_guard is not None and not peek:
                    _verify_waive_plan_fp(repo, state, state_plan_fp(repo, state), waive_guard)
                if peek:
                    return {"status": "OK", "action": "P2_REENTRY_REQUIRED", "run_id": run_id, "plan_fp": cur_fp, "credential": task.get("p2_credential")}, EXIT_OK
                if stop := work_deadline_halt(state):
                    return stop
                limit = state["review_policy"].get("max_p2_reentries")
                if kernel.budget_left(task, "p2_reentry", limit) <= 0:
                    return stop_with_evidence(repo, state, [], "plan_modified_after_p2_budget_exhausted")
                if problems := preflight(repo, state, "plan"):
                    return {"status": "OK", "action": "FIX_PREFLIGHT", "run_id": run_id, "mode": "plan", "problems": problems,
                            "message": "Plan changed after P2 review; fix these so it can be re-reviewed, then run `loop.py next`."}, EXIT_OK
                kstep(repo, state, {"type": "consume", "budget": "p2_reentry", "limit": limit})
                log_event(repo, state, "p2_reentry", previous=task.get("p2_credential"), plan_fp=cur_fp)
                task["p2_credential"] = None
                for fx in task["findings"]:
                    if fx.get("mode") == "plan" and (fx.get("carry_to_p4") or fx in eligible_carry):
                        fx["carry_to_p4"] = False
                        fx["needs_decision"] = None
                for s in p2_slots:
                    slots[s]["p2_round"] = 0
                    slots[s]["p2_round_cap"] = 2
                    slots[s]["p2_snap"] = None
                save_state(repo, state)
                return _route(repo, state, peek)
            if stop := work_deadline_halt(state):
                return stop
            if peek:
                return {"status": "OK", "action": "P2_CARRY_PENDING", "run_id": run_id, "carried_ids": [f["id"] for f in eligible_carry]}, EXIT_OK
            for f in eligible_carry:
                p2_carried_in_route.append((f, f.get("needs_decision")))
                f["carry_to_p4"] = True
                f["needs_decision"] = None
                metric(task, "obligations_carried")
                log_event(repo, state, "p2_carried_to_p4", id=f["id"], slot=f["slot"])

    # P3 Implement (v4: bound to the P2 pass credential)
    if not task["candidate_tree"]:
        if stop := work_deadline_halt(state):
            return stop
        plan_items: list[dict[str, Any]] = []
        if v4 and contract_mode(task) != "goal" and not task["needs_p2"]:
            late_p2, late_need = compute_needs_p2(repo, task["task_dir"], task["risk"], state["review_policy"], v4, (task.get("sensitive_scope") or {}).get("cli"))
            if late_p2:
                # design.md or sensitive_scope written after `start`: the task now needs the P2 risk gate before any code.
                if finish_mode(task) == "trellis" and ((repo / task["task_dir"] / "design.md").is_file() or task["risk"] == "high") and not (repo / task["task_dir"] / "implement.md").is_file():
                    return {"status": "HALT", "action": "TIER2_HALT", "reason": "DESIGN_ADDED_REQUIRES_P2", "run_id": run_id, "missing": ["implement.md"]}, EXIT_HALT
                if rev2(state) and (state.get("user_request") or {}).get("status") != "given":
                    return {"status": "HALT", "action": "TIER2_HALT", "reason": "GOAL_REQUIRED_FOR_P2", "run_id": run_id,
                            "recovery": "P2 needs a clarified goal specification (never raw user words): `finish-run --abort`, then restart with `start --goal \"<clarified goal>\"`."}, EXIT_HALT
                if peek:
                    return {"status": "OK", "action": "P2_ACTIVATION_REQUIRED", "run_id": run_id, "task_dir": task["task_dir"]}, EXIT_OK
                plan_amods = build_plan_author_models(state["roles"], state.get("implementer_mode", "self"), state["plan_author_families"])
                task["p2_slots"] = select_p2_slots(state["plan_author_families"], state["reviewer_names"], state["roles"], late_need, task["risk"], plan_amods)
                task["needs_p2"] = True
                log_event(repo, state, "p2_activated", reason="design.md added after start", p2_slots=task["p2_slots"])
                save_state(repo, state)
                if waive_guard is not None:
                    waive_guard["saved"] = True
                return _route(repo, state, peek, waive_guard=waive_guard)
        if v4 and task["needs_p2"]:
            cur_fp, cred = current_plan_fp(), task.get("p2_credential")
            valid = bool(cred) and cred["plan_fp"] == cur_fp and cred["base_sha"] == task["base_sha"]
            covered = all(task["slots"][s]["p2_fp"] == cur_fp for s in task["p2_slots"])
            if not valid and not cred and covered:
                if not peek:  # peek reports IMPLEMENT without persisting the credential
                    if rev2(state):  # freeze acceptance with the credential; re-run base only if it changed since pre-verify
                        pre = task.get("acceptance_pre")
                        changed = not (pre and acc_key(acceptance_spec(repo, task)[0]) == acc_key(pre) and base_probe_fresh(repo, pre, pending_dirs(state)))
                        problems = preflight(repo, state, "plan") if changed else []
                        reason, detail = (None, None) if problems else freeze_acceptance(repo, state, "p2")
                        if problems or reason:
                            if p2_carried_in_route:
                                for fx_rb, prev_nd in p2_carried_in_route:
                                    fx_rb["carry_to_p4"] = False
                                    fx_rb["needs_decision"] = prev_nd
                                    metric(task, "obligations_carried", -1)
                                _EVENTS[:] = [(ep, er) for ep, er in _EVENTS if er.get("kind") != "p2_carried_to_p4"]
                            return {"status": "OK", "action": "FIX_PREFLIGHT", "run_id": run_id, "mode": "plan",
                                    "problems": problems or [f"{reason}: {json.dumps(detail, ensure_ascii=False)[:400]}"],
                                    "message": "The acceptance must be red at base before the P2 credential is issued; fix it, then `loop.py next`."}, EXIT_OK
                    if waive_guard is not None and not waive_guard.get("saved"):
                        cur_fp = state_plan_fp(repo, state)
                        _verify_waive_plan_fp(repo, state, cur_fp, waive_guard)
                        waive_guard["final_verified"] = True
                    issue_p2_credential(repo, state, cur_fp)
                    save_state(repo, state)
                    if waive_guard is not None:
                        waive_guard["saved"] = True
                    p2_carried_in_route.clear()
            elif not valid:
                if peek:
                    return {"status": "OK", "action": "P2_REENTRY_REQUIRED", "run_id": run_id, "plan_fp": cur_fp, "credential": cred}, EXIT_OK
                limit = state["review_policy"].get("max_p2_reentries")
                if kernel.budget_left(task, "p2_reentry", limit) <= 0:
                    return stop_with_evidence(repo, state, [], "plan_modified_after_p2_budget_exhausted")
                if problems := preflight(repo, state, "plan"):  # check before burning the one re-entry
                    return {"status": "OK", "action": "FIX_PREFLIGHT", "run_id": run_id, "mode": "plan", "problems": problems,
                            "message": "Plan changed after the P2 pass; fix these so it can be re-reviewed, then run `loop.py next`."}, EXIT_OK
                kstep(repo, state, {"type": "consume", "budget": "p2_reentry", "limit": limit})
                log_event(repo, state, "p2_reentry", previous=cred, plan_fp=cur_fp)
                task["p2_credential"] = None
                for fx in task["findings"]:
                    if fx.get("mode") == "plan" and fx.get("carry_to_p4"):
                        fx["carry_to_p4"] = False
                        fx["needs_decision"] = None
                for s in task["p2_slots"]:
                    task["slots"][s]["p2_round"] = 0
                    task["slots"][s]["p2_round_cap"] = 2
                    task["slots"][s]["p2_snap"] = None
                save_state(repo, state)
                return _route(repo, state, peek)
            elif p2_carried_in_route and not peek:
                if waive_guard is not None and not waive_guard.get("saved"):
                    cur_fp = state_plan_fp(repo, state)
                    _verify_waive_plan_fp(repo, state, cur_fp, waive_guard)
                    waive_guard["final_verified"] = True
                save_state(repo, state)
                if waive_guard is not None:
                    waive_guard["saved"] = True
                p2_carried_in_route.clear()
            plan_items = [{k: a.get(k) for k in ("id", "file", "summary", "fix", "reason")} for a in task.get("plan_advice") or []]
            plan_items += [{"id": f["id"], "file": f["file"], "summary": f["summary"], "verify_by": f.get("verify_by"), "obligation": True}
                           for f in task["findings"] if f["status"] == "deferred_to_p4"]
            plan_items += [
                {
                    "id": f["id"], "file": f["file"], "summary": f["summary"],
                    "fix": f.get("fix"), "evidence_ref": f.get("evidence_ref"),
                    "obligation": True, "carried_from_p2": True,
                }
                for f in task["findings"] if f.get("mode") == "plan" and f.get("status") == "open" and f.get("carry_to_p4")
            ]
        imp_extra: dict[str, str] = {}
        if state["implementer_mode"] == "delegate" and not peek:
            stop, code, _ = gate_or_sleep(repo, state, ["implementer", "orchestrator"], "Quota floor before delegated P3 implementation")
            if stop:
                return stop, code or EXIT_HALT
            if v4:
                imp_extra = mint_implementer_prompt(repo, state, "IMPLEMENT", plan_items=plan_items)
            save_state(repo, state)
        return {"status": "OK", "action": "IMPLEMENT", "run_id": run_id, "task_dir": task["task_dir"],
                "task_ref": task_ref(task), "finish_mode": finish_mode(task),
                "implementer": state["roles"]["implementer"], "implementer_mode": state["implementer_mode"],
                "plan_findings_to_address": plan_items, **imp_extra}, EXIT_OK

    # P4 Code review
    cand = task["candidate_tree"]
    if pend_code := [j for j in task["jobs"].values() if j["mode"] in ("code", "council") and j["status"] == "pending"]:
        return {"status": "OK", "action": "AWAIT_REPLIES", "run_id": run_id, "mode": "code", "candidate_tree": cand, "round": task["round"], "pending_jobs": [pending_job_summary(state, j) for j in pend_code]}, EXIT_OK
    if rev2(state) and task.get("free_rework_from") == cand:
        if stop := work_deadline_halt(state):
            return stop
        open_gate_f = [f for f in task["findings"] if f["status"] == "open"]
        gate_rw_extra: dict[str, str] = {}
        if state["implementer_mode"] == "delegate" and not peek:
            stop, code, _ = gate_or_sleep(repo, state, ["implementer", "orchestrator"], "Quota floor before gate-rejected rework")
            if stop:
                return stop, code or EXIT_HALT
            if v4:
                gate_rw_extra = mint_implementer_prompt(repo, state, "REWORK", open_findings=open_gate_f, reason="GATE_REJECTED_REWORK")
            save_state(repo, state)
        return {
            "status": "OK", "action": "REWORK", "run_id": run_id, "round": task["round"],
            "reason": "GATE_REJECTED_REWORK",
            "open_findings": open_gate_f,
            "implementer": state["roles"]["implementer"], "implementer_mode": state["implementer_mode"],
            **gate_rw_extra,
        }, EXIT_OK
    if rev2(state) and (gd := gate_drift_decision(state)) is not None:
        return gd

    base_tree, code_specs, skipped = git_out(repo, "rev-parse", f"{task['base_sha']}^{{tree}}"), [], False
    req_states = ("open", "disputed", "recheck_failed", "deferred_to_p4") if v4 else ("open", "disputed", "recheck_failed")
    p4_slots = list(task.get("p4_slots") or state["reviewer_names"])
    if v4:
        for f in task["findings"]:
            if f["status"] in req_states and f.get("slot") in state["reviewer_names"] and f["slot"] not in p4_slots:
                p4_slots.append(f["slot"])
    for s in p4_slots:
        cov = task["slots"][s]["covered"]
        req_all = [f["id"] for f in task["findings"] if f["slot"] == s and f["status"] in req_states]
        disp = [f["id"] for f in task["findings"] if f["slot"] == s and f["status"] == "disputed"]
        if cov is None:
            code_specs.append({"mode": "code", "scope": "full", "slot": s, "round": task["round"], "fingerprint": cand, "from_tree": base_tree, "required_ids": req_all})
        elif cov != cand:
            if not req_all and v4:
                files, err = diff_files(repo, cov, cand)
                auth = auth_dirs(state)
                files = product_files(files, auth, task["registered_checks"])
                delta, err2 = diff_line_delta(repo, cov, cand, auth) if files is not None else (None, err)
                open_files = [f["file"] for f in task["findings"] if f["status"] in kernel.LIVE]
                trig = policy.impact_triggers(files, delta, open_files, state["sensitive_globs"],
                                              int(state["review_policy"].get("regression_recheck_line_threshold", 120)), err or err2)
                if not trig:
                    if not peek:
                        task["slots"][s]["covered"] = cand
                        metric(task, "regression_only_skipped")
                        log_event(repo, state, "regression_only_skipped", slot=s, from_tree=cov, candidate_tree=cand)
                        skipped = True
                    continue
                code_specs.append({"mode": "code", "scope": "regression_only", "slot": s, "round": task["round"], "fingerprint": cand, "from_tree": cov, "required_ids": [], "impact": trig})
                continue
            code_specs.append({"mode": "code", "scope": "delta" if req_all else "regression_only", "slot": s, "round": task["round"], "fingerprint": cand, "from_tree": cov, "required_ids": req_all})
        elif disp:
            code_specs.append({"mode": "code", "scope": "recheck", "slot": s, "round": task["round"], "fingerprint": cand, "from_tree": None, "required_ids": disp})
    if code_specs:
        return dispatch_review_specs(repo, state, "code", code_specs, peek, {"round": task["round"], "candidate_tree": cand})
    if skipped:
        save_state(repo, state)
    if v4 and (specs := council_specs(state, cand, task["round"])):
        return dispatch_review_specs(repo, state, "council", specs, peek, {"round": task["round"], "candidate_tree": cand})

    # Convergence + Sensitive gate
    if rc_failed := [f for f in task["findings"] if f["status"] == "recheck_failed"]:
        if not v4:
            legacy = {"round": task["round"], "findings": rc_failed, "approval_targets": [f"dispute:{f['id']}" for f in rc_failed], "rework_targets": [f"rework:{f['id']}" for f in rc_failed]}
            return {"status": "HALT", "action": "TIER2_DISPUTE", "run_id": run_id, **legacy}, EXIT_HALT
        c_ok = council_enabled(state) and not council_unavailable(state)
        to_c = [f for f in rc_failed if c_ok and not f.get("council_ran")]
        if peek:
            if to_c:
                return {"status": "OK", "action": "COUNCIL_NEEDED", "run_id": run_id, "mode": "code", "finding_ids": [f["id"] for f in to_c]}, EXIT_OK
            if task["round"] >= max_rounds_for(state):
                return {"status": "OK", "action": "STOPPED_WITH_EVIDENCE_PENDING", "run_id": run_id, "open_findings": rc_failed}, EXIT_OK
            return {"status": "OK", "action": "REWORK", "run_id": run_id, "round": task["round"], "open_findings": rc_failed}, EXIT_OK
        for f in rc_failed:
            f["status"] = "open"
            if f in to_c:
                log_event(repo, state, "recheck_failed_to_council", id=f["id"], mode="code")
            else:
                log_event(repo, state, "recheck_failed_upheld", id=f["id"], mode="code")
        if to_c:
            open_council(repo, state, [f["id"] for f in to_c], "recheck_failed")
        save_state(repo, state)
        return _route(repo, state, peek, waive_guard=waive_guard)
    if v4 and (reopened := [f for f in task["findings"] if f["status"] == "ledger_reopened"]):
        if rev2(state):
            if peek:
                return {"status": "OK", "action": "LEDGER_REOPEN_SETTLE_PENDING", "run_id": run_id, "mode": "code", "finding_ids": [f["id"] for f in reopened]}, EXIT_OK
            for f in reopened:
                dec_id = str(f.get("ledger_id") or "unknown")
                f["status"] = "ledger_settled"
                f["ledger_id"] = dec_id
                f["close_source"] = f"ledger:{dec_id}"
                f["close_evidence"] = "Kept committed Decision Ledger entry (prose cannot overturn user waiver)"
                f["needs_decision"] = None
                log_event(repo, state, "ledger_reopen_rejected_prose", id=f["id"], ledger_id=dec_id)
            save_state(repo, state)
            return _route(repo, state, peek, waive_guard=waive_guard)
        keep, accept = [f"dispute:{f['id']}" for f in reopened], [f"rework:{f['id']}" for f in reopened]
        return needs_decision(state, "LEDGER_REOPEN", reopened, keep, ["A reviewer reopened a ledger decision with new evidence."],
                              [("keep the ledger decision", keep), ("accept the reopen and rework", accept)], rework_targets=accept)
    if open_f := [f for f in task["findings"] if f["status"] == "open"]:
        if rev2(state) and int(task.get("p4_progress_rev") or 0) >= 1 and not peek:
            rcnts = task.setdefault("p4_round_open_counts", {})
            rk = str(task["round"])
            if rcnts.get(rk) != len(open_f):
                rcnts[rk] = len(open_f)
                save_state(repo, state)
        max_r = max_rounds_for(state)
        if task["round"] >= max_r and rev2(state) and int(task.get("p4_progress_rev") or 0) >= 1 and work_deadline_halt(state) is None:
            rpol = state["review_policy"]
            base_r = base_code_rounds(state)
            auto_cap = max(base_r, min(6, int(rpol.get("max_auto_blocker_rounds", 4))))
            auto_ok, auto_why = policy.p4_auto_round_ok(
                task["findings"],
                int(task["round"]),
                task.get("p4_round_open_counts"),
                candidate_tree=cand,
                base_rounds=base_r,
                max_auto_rounds=auto_cap,
                auto_rounds_used=int(task.get("auto_rounds") or 0),
            )
            if auto_ok:
                if peek:
                    hspots_pk = policy.p4_hotspots(task["findings"], int(task["round"]))
                    return {
                        "status": "OK", "action": "REWORK", "run_id": run_id, "round": task["round"],
                        "auto_round_pending": True, "open_findings": open_f,
                        **({"hotspots": hspots_pk} if hspots_pk else {}),
                        "implementer": state["roles"]["implementer"], "implementer_mode": state["implementer_mode"],
                    }, EXIT_OK
                task["auto_rounds"] = int(task.get("auto_rounds") or 0) + 1
                metric(task, "auto_rounds_granted")
                log_event(repo, state, "p4_auto_round", round=task["round"], auto_rounds=task["auto_rounds"], reason=auto_why)
                max_r = max_rounds_for(state)
                save_state(repo, state)
        if task["round"] >= max_r:
            stop_t = f"stop:{cand}" if (rev2(state) and int(task["round_extensions"]) >= 1) else None
            legacy = {
                "round": task["round"], "max_rounds": max_r, "open_findings": open_f,
                "waive_targets": [f"dispute:{f['id']}" for f in open_f],
                "extend_target": f"extend:{cand}" if int(task["round_extensions"]) < 1 else None,
                **({"stop_target": stop_t} if stop_t else {}),
            }
            if not v4:
                return {"status": "HALT", "action": "TIER2_MAX_ROUNDS_EXCEEDED", "run_id": run_id, **legacy}, EXIT_HALT
            critical = [
                f for f in open_f
                if f["severity"] == "blocker" or f.get("needs_decision")
                or (rev2(state) and (f.get("council_split") or f.get("carry_to_p4")))
            ]
            fresh = [f["id"] for f in open_f if not f.get("council_ran")]
            if not critical and fresh and council_enabled(state) and not any(f.get("needs_stop") for f in open_f) and not council_unavailable(state):
                if peek:
                    return {"status": "OK", "action": "COUNCIL_NEEDED", "run_id": run_id, "finding_ids": fresh}, EXIT_OK
                open_council(repo, state, fresh, "max_rounds")
                save_state(repo, state)
                return _route(repo, state, peek)
            if peek:
                return {"status": "OK", "action": "STOPPED_WITH_EVIDENCE_PENDING", "run_id": run_id, "open_findings": open_f}, EXIT_OK
            return stop_with_evidence(repo, state, open_f, "max_rounds_exceeded_with_open_findings")
        if stop := work_deadline_halt(state):
            return stop
        hspots = policy.p4_hotspots(task["findings"], int(task["round"])) if (rev2(state) and int(task.get("p4_progress_rev") or 0) >= 1) else []
        rw_extra: dict[str, str] = {}
        if state["implementer_mode"] == "delegate" and not peek:
            stop, code, _ = gate_or_sleep(repo, state, ["implementer", "orchestrator"], f"Quota floor before R{task['round'] + 1} rework")
            if stop:
                return stop, code or EXIT_HALT
            if v4:
                rw_extra = mint_implementer_prompt(repo, state, "REWORK", open_findings=open_f)
            save_state(repo, state)
        return {
            "status": "OK", "action": "REWORK", "run_id": run_id, "round": task["round"], "open_findings": open_f,
            **({"hotspots": hspots} if hspots else {}),
            "implementer": state["roles"]["implementer"], "implementer_mode": state["implementer_mode"], **rw_extra,
        }, EXIT_OK

    if rev2(state):
        if live := [f for f in task["findings"] if f["status"] in kernel.LIVE]:  # catch-all: e.g. an undispatched deferred_to_p4
            deferred = [f for f in live if f["status"] == "deferred_to_p4"]
            if deferred:
                if peek:
                    return {"status": "OK", "action": "REWORK", "run_id": run_id, "round": task["round"],
                            "open_findings": deferred, "deferred_auto_reopen_pending": True}, EXIT_OK
                for f in deferred:
                    kstep(repo, state, {"type": "p4_still_open", "id": f["id"]})
                save_state(repo, state)
                return _route(repo, state, peek, waive_guard=waive_guard)
            if peek:
                return {"status": "OK", "action": "STOPPED_WITH_EVIDENCE_PENDING", "run_id": run_id,
                        "open_findings": live, "reason": "unresolved_live_findings_invariant"}, EXIT_OK
            return stop_with_evidence(repo, state, live, "unresolved_live_findings_invariant")
        if not credential_ok(task, repo):  # verified before any human is asked to approve the candidate
            v = task.get("verification") or {}
            drifted = credential_drifted_files(repo, task)
            return {"status": "OK", "action": "FIX_CHECKS", "reason": "VERIFICATION_STALE", "run_id": run_id, "attempt": task.get("attempt"),
                    "verification_status": v.get("status"), "missing": credential_missing(task), "candidate_tree": cand,
                    **({"drifted_files": drifted} if drifted else {}),
                    "message": "No passing engine verification covers this candidate and its current required checks. Re-run `loop.py snapshot`."}, EXIT_OK

    if rev2(state):
        prot_hits, soft_hits, _ = split_sensitive_hits(repo, state)
        if soft_hits != (task.get("sensitive_audit_notice") or []):
            task["sensitive_audit_notice"] = soft_hits
            if not peek:
                save_state(repo, state)
        if soft_hits and task["risk"] != "high":
            cur_p4 = list(task.get("p4_slots") or state["reviewer_names"])
            if len(cur_p4) < min(2, len(state["reviewer_names"])):
                if peek:
                    return {"status": "OK", "action": "REVIEW_NEEDED", "run_id": run_id, "mode": "code",
                            "slots": list(state["reviewer_names"][:2])}, EXIT_OK
                task["p4_slots"] = list(state["reviewer_names"][:2])
                log_event(repo, state, "p4_escalated_second_reviewer", reasons=[f"sensitive_hits:{soft_hits[:5]}"], p4_slots=task["p4_slots"])
                save_state(repo, state)
                return _route(repo, state, peek, waive_guard=waive_guard)
        if prot_hits and f"sensitive:{cand}" not in task["approvals"]:
            legacy = {"candidate_tree": cand, "sensitive_hits": prot_hits, "verification": task.get("verification"), "approval_target": f"sensitive:{cand}"}
            opts = [("approve these protected paths for this candidate", [f"sensitive:{cand}"])]
            return needs_decision(state, "TIER2_SENSITIVE", [], [f"sensitive:{cand}"],
                                  [f"Protected paths outside authorization: {prot_hits}"], opts, **legacy)
    else:
        hits, coverable = unauthorized_hits(repo, state) if v4 else (task["sensitive_hits"], [])
        if hits and f"sensitive:{cand}" not in task["approvals"]:
            legacy = {"candidate_tree": cand, "sensitive_hits": hits, "verification": task.get("verification"), "approval_target": f"sensitive:{cand}"}
            if v4:
                opts = [("approve these sensitive paths for this candidate", [f"sensitive:{cand}"])]
                if coverable:  # the declared plan scope covers some hits: approving it survives rework trees
                    opts.append((f"approve the declared plan scope (covers {coverable})", [f"sensitive-scope:{state_plan_fp(repo, state)}"]))
                return needs_decision(state, "TIER2_SENSITIVE", [], [t for _, ts in opts for t in ts], [f"Sensitive paths outside the pre-authorized scope: {hits}"], opts, **legacy)
            return {"status": "HALT", "action": "TIER2_SENSITIVE", "run_id": run_id, **legacy}, EXIT_HALT
    if rev2(state) and (gd := gate_drift_decision(state)) is not None:
        return gd
    return {"status": "OK", "action": "FINISH_TASK", "run_id": run_id, "candidate_tree": cand, "round": task["round"],
            "task_dir": task["task_dir"], "task_ref": task_ref(task), "finish_mode": finish_mode(task)}, EXIT_OK


# ---------------------------------------------------------------------------
# Subcommands
# ---------------------------------------------------------------------------

def validate_task_dir(repo: Path, raw_dir: str | None, *, ephemeral: bool = False) -> str:
    rel = (raw_dir or "").replace("\\", "/").strip().rstrip("/")
    while rel.startswith("./"):
        rel = rel[2:]
    if ephemeral:
        if not rel:
            halt("INVALID_TASK_DIR", task_dir=raw_dir, detail="--ephemeral requires --task-dir <slug>")
        if "/" not in rel:
            if not re.fullmatch(r"[A-Za-z0-9._-]+", rel) or rel in (".", "..", "archive"):
                halt("INVALID_TASK_DIR", task_dir=raw_dir, detail="ephemeral slug must match [A-Za-z0-9._-]+ and not be 'archive'")
            rel = f"{policy.EPHEMERAL_ROOT}/{rel}"
        elif not rel.startswith(policy.EPHEMERAL_ROOT + "/"):
            halt("INVALID_TASK_DIR", task_dir=raw_dir, detail=f"--ephemeral expects a slug or path under {policy.EPHEMERAL_ROOT}/")
        root = policy.EPHEMERAL_ROOT
    else:
        root = task_root_of(rel)
        if not root:
            halt("INVALID_TASK_DIR", task_dir=raw_dir)
    if ".." in rel.split("/") or rel == f"{root}/archive" or rel.startswith(f"{root}/archive/"):
        halt("INVALID_TASK_DIR", task_dir=raw_dir)
    repo_real = repo.resolve()
    tasks_root = (repo / root).resolve()
    real = (repo / rel).resolve()  # symlinks must not escape the task root (or a symlinked root) or land in archive
    if tasks_root != repo_real / root or tasks_root not in real.parents or real.is_relative_to(tasks_root / "archive"):
        halt("INVALID_TASK_DIR", task_dir=raw_dir, resolved=str(real))
    rel = real.relative_to(repo_real).as_posix()  # canonical spelling for dedupe / cycle checks
    if errs := validate_contract_files(repo, rel):
        halt("INVALID_TASK_DIR", task_dir=rel, errors=errs)
    prd_p, _ = safe_task_file(repo, rel, "prd.md")
    if prd_p is None:
        halt("TASK_DIR_OR_PRD_MISSING", task_dir=rel)
    return rel

def init_task_state(
    repo: Path, task_uid: str, task_dir: str, risk: str, state_or_cfg: dict[str, Any],
    plan_authors: list[str], rev_names: list[str], roles: dict[str, Any],
    v4: bool = False, sensitive_cli: list[str] | None = None,
    *, run_id: str | None = None, user_request: dict[str, Any] | None = None,
) -> dict[str, Any]:
    cmode, tref, fmode = derive_contract_meta(repo, task_dir, user_request) if v4 else ("dir", task_dir, "trellis")
    rpol = state_or_cfg["review_policy"]
    needs_p2, p2_need = compute_needs_p2(repo, task_dir, risk, rpol, v4, sensitive_cli)
    has_design = bool(task_dir) and (repo / task_dir / "design.md").is_file()
    if needs_p2 and (has_design or risk == "high") and fmode == "trellis" and not (repo / task_dir / "implement.md").is_file():
        halt("PLAN_INCOMPLETE", task_dir=task_dir, missing=["implement.md"])
    imp_mode_cur = str(state_or_cfg.get("implementer_mode") or "self")
    plan_amods = build_plan_author_models(roles, imp_mode_cur, plan_authors) if v4 else None
    p2_slots = select_p2_slots(plan_authors, rev_names, roles, p2_need, risk, plan_amods) if needs_p2 else []
    p4_need = int(rpol.get("p4_high_risk_reviewers", len(rev_names)) if risk == "high" else rpol.get("p4_default_reviewers", len(rev_names)))
    p4_slots = list(rev_names[:max(1, min(p4_need, len(rev_names)))]) if v4 else list(rev_names)
    extra: dict[str, Any] = {}
    if v4:
        if errs := [e for g in sensitive_cli or [] if (e := policy.validate_scope_glob(g))]:
            halt("INVALID_SENSITIVE_SCOPE", errors=errs)
        extra = json.loads(json.dumps(V4_TASK_DEFAULTS))
        extra["verify_rev"] = 1
        extra["p4_progress_rev"] = 1
        extra["council_rev"] = 1
        extra["p4_slots"] = p4_slots
        extra["task_ref"] = tref
        extra["contract_mode"] = cmode
        extra["finish_mode"] = fmode
        extra["sensitive_scope"] = {"globs": list(sensitive_cli or []), "cli": list(sensitive_cli or []), "errors": []}
        # Frozen per task from its own base: a task never edits the gate that judges it.
        extra["manifest"], errs, extra["manifest_meta"] = load_manifest_with_meta(repo, git_out(repo, "rev-parse", "HEAD"))
        if errs:
            halt("MANIFEST_INVALID_AT_BASE", errors=errs)
        if cmode != "dir":
            extra["contract_fp"] = compute_plan_fp(repo, task_dir, True)
            if run_id and _ROOT is not None:
                snapshot_contract_to_shared(repo, run_id, task_uid, task_dir)
    return {
        **extra,
        "task_uid": task_uid, "task_dir": task_dir, "task_ref": tref, "contract_mode": cmode, "finish_mode": fmode,
        "risk": risk, "base_sha": git_out(repo, "rev-parse", "HEAD"),
        "needs_p2": needs_p2, "p2_slots": p2_slots, "p2_reviewed_fp": None, "schema_halted": None,
        "round": 0, "round_extensions": 0, "candidate_tree": None, "code_reviewed_trees": [],
        "registered_checks": [], "verification": None, "sensitive_hits": [], "rule_or_test_hits": [],
        "slots": {s: {"covered": None, "p2_done": False, "p2_round": 0, "p2_round_cap": 2, "p2_snap": None, "p2_fp": None, "active_job_id": None} for s in rev_names},
        "jobs": {}, "job_seq": 0, "findings": [], "approvals": {}, "hard_rejects": {},
        "finish": {"stage": None, "title": None, "summary": None, "branch": None, "work_sha": None, "idempotency_key": None},
    }

def freeze_or_halt(repo: Path, state: dict[str, Any], cleanup: Path | None = None) -> None:
    """Tasks without P2 freeze acceptance now, while the worktree is exactly base + authorized task dirs.
    P2 tasks are pre-verified on every plan dispatch and frozen with the P2 credential."""
    task = state["task"]
    p_reason, p_detail, p_extra = inspect_pending_queue(repo, task["base_sha"], pending_dirs(state))
    if p_reason:
        if cleanup:
            shutil.rmtree(cleanup, ignore_errors=True)
        halt(p_reason, detail=p_detail, **p_extra)
    spec, errors = acceptance_spec(repo, task)
    if conflicts := pending_check_conflicts(repo, state, required_checks({**task, "acceptance": spec}), spec):
        if cleanup:
            shutil.rmtree(cleanup, ignore_errors=True)
        halt("PENDING_QUEUE_CHECK_CONFLICT", conflicts=conflicts)
    if task["needs_p2"]:
        reason, detail = ("ACCEPTANCE_REQUIRED_FOR_HIGH_RISK", "add an executable ```acceptance block to prd.md") if task["risk"] == "high" and not spec["items"] and not errors else (None, None)
    else:
        reason, detail = freeze_acceptance(repo, state, "start")
    if reason:
        if cleanup:
            shutil.rmtree(cleanup, ignore_errors=True)
        halt(reason, detail=detail)

def verify_snapshot_rev2(repo: Path, state: dict[str, Any], args: argparse.Namespace, tree: str) -> tuple[dict[str, Any], list[str]]:
    """Engine verification of a candidate. Any failure voids the credential; success returns the new credential."""
    task = state["task"]
    acc = task.get("acceptance") or {}
    spec, acc_errs = acceptance_spec(repo, task)
    if acc_errs:
        halt("ACCEPTANCE_INVALID", errors=acc_errs)
    if spec["block_digest"] != acc.get("block_digest"):  # the exam is frozen and not approvable
        halt("ACCEPTANCE_CHANGED_AFTER_FREEZE", frozen=acc.get("block_digest"), current=spec["block_digest"],
             recovery="Restore the frozen ```acceptance block in prd.md, or `finish-run --abort` and restart.")
    modified: list[str] = []
    for p, sha in sorted((acc.get("files") or {}).items()):
        fp, ferr = safe_repo_file(repo, p)
        if ferr or fp is None or file_sha(fp) != sha:
            modified.append(p)
    if modified:
        halt("ACCEPTANCE_FILE_MODIFIED", files=modified, recovery="Red acceptance tests are frozen at kickoff: restore them, or abort and restart.")
    srcs = task.setdefault("check_sources", {})
    for c in args.check or []:
        if "implementer" not in srcs.setdefault(c, []):
            srcs[c].append("implementer")
    verify_excl = auth_dirs(state)
    act_verify, verr = compute_active_verify(repo, task, tree, verify_excl)
    if act_verify is None:
        halt("DIFF_FAILED", detail=verr)
    task["active_verify"] = act_verify
    required, warnings = required_checks(task), []
    if conflicts := pending_check_conflicts(repo, state, required, acc):
        halt("PENDING_QUEUE_CHECK_CONFLICT", conflicts=conflicts)
    if not required and not args.no_checks_reason:
        emit({"status": "OK", "action": "FIX_CHECKS", "reason": "MISSING_VERIFICATION_EVIDENCE",
              "message": "Pass --check <cmd> (or --no-checks-reason when nothing is executable). --attest is a claim, not evidence."})
    if required and args.no_checks_reason:
        warnings.append("--no-checks-reason ignored: this task has required checks")
    pdirs = pending_dirs(state)
    # OBL-A1-3: capture prior watched harness & pending-queue paths BEFORE voiding the old credential, then persist `in_progress`.
    watched_before = collect_watched_harness(repo, task, pdirs)
    pend_before = collect_pending_files(repo, pdirs)
    task["attempt"] = n = int(task.get("attempt") or 0) + 1
    task["registered_checks"] = check_cmds(task)
    adir = rt_dir(repo) / state["run_id"] / task["task_uid"] / "attempts" / f"a{n}"
    base_v = {"attempt": n, "tree": tree, "contract_digest": contract_digest(task), "attestations": list(args.attest or []),
              "no_checks_reason": None if required else args.no_checks_reason, "dir": str(adir),
              "verify_excluded": verify_excl,
              "watched_repo": sorted(watched_before[1]), "watched_ext": sorted(watched_before[2])}
    task["verification"] = {**base_v, "status": "in_progress", "checks": []}
    save_state(repo, state)
    results, problem = run_checks(repo, state, required, adir, tree, "candidate", acc.get("files"), watched=watched_before)
    if post_conflicts := pending_check_conflicts(repo, state, required, acc, results):
        task["verification"] = {**base_v, "status": "failed", "reason": "PENDING_QUEUE_CHECK_CONFLICT", "checks": results}
        save_state(repo, state)
        halt("PENDING_QUEUE_CHECK_CONFLICT", conflicts=post_conflicts)
    failed = [r for r in results if not check_passed(r)]
    if problem or failed:
        outs = {r["outcome"] for r in failed}
        reason = (problem or {}).get("reason") or (
            "ACCEPTANCE_EXEC_ERROR" if "exec_error" in outs
            else "ACCEPTANCE_STILL_RED" if "red" in outs
            else "VERIFY_ARTIFACTS_MISSING" if "missing_artifact" in outs
            else "CHECKS_FAILED"
        )
        task["verification"] = {**base_v, "status": "failed", "reason": reason, "checks": results}
        save_state(repo, state)
        emit({"status": "OK", "action": "FIX_CHECKS", **(problem or {}), "reason": reason, "attempt": n, "dir": str(adir),
              "checks": [{k: r.get(k) for k in ("cmd", "sources", "rc", "outcome", "per_node", "missing_artifacts", "log")} for r in results],
              "missing": [r["cmd"] for r in failed] + [r["cmd"] for r in required[len(results):]],
              "droppable": [f"drop-check:{sha256_hex(r['cmd'].encode())[:12]}/{s}" for r in failed for s in r["sources"] if not s.startswith(("gate:", "acceptance:", "verify:"))],
              "warnings": warnings})
    pend_inputs = (
        {"count": len(pend_before), "digest": sha256_hex(json.dumps(sorted(pend_before.items())).encode())[:12], "files": pend_before}
        if pend_before else None
    )
    return {**base_v, "status": "passed", "checks": results,
            "harness_snapshot": harness_snapshot_files(repo, acc, results),
            "ignored_files": ignored_python_files(repo),
            **({"pending_inputs": pend_inputs} if pend_inputs else {})}, warnings

def check_clean_except(repo: Path, allowed_dirs: list[str], v4: bool = False, extra_files: set[str] | None = None) -> None:
    if has_staged_changes(repo):
        halt("STAGED_CHANGES_PRESENT")
    allow_f = extra_files or set()
    if dirty := [p for p in list_dirty_paths(repo, v4) if not is_under_any(p, allowed_dirs) and p not in allow_f]:
        halt("DIRTY_WORKTREE", files=dirty)

def build_goal_prd(user_request: dict[str, Any], accepts: list[str]) -> str:
    """Build lightweight goal prd.md without embedding raw goal prose (prevents fenced sensitive_scope/acceptance injection)."""
    for a in accepts:
        if not a or not a.strip() or "\n" in a or "\r" in a:
            halt("ACCEPTANCE_INVALID", detail=f"each --accept entry must be a single non-empty line: {a!r}")
    lines_n = len(user_request["text"].splitlines())
    parts = [
        "# Goal Contract\n",
        "```user_request\n"
        f"sha256: {user_request['sha256']}\n"
        f"lines: {lines_n}\n"
        "source: state.user_request (clarified goal rendered in reviewer prompts)\n"
        "```\n",
    ]
    if accepts:
        parts.append("```acceptance\n" + "\n".join(a.strip() for a in accepts) + "\n```\n")
    text = "\n".join(parts)
    items, errs = policy.parse_acceptance(text)
    if errs or len(items) != len(accepts) or policy.parse_sensitive_scope(text):
        halt("ACCEPTANCE_INVALID", errors=errs or ["acceptance block read-back count mismatch or unexpected sensitive_scope"])
    return text

def cmd_start(args: argparse.Namespace) -> None:
    repo = git_root()
    with RepoLock(repo):
        if args.run:
            if not args.task_dir:
                halt("QUEUE_NEEDS_TASK_DIRS" if args.goal else "TASK_DIR_REQUIRED")
            if args.accept:
                halt("ACCEPT_ONLY_FOR_GOAL_TASKS")
            assert_lease(repo, args.run)
            state = load_state(repo, args.run)
            if state["status"] != "active" or state["task"]["finish"]["stage"] != "done":
                halt("PREVIOUS_TASK_NOT_DONE")
            if state["tasks_completed"] >= state["budget"]["max_tasks_per_run"]:
                halt("MAX_TASKS_BUDGET_REACHED")
            if (dl := run_deadline(state)) and now_utc() > dl:
                halt("WALL_TIME_EXCEEDED")
            if git_out(repo, "rev-parse", "--abbrev-ref", "HEAD") != state["branch"]:
                halt("BRANCH_CHANGED")
            if run_cmd(["git", "merge-base", "--is-ancestor", state["head_sha"], "HEAD"], cwd=repo).returncode != 0:
                halt("HEAD_REWOUND_SINCE_LAST_TASK")
            next_dir = validate_task_dir(repo, args.task_dir, ephemeral=bool(args.ephemeral))
            if next_dir not in state.get("queue", []):
                halt("UNAUTHORIZED_TASK_DIR", task_dir=next_dir, queue=state.get("queue", []))
            allowed_q = [q for q in state["queue"] if not is_under_any(q, [policy.EPHEMERAL_ROOT])]
            nxt_prd_p, nxt_prd_err = safe_task_file(repo, next_dir, "prd.md")
            nxt_prd_txt = nxt_prd_p.read_text(encoding="utf-8", errors="replace") if (nxt_prd_p is not None and not nxt_prd_err) else ""
            extra_red = declared_untracked_red_files(repo, nxt_prd_txt, git_out(repo, "rev-parse", "HEAD")) if rev2(state) else set()
            check_clean_except(repo, allowed_q, is_v4(state), extra_files=extra_red)
            # Split siblings inherit the parent's risk (never downgraded), scope, and split depth.
            meta = (state.get("queue_meta") or {}).get(next_dir) or {}
            risk = "high" if "high" in (args.risk, meta.get("risk")) else (args.risk or meta.get("risk") or "normal")
            scope = list(dict.fromkeys((meta.get("sensitive_cli") or []) + list(args.sensitive_scope or [])))
            new_queue = [q for q in state["queue"] if q != next_dir]
            next_uid = f"t{int(state.get('task_seq', 1)) + 1}"
            allow_sf = bool(args.allow_same_family_model or state.get("allow_same_family_model"))
            next_roles = json.loads(json.dumps(state["roles"]))
            next_rev_names = list(state["reviewer_names"])
            roster_meta: dict[str, Any] | None = None
            if is_v4(state) and isinstance(state.get("config_snapshot"), dict) and not state.get("cli_pinned_reviewers"):
                cfg_snap = state["config_snapshot"]
                imp_fam_q = next_roles["implementer"]["family"]
                sel_pairs, roster_meta = select_task_roster(
                    cfg_snap, imp_fam_q, risk, next_roles, state.get("implementer_mode", "self"),
                    state["plan_author_families"], allow_same_family_cli=allow_sf,
                )
                existing_rev_nums = [int(k.split("_", 1)[1]) for k in next_roles if k.startswith("reviewer_") and k.split("_", 1)[1].isdigit()]
                next_num = max(existing_rev_nums, default=0) + 1
                chosen_names: list[str] = []
                for rfam, is_sf in sel_pairs:
                    cand_slot = make_slot(rfam, cfg_snap, "reviewer_probe", use_high=(risk == "high"))
                    cand_slot["same_family_distinct_model"] = bool(is_sf)
                    cand_mod = norm_model_id(cand_slot["target"]["model"])
                    matched = next(
                        (sn for sn, sr in sorted(next_roles.items())
                         if sn.startswith("reviewer_") and sn not in chosen_names
                         and sr.get("family") == rfam
                         and norm_model_id((sr.get("target") or {}).get("model")) == cand_mod
                         and bool(sr.get("same_family_distinct_model")) == bool(is_sf)),
                        None,
                    )
                    if matched is None:
                        matched = f"reviewer_{next_num}"
                        next_num += 1
                    cand_slot["role_type"] = "reviewer"
                    next_roles[matched] = cand_slot
                    chosen_names.append(matched)
                next_rev_names = chosen_names
            code_authors_q = [next_roles["implementer"]["family"]]
            code_amods_q = build_code_author_models(next_roles, state.get("implementer_mode", "self"), code_authors_q)
            if errs := check_heterogeneity(code_authors_q, {s: next_roles[s] for s in next_rev_names},
                                           author_models=code_amods_q, risk=risk, allow_same_family=allow_sf):
                halt("HETEROGENEITY_VIOLATION", errors=errs)
            new_task = init_task_state(
                repo, next_uid, next_dir, risk, state, state["plan_author_families"], next_rev_names,
                next_roles, is_v4(state), scope, run_id=state["run_id"], user_request=state.get("user_request"),
            )
            if roster_meta is not None:
                new_task["roster_selection"] = roster_meta
            if meta.get("split_parent"):
                new_task["split_parent"] = meta["split_parent"]
            if rev2(state):
                freeze_or_halt(repo, {**state, "roles": next_roles, "reviewer_names": next_rev_names, "queue": new_queue, "task": new_task})
            # B4 + B3: finalize previous task's SHARED meta & PASS/pending stats rows before replacing `state['task']`.
            reconcile_shared_meta(repo, state)
            pend_stats = list(state.get("pending_stats") or [])
            if is_v4(state) and state["task"].get("terminal_state") == "PASS":
                pend_stats.append(task_stats_row(state, "PASS"))
            if pend_stats:
                append_stats(repo, pend_stats)
                state["pending_stats"] = []
            state["roles"] = next_roles
            state["reviewer_names"] = next_rev_names
            state["allow_same_family_model"] = allow_sf
            state["queue"] = new_queue
            state["task_seq"] = int(state.get("task_seq", 1)) + 1
            state["code_author_families"] = code_authors_q
            state["task"] = new_task
            if isinstance(roster_meta, dict) and roster_meta.get("mode") == "degraded":
                log_event(repo, state, "roster_degraded", **roster_meta)
            log_event(repo, state, "task_start", task_ref=task_ref(new_task))
            save_state(repo, state)
            payload, code = route(repo, state)
            if rev2(state) and not (new_task.get("manifest_meta") or {}).get("present"):
                payload = {**payload, "warnings": [*(payload.get("warnings") or []),
                                                   "No .devloop/manifest.json at base_sha (gate=0/0): repo test/lint suite will not run automatically unless configured or passed via --check / acceptance."]}
            emit(payload, code)

        if not args.owner_thread or not args.orchestrator_family:
            halt("MISSING_REQUIRED_ARGS", need=["--owner-thread", "--orchestrator-family"])
        if any_existing_lease(repo):
            with SharedLock(repo):
                reap_dangling_start_lease(repo)
        if existing := any_existing_lease(repo):
            halt("ACTIVE_RUN_ALREADY_EXISTS", lease=existing)
        branch = git_out(repo, "rev-parse", "--abbrev-ref", "HEAD")
        if not branch or branch in ("HEAD", "main", "master"):
            halt("PROTECTED_OR_DETACHED_BRANCH", branch=branch)

        cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
        schema = 4 if int(cfg.get("schema_version") or 3) >= 4 else 3  # v3 configs keep v3 policy and legacy layout end to end
        v4cfg = schema >= 4
        goal = sys.stdin.read() if args.goal == "-" else args.goal
        user_request = {"status": "given", "text": goal.strip("\n"), "sha256": sha256_hex(goal.strip("\n").encode())} if goal and goal.strip() else {"status": "missing"}
        accepts = list(args.accept or [])
        risk = args.risk or "normal"
        is_goal_mode = not args.task_dir

        if not v4cfg:
            native_flags = [f for cond, f in (
                (bool(args.ephemeral), "--ephemeral"), (bool(accepts), "--accept"),
                (bool(args.allow_same_family_model), "--allow-same-family-model"),
                (is_goal_mode and user_request["status"] == "given", "--goal (without --task-dir)"),
            ) if cond]
            if native_flags:
                halt("NATIVE_MODE_REQUIRES_V4_CONFIG", flags=native_flags)
            if is_goal_mode:
                halt("TASK_DIR_OR_GOAL_REQUIRED")
            if not runtime_gitignored(repo, False):
                halt("RUNTIME_NOT_GITIGNORED")
            bind_root(legacy_dir(repo), "legacy")
        else:
            ensure_view_ignored(repo)
            bind_root(shared_dir(repo), "native")

        goal_prd_text: str | None = None
        if is_goal_mode:
            if args.ephemeral:
                halt("INVALID_TASK_DIR", task_dir=None, detail="--ephemeral requires --task-dir <slug>")
            if user_request["status"] != "given":
                halt("TASK_DIR_OR_GOAL_REQUIRED")
            if risk == "high":
                halt("HIGH_RISK_NEEDS_TASK_DIR", detail="High-risk tasks require --task-dir or --ephemeral --task-dir <slug>.")
            if args.queue:
                halt("QUEUE_NEEDS_TASK_DIRS")
            goal_prd_text = build_goal_prd(user_request, accepts)
            task_dir = ""
            queue: list[str] = []
            authorized_dirs: list[str] = []
            extra_red = declared_untracked_red_files(repo, goal_prd_text, git_out(repo, "rev-parse", "HEAD"))
            check_clean_except(repo, [], True, extra_files=extra_red)
        else:
            if accepts:
                halt("ACCEPT_ONLY_FOR_GOAL_TASKS")
            if args.ephemeral and args.queue:
                halt("EPHEMERAL_QUEUE_UNSUPPORTED")
            task_dir = validate_task_dir(repo, args.task_dir, ephemeral=bool(args.ephemeral))
            is_ephem = is_under_any(task_dir, [policy.EPHEMERAL_ROOT])
            if not v4cfg and not task_dir.startswith(".trellis/tasks/"):
                halt("NATIVE_MODE_REQUIRES_V4_CONFIG", flags=[task_dir])
            if is_ephem and args.queue:
                halt("EPHEMERAL_QUEUE_UNSUPPORTED")
            queue = list(dict.fromkeys(q for q in (validate_task_dir(repo, x) for x in (args.queue.split(",") if args.queue else []) if x.strip()) if q != task_dir))
            if any(is_under_any(q, [policy.EPHEMERAL_ROOT]) for q in queue):
                halt("EPHEMERAL_QUEUE_UNSUPPORTED")
            if not v4cfg and any(not q.startswith(".trellis/tasks/") for q in queue):
                halt("NATIVE_MODE_REQUIRES_V4_CONFIG", flags=queue)
            if v4cfg and queue:
                all_dirs = [task_dir, *queue]
                for i, a in enumerate(all_dirs):
                    for b in all_dirs[i + 1:]:
                        if is_under_any(a, [b]) or is_under_any(b, [a]):
                            halt("QUEUE_DIRS_OVERLAP", dirs=[a, b])
            authorized_dirs = [] if is_ephem else ([task_dir] + queue)
            extra_red = set()
            if v4cfg:
                td_prd_p, td_prd_err = safe_task_file(repo, task_dir, "prd.md")
                td_prd_txt = td_prd_p.read_text(encoding="utf-8", errors="replace") if (td_prd_p is not None and not td_prd_err) else ""
                extra_red = declared_untracked_red_files(repo, td_prd_txt, git_out(repo, "rev-parse", "HEAD"))
            check_clean_except(repo, authorized_dirs, v4cfg, extra_files=extra_red)

        orch_fam = args.orchestrator_family
        imp_spec = args.implementer or cfg.get("default_implementer_mode", "self")
        if imp_spec == "self":
            imp_mode, imp_fam = "self", orch_fam
        elif imp_spec.startswith("delegate:"):
            imp_mode, imp_fam = "delegate", imp_spec.split(":", 1)[1].strip()
        else:
            halt("INVALID_IMPLEMENTER_SPEC", spec=imp_spec)

        allow_sf_cli = bool(args.allow_same_family_model)
        rev_overrides = any(str(sp).split("=", 1)[0].strip().startswith("reviewer_") for sp in [*(args.override_target or []), *(args.override_source or [])])
        cli_pinned_rev = bool(args.reviewers or rev_overrides)
        min_rev = 2 if (not v4cfg or risk == "high") else 1
        rev_fams = [x.strip() for x in args.reviewers.split(",") if x.strip()] if args.reviewers else list(cfg["review_order_by_author_family"].get(imp_fam, []))
        if len(rev_fams) < min_rev:
            halt("NEED_TWO_HETEROGENEOUS_REVIEWERS", reviewers=rev_fams)

        start_needs_p2 = (
            compute_needs_p2(repo, task_dir, risk, cfg["review_policy"], v4cfg, args.sensitive_scope)[0]
            if not is_goal_mode else False
        )
        if not is_goal_mode and v4cfg and user_request["status"] != "given" and (risk == "high" or start_needs_p2):
            halt("GOAL_REQUIRED", detail="high risk or a P2 plan review needs a clarified, unambiguous goal specification (translated from user intent, never raw chat words): `start --goal \"<clarified goal>\"` (or `--goal -` for stdin)")
        roles = {
            "orchestrator": make_slot(orch_fam, cfg, "orchestrator"),
            "implementer": make_slot(imp_fam, cfg, "implementer", use_high=(risk == "high")),
        }
        # Apply non-reviewer overrides first so author models reflect any --override-target on orchestrator/implementer before roster probing.
        non_rev_t = [sp for sp in (args.override_target or []) if not sp.split("=", 1)[0].strip().startswith("reviewer_")]
        non_rev_s = [sp for sp in (args.override_source or []) if not sp.split("=", 1)[0].strip().startswith("reviewer_")]
        if non_rev_t or non_rev_s:
            apply_overrides(roles, non_rev_t, non_rev_s, cfg)
        plan_authors = [args.planner_family] if args.planner_family else list(dict.fromkeys([orch_fam, roles["orchestrator"]["family"]]))
        roster_meta_init: dict[str, Any] | None = None
        if v4cfg and not cli_pinned_rev:
            sel_pairs, roster_meta_init = select_task_roster(
                cfg, roles["implementer"]["family"], risk, roles, imp_mode, plan_authors, allow_same_family_cli=allow_sf_cli,
            )
            rev_names = [f"reviewer_{i}" for i in range(1, len(sel_pairs) + 1)]
            for sname, (rfam, is_sf) in zip(rev_names, sel_pairs):
                roles[sname] = make_slot(rfam, cfg, sname, use_high=(risk == "high"))
                roles[sname]["same_family_distinct_model"] = bool(is_sf)
        else:
            rev_names = [f"reviewer_{i}" for i in range(1, len(rev_fams) + 1)]
            for sname, rfam in zip(rev_names, rev_fams):
                roles[sname] = make_slot(rfam, cfg, sname, use_high=(risk == "high"))
            rev_t = [sp for sp in (args.override_target or []) if sp.split("=", 1)[0].strip().startswith("reviewer_")]
            rev_s = [sp for sp in (args.override_source or []) if sp.split("=", 1)[0].strip().startswith("reviewer_")]
            if rev_t or rev_s:
                apply_overrides(roles, rev_t, rev_s, cfg)
            if v4cfg:
                roster_meta_init = {"mode": "cli_explicit", "selected": [f"{roles[s]['family']}:{roles[s]['target']['model']}" for s in rev_names]}

        code_authors = [roles["implementer"]["family"]]
        plan_authors = [args.planner_family] if args.planner_family else list(dict.fromkeys([orch_fam, roles["orchestrator"]["family"]]))
        code_amods = build_code_author_models(roles, imp_mode, code_authors) if v4cfg else None
        if allow_sf_cli and v4cfg:
            for s in rev_names:
                if roles[s]["family"] in set(code_authors) | set(plan_authors):
                    roles[s]["same_family_distinct_model"] = True
        if errs := check_heterogeneity(code_authors, {s: roles[s] for s in rev_names},
                                       author_models=code_amods, risk=risk, allow_same_family=(allow_sf_cli and v4cfg)):
            halt("HETEROGENEITY_VIOLATION", errors=errs)
        if args.sensitive_scope and schema < 4:
            halt("SENSITIVE_SCOPE_REQUIRES_V4_CONFIG")

        ts = now_utc().strftime("%Y%m%dT%H%M%SZ")
        seed = user_request["sha256"] if is_goal_mode else task_dir
        run_id = f"dl-{ts}-{hashlib.sha1(f'{ts}:{seed}:{os.getpid()}'.encode()).hexdigest()[:6]}"
        wall_s = int(cfg["budget"].get("max_wall_time_seconds", 28800))
        rpol = {**cfg["review_policy"], "max_code_review_rounds": min(MAX_ROUNDS_HARD_CAP, max(1, int(cfg["review_policy"].get("max_code_review_rounds", MAX_ROUNDS_HARD_CAP))))}
        if rpol.get("normal_max_code_review_rounds") is not None:
            rpol["normal_max_code_review_rounds"] = min(rpol["max_code_review_rounds"], max(1, int(rpol["normal_max_code_review_rounds"])))
        rpol.setdefault("max_dispute_rechecks", 2)
        cdir, gdir, top = layout(repo)
        if is_goal_mode:
            task_dir = f"{VIEW_REL}/{run_id}/t1/contract"
            assert_view_ready(repo)
            goal_prd = safe_view_path(repo, run_id, "t1", "contract", "prd.md")
            atomic_write(goal_prd, goal_prd_text or "")
        lease_written = False
        try:
            task_obj = init_task_state(
                repo, "t1", task_dir, risk, {"review_policy": rpol, "implementer_mode": imp_mode}, plan_authors, rev_names, roles,
                schema >= 4, args.sensitive_scope, run_id=run_id, user_request=user_request,
            )
            if v4cfg and roster_meta_init is not None:
                task_obj["roster_selection"] = roster_meta_init
            state: dict[str, Any] = {
                "schema_version": schema, "layout": "native" if v4cfg else "legacy",
                "run_id": run_id, "status": "active", "owner_thread_id": args.owner_thread,
                "branch": branch, "head_sha": git_out(repo, "rev-parse", "HEAD"), "created_at": iso_now(), "updated_at": iso_now(),
                "deadline_at": (now_utc() + dt.timedelta(seconds=wall_s)).astimezone().isoformat(timespec="seconds"),
                "implementer_mode": imp_mode, "plan_author_families": plan_authors, "code_author_families": code_authors,
                "reviewer_names": rev_names, "roles": roles, "quota_policy": cfg["quota_policy"],
                "review_policy": rpol, "sensitive_globs": cfg["sensitive_globs"],
                "allow_same_family_model": bool(allow_sf_cli and v4cfg),
                "cli_pinned_reviewers": cli_pinned_rev,
                "budget": {"max_tasks_per_run": args.max_tasks if args.max_tasks is not None else int(cfg["budget"].get("max_tasks_per_run", 1)), "max_wall_time_seconds": wall_s},
                "authorized_task_dirs": authorized_dirs, "queue": queue, "task_seq": 1, "tasks_completed": 0, "completed_tasks": [],
                "pause": {"active": False, "generation": 0, "last_slot_resets": {}},
                "stats": {"slots": {}, "task_rounds": [], "quota_sleeps": 0, "sleep_total_s": 0.0}, "stats_written": False,
                "pending_stats": [],
                "task": task_obj,
                "user_request": user_request,  # run-level, frozen: queue tasks and split children share it; v3 only records it
            }
            if v4cfg:
                state["policy_rev"] = POLICY_REV
                state["config_snapshot"] = cfg
                state["repo"] = {"common_dir": str(cdir), "git_dir": str(gdir), "toplevel": str(top)}
                freeze_or_halt(repo, state)  # before any state or lease exists
            # I4: publish LOCAL lease BEFORE SHARED active state inside SharedLock so `--orphan` never observes an unleased live run.
            lock_ctx = SharedLock(repo) if v4cfg else None
            if lock_ctx is not None:
                lock_ctx.__enter__()
            try:
                atomic_json(active_lease_path(repo), {"run_id": run_id, "owner_thread_id": args.owner_thread, "acquired_at": iso_now()})
                lease_written = True
                if v4cfg and isinstance(roster_meta_init, dict) and roster_meta_init.get("mode") == "degraded":
                    log_event(repo, state, "roster_degraded", **roster_meta_init)
                log_event(repo, state, "task_start", task_ref=task_ref(task_obj), schema_version=schema)
                save_state(repo, state)
            finally:
                if lock_ctx is not None:
                    lock_ctx.__exit__(None, None, None)
        except BaseException:
            if lease_written:
                try:
                    active_lease_path(repo).unlink()
                except FileNotFoundError:
                    pass
            safe_remove_rt_run(repo, run_id, is_legacy=not v4cfg)
            if v4cfg:
                safe_remove_view_run(repo, run_id)
            raise
        payload, code = route(repo, state)
        if v4cfg and not (state["task"].get("manifest_meta") or {}).get("present"):
            payload = {**payload, "warnings": [*(payload.get("warnings") or []),
                                               "No .devloop/manifest.json at base_sha (gate=0/0): repo test/lint suite will not run automatically unless configured or passed via --check / acceptance."]}
        emit(payload, code)

def cmd_next(args: argparse.Namespace) -> None:
    repo = git_root()
    if args.peek:
        state = load_state(repo, args.run, allow_old_rev=True)
        payload, code = route(repo, state, peek=True)
        if is_native_layout(state) and isinstance(state.get("repo"), dict) and state["repo"].get("git_dir") != str(layout(repo)[1]):
            payload = {**payload, "foreign_worktree": True, "owner_toplevel": state["repo"].get("toplevel")}
        emit(payload, code)
    with RepoLock(repo):
        assert_lease(repo, args.run)
        emit(*route(repo, load_state(repo, args.run)))

def reverify_finish_legacy_probe(repo: Path, state: dict[str, Any], args: argparse.Namespace) -> NoReturn:
    """Re-verify the pinned candidate under PROBE_SCHEMA_REV during an interrupted finish stage (`commit`/`archive`/`journal`)."""
    task = state["task"]
    fin = task["finish"]
    wsha = find_finish_work_sha(repo, state)
    if not finish_reverify_kind(repo, state, wsha):
        halt("FINISH_ALREADY_IN_PROGRESS")
    if args.check or args.attest or args.no_checks_reason:
        halt("FINISH_REVERIFY_NO_CONTRACT_EDITS", detail="Legacy finish re-verification runs the pinned required checks unchanged.")
    if git_out(repo, "rev-parse", "--abbrev-ref", "HEAD") != state["branch"]:
        halt("BRANCH_CHANGED")
    new_authors = list(dict.fromkeys(state["code_author_families"] + [args.actor_family]))
    amods_rv = build_code_author_models(state["roles"], state.get("implementer_mode", "self"), new_authors) if is_v4(state) else None
    if errs := check_heterogeneity(new_authors, {s: state["roles"][s] for s in state["reviewer_names"]},
                                   author_models=amods_rv, risk=task["risk"], allow_same_family=bool(state.get("allow_same_family_model"))):
        halt("HETEROGENEITY_VIOLATION", errors=errs)
    cand = task["candidate_tree"]
    acc = task.get("acceptance") or {}
    verify_excl = auth_dirs(state)
    act_verify, verr = compute_active_verify(repo, task, cand, verify_excl)
    if act_verify is None:
        halt("DIFF_FAILED", detail=verr)
    task["active_verify"] = act_verify
    required = required_checks(task)
    if conflicts := pending_check_conflicts(repo, state, required, acc):
        halt("PENDING_QUEUE_CHECK_CONFLICT", conflicts=conflicts)
    pdirs = pending_dirs(state)
    watched_before = collect_watched_harness(repo, task, pdirs)
    pend_before = collect_pending_files(repo, pdirs) if not wsha else {}
    task["attempt"] = n = int(task.get("attempt") or 0) + 1
    adir = rt_dir(repo) / state["run_id"] / task["task_uid"] / "attempts" / f"a{n}"
    prev_v = task.get("verification") or {}
    base_v = {
        "attempt": n, "tree": cand, "contract_digest": contract_digest(task),
        "attestations": list(prev_v.get("attestations") or []),
        "no_checks_reason": prev_v.get("no_checks_reason"),
        "dir": str(adir),
        "verify_excluded": verify_excl,
        "watched_repo": sorted(watched_before[1]), "watched_ext": sorted(watched_before[2]),
    }
    task_dir = task["task_dir"]
    is_trellis = finish_mode(task) == "trellis"
    archived = bool(is_trellis and wsha and not (repo / task_dir).exists())
    arch_rel: str | None = None
    if archived:
        apaths = fin.get("archive_paths") or []
        if len(apaths) >= 2 and isinstance(apaths[1], str) and (repo / apaths[1]).is_dir():
            arch_rel = apaths[1]
        else:
            matches = sorted((repo / ".trellis" / "tasks" / "archive").glob(f"*/{Path(task_dir).name}"))
            if len(matches) != 1:
                halt("ARCHIVE_VERIFICATION_FAILED", task_dir=task_dir, matches=len(matches))
            arch_rel = str(matches[0].relative_to(repo)).replace("\\", "/")

    if not wsha:
        if git_out(repo, "rev-parse", "HEAD") != task["base_sha"]:
            halt("TAMPERED_WORKTREE", EXIT_TAMPERED, detail=f"HEAD != base_sha {task['base_sha']} before work commit")
        if has_staged_changes(repo, task["base_sha"]):
            idx_tree = git_out(repo, "write-tree")
            excl = snap_excludes(state)
            wt_matches_idx = run_cmd(["git", "diff", "--quiet", "--", ".", *excl], cwd=repo).returncode == 0
            no_untracked = not git_out(repo, "ls-files", "--others", "--exclude-standard", "--", ".", *excl)
            if idx_tree == cand and wt_matches_idx and no_untracked:
                run_cmd(["git", "reset", "-q", "--mixed", "HEAD"], cwd=repo)
            else:
                halt("TAMPERED_WORKTREE", EXIT_TAMPERED, detail="Real git index has staged changes that do not match candidate_tree.")
        p_reason, p_detail, p_extra = inspect_pending_queue(repo, task["base_sha"], pdirs)
        if p_reason:
            halt(p_reason, detail=p_detail, **p_extra)
        cur_tree, err = snap_tree(repo, state)
        if err or cur_tree != cand:
            halt("TAMPERED_WORKTREE", EXIT_TAMPERED, detail=err or f"tree {cur_tree} != {cand}")
        fin["legacy_probe_reverify"] = True
        task["verification"] = {**base_v, "status": "in_progress", "checks": []}
        save_state(repo, state)
        results, problem = run_checks(repo, state, required, adir, cand, "candidate", acc.get("files"), watched=watched_before)
        if post_conflicts := pending_check_conflicts(repo, state, required, acc, results):
            task["verification"] = {**base_v, "status": "failed", "reason": "PENDING_QUEUE_CHECK_CONFLICT", "checks": results}
            save_state(repo, state)
            halt("PENDING_QUEUE_CHECK_CONFLICT", conflicts=post_conflicts)
        new_hsnap = harness_snapshot_files(repo, acc, results)
        new_ign = ignored_python_files(repo)
        new_har = harness_state(repo, state, cand, results)
    else:
        fin["legacy_probe_reverify"] = True
        task["verification"] = {**base_v, "status": "in_progress", "checks": []}
        save_state(repo, state)
        raw_ign = ignored_python_files(repo)
        mapped_ign = {(task_dir + p[len(arch_rel):]) if (archived and arch_rel and is_under_any(p, [arch_rel])) else p: s for p, s in raw_ign.items()}
        with tempfile.TemporaryDirectory(prefix="dev-loop-reverify-") as rtmp:
            wt = Path(rtmp) / "wt"
            add_r = run_cmd(["git", "worktree", "add", "--detach", str(wt), wsha], cwd=repo)
            if add_r.returncode != 0:
                task["verification"] = {**base_v, "status": "failed", "reason": "REVERIFY_WORKTREE_FAILED", "checks": []}
                save_state(repo, state)
                halt("REVERIFY_WORKTREE_FAILED", stderr=add_r.stderr.strip(), stdout=add_r.stdout.strip())
            try:
                # Mirror repo-level git-ignored harness files and preserve exact CRLF endings of task_dir files on disk.
                for src_rel in sorted(raw_ign):
                    dst_rel = (task_dir + src_rel[len(arch_rel):]) if (archived and arch_rel and is_under_any(src_rel, [arch_rel])) else src_rel
                    src_p, dst_p = repo / src_rel, wt / dst_rel
                    if src_p.is_file() and not dst_p.exists():
                        dst_p.parent.mkdir(parents=True, exist_ok=True)
                        dst_p.write_bytes(src_p.read_bytes())
                if contract_mode(task) != "dir":
                    src_td = repo / task_dir
                    if src_td.is_dir():
                        for sp in sorted(src_td.rglob("*")):
                            if sp.is_file() and not sp.is_symlink():
                                dp = wt / task_dir / sp.relative_to(src_td)
                                dp.parent.mkdir(parents=True, exist_ok=True)
                                dp.write_bytes(sp.read_bytes())
                    for af in sorted((acc.get("files") or {}).keys()):
                        if af.startswith(VIEW_REL + "/"):
                            sp, dp = repo / af, wt / af
                            if sp.is_file() and not sp.is_symlink() and not dp.exists():
                                dp.parent.mkdir(parents=True, exist_ok=True)
                                dp.write_bytes(sp.read_bytes())
                wt_td = wt / task_dir
                disk_td = (repo / arch_rel) if (archived and arch_rel) else (repo / task_dir)
                if wt_td.is_dir() and disk_td.is_dir():
                    for dp in sorted(wt_td.rglob("*")):
                        if not dp.is_file() or dp.is_symlink():
                            continue
                        sp = disk_td / dp.relative_to(wt_td)
                        if sp.is_file():
                            sb, db = sp.read_bytes(), dp.read_bytes()
                            if sb != db and sb.replace(b"\r\n", b"\n") == db.replace(b"\r\n", b"\n"):
                                dp.write_bytes(sb)
                for p_rel in sorted(watched_before[1]):
                    if not is_under_any(p_rel, [task_dir]):
                        sp, dp = repo / p_rel, wt / p_rel
                        if sp.is_file() and dp.is_file() and not dp.is_symlink():
                            sb, db = sp.read_bytes(), dp.read_bytes()
                            if sb != db and sb.replace(b"\r\n", b"\n") == db.replace(b"\r\n", b"\n"):
                                dp.write_bytes(sb)
                wt_watched = (
                    ignored_python_files(wt),
                    {p: file_sha(wt / p) for p in sorted(watched_before[1])},
                    dict(watched_before[2]),
                )
                results, problem = run_checks(wt, state, required, adir, cand, "candidate", acc.get("files"),
                                              watched=wt_watched, expect_head=wsha, origin_repo=repo)
                if post_conflicts := pending_check_conflicts(wt, state, required, acc, results):
                    task["verification"] = {**base_v, "status": "failed", "reason": "PENDING_QUEUE_CHECK_CONFLICT", "checks": results}
                    save_state(repo, state)
                    halt("PENDING_QUEUE_CHECK_CONFLICT", conflicts=post_conflicts)
                new_hsnap = harness_snapshot_files(wt, acc, results)
                new_ign = mapped_ign
                new_har = harness_state(wt, state, cand, results)
            finally:
                run_cmd(["git", "worktree", "remove", "--force", str(wt)], cwd=repo)

    failed = [r for r in results if not check_passed(r)]
    if problem or failed:
        outs = {r["outcome"] for r in failed}
        reason = (problem or {}).get("reason") or (
            "ACCEPTANCE_EXEC_ERROR" if "exec_error" in outs
            else "ACCEPTANCE_STILL_RED" if "red" in outs
            else "VERIFY_ARTIFACTS_MISSING" if "missing_artifact" in outs
            else "CHECKS_FAILED"
        )
        task["verification"] = {**base_v, "status": "failed", "reason": reason, "checks": results}
        save_state(repo, state)
        emit({"status": "OK", "action": "FIX_CHECKS", **(problem or {}), "reason": reason, "attempt": n, "dir": str(adir),
              "checks": [{k: r.get(k) for k in ("cmd", "sources", "rc", "outcome", "per_node", "missing_artifacts", "log")} for r in results],
              "missing": [r["cmd"] for r in failed] + [r["cmd"] for r in required[len(results):]], "resume_stage": fin["stage"]})
    pend_inputs = (
        {"count": len(pend_before), "digest": sha256_hex(json.dumps(sorted(pend_before.items())).encode())[:12], "files": pend_before}
        if pend_before else None
    )
    task["verification"] = {**base_v, "status": "passed", "checks": results,
                            "harness_snapshot": new_hsnap, "ignored_files": new_ign,
                            **({"pending_inputs": pend_inputs} if pend_inputs else {})}
    backfill_harness_item_approvals(task)
    task["harness"] = new_har
    fin.pop("legacy_probe_reverify", None)
    state["code_author_families"] = new_authors
    save_state(repo, state)
    emit(*route(repo, state))


def cmd_snapshot(args: argparse.Namespace) -> None:
    repo = git_root()
    with RepoLock(repo):
        assert_lease(repo, args.run)
        state = load_state(repo, args.run)
        task = state["task"]
        if state["pause"].get("active"):
            halt("RUN_IS_PAUSED")
        if stop := work_deadline_halt(state):
            emit(*stop)
        legacy_hook_recovery = task["finish"]["stage"] == "hook_modified_tree"
        auto_hook_recovery = rev2(state) and bool(task.get("hook_recovery_tree")) and task.get("hook_recovery_tree") == task.get("candidate_tree")
        hook_recovery = legacy_hook_recovery or auto_hook_recovery
        if legacy_hook_recovery:
            if git_out(repo, "rev-parse", "HEAD") != task["base_sha"]:
                halt("HOOK_MODIFIED_TREE_NOT_RESET", base_sha=task["base_sha"], recovery=f"Run `git reset --mixed {task['base_sha']}` before re-snapshotting.")
            task["finish"] = {"stage": None, "title": None, "summary": None, "branch": None, "work_sha": None, "idempotency_key": None}
        elif auto_hook_recovery:
            if git_out(repo, "rev-parse", "HEAD") != task["base_sha"]:
                halt("HOOK_MODIFIED_TREE_NOT_RESET", base_sha=task["base_sha"], recovery=f"Run `git reset --mixed {task['base_sha']}` before re-snapshotting.")
        elif task["finish"]["stage"] in ("commit", "archive", "journal"):
            reverify_finish_legacy_probe(repo, state, args)
        elif task["finish"]["stage"] is not None:
            halt("FINISH_ALREADY_IN_PROGRESS")
        if task.get("terminal_state"):
            halt("TASK_TERMINAL", terminal_state=task["terminal_state"])
        if is_v4(state) and (cerrs := validate_contract_files(repo, task["task_dir"])):
            halt("INVALID_CONTRACT_FILE", task_dir=task["task_dir"], errors=cerrs)
        if is_v4(state) and not task["needs_p2"] and compute_needs_p2(repo, task["task_dir"], task["risk"], state["review_policy"], True, (task.get("sensitive_scope") or {}).get("cli"))[0]:
            halt("DESIGN_ADDED_REQUIRES_P2", recovery=(
                "design.md was added after start. Before the first snapshot: run `loop.py next` to run the P2 risk gate. "
                "After it: remove design.md, or `finish-run --abort` and restart so the plan is risk-gated."))
        if not task["candidate_tree"] and task.get("schema_halted"):
            halt("TIER2_SCHEMA_HALT", schema_halted=task["schema_halted"])
        if not task["candidate_tree"] and task["needs_p2"]:
            if (
                any(int(task["slots"][s]["p2_round"]) < 1 for s in task["p2_slots"])
                or any(j["mode"] in ("plan", "council") and j["status"] == "pending" for j in task["jobs"].values())
                or any(
                    is_live_p2_blocker(f) if is_v4(state) else (f["mode"] == "plan" and f["status"] in ("open", "disputed", "recheck_failed"))
                    for f in task["findings"]
                )
            ):
                halt("P2_PLAN_REVIEW_INCOMPLETE")
            if is_v4(state):
                cred, cur_fp = task.get("p2_credential"), state_plan_fp(repo, state)
                if not cred or cred["plan_fp"] != cur_fp or cred["base_sha"] != task["base_sha"]:
                    halt("P2_CREDENTIAL_INVALID", credential=cred, plan_fp=cur_fp, base_sha=task["base_sha"],
                         recovery="Plan contract changed after the P2 pass (or no pass was issued). Run `loop.py next` to re-enter P2.")
        elif is_v4(state) and (cred := task.get("p2_credential")) and cred["plan_fp"] != state_plan_fp(repo, state):
            # P4 reviewers never see task-dir docs, so a rework may not silently rewrite the reviewed contract.
            halt("PLAN_CONTRACT_CHANGED_AFTER_P2", credential=cred, plan_fp=state_plan_fp(repo, state),
                 recovery="Revert prd.md/design.md/check.jsonl to the P2-approved version; record doc follow-ups with `loop.py ledger add`.")
        if rev2(state) and contract_mode(task) != "dir" and not task.get("p2_credential") and (exp_fp := frozen_contract_fp(task)) and state_plan_fp(repo, state) != exp_fp:
            c_snap = rt_dir(repo) / state["run_id"] / task["task_uid"] / "contract"
            halt("CONTRACT_CHANGED_AFTER_FREEZE", expected=exp_fp, current=state_plan_fp(repo, state),
                 recovery=f"Off-tree contract docs changed after kickoff: restore them from {c_snap}, or `finish-run --abort` and restart.")
        gated = ("disputed", "recheck_failed", "council_pending", "ledger_reopened") if is_v4(state) else ("disputed", "recheck_failed")
        if blocking_disp := [f["id"] for f in task["findings"] if f["status"] in gated or (
                rev2(state) and f["status"] == "open" and f.get("needs_decision") == "council_split")]:
            halt("UNRESOLVED_DISPUTE_OR_TIER2_DECISION", findings=blocking_disp)
        if pend := [j["job_id"] for j in task["jobs"].values() if j["mode"] == "council" and j["status"] == "pending"]:
            halt("UNRESOLVED_DISPUTE_OR_TIER2_DECISION", pending_council_jobs=pend)
        if git_out(repo, "rev-parse", "--abbrev-ref", "HEAD") != state["branch"]:
            halt("BRANCH_CHANGED")

        new_authors = list(dict.fromkeys(state["code_author_families"] + [args.actor_family]))
        amods_sn = build_code_author_models(state["roles"], state.get("implementer_mode", "self"), new_authors) if is_v4(state) else None
        if errs := check_heterogeneity(new_authors, {s: state["roles"][s] for s in state["reviewer_names"]},
                                       author_models=amods_sn, risk=task["risk"], allow_same_family=bool(state.get("allow_same_family_model"))):
            halt("HETEROGENEITY_VIOLATION", errors=errs)

        p_reason, p_detail, p_extra = inspect_pending_queue(repo, task["base_sha"], pending_dirs(state))
        if p_reason:
            halt(p_reason, detail=p_detail, **p_extra)
        tree_before, err = snap_tree(repo, state)
        if err or not tree_before:
            halt("SNAPSHOT_FAILED", EXIT_TAMPERED, detail=err)
        base_tree = git_out(repo, "rev-parse", f"{task['base_sha']}^{{tree}}")
        if tree_before == base_tree:
            halt("EMPTY_SNAPSHOT")

        all_changed, derr = diff_files(repo, base_tree, tree_before)
        if all_changed is None:
            halt("DIFF_FAILED", detail=derr)
        auth = auth_dirs(state)
        unauth_tasks = [p for p in all_changed if any(p.startswith(r + "/") for r in policy.TASK_ROOTS) and not is_under_any(p, auth)]
        if unauth_tasks:
            halt("UNAUTHORIZED_TASK_DIR_MODIFIED", files=unauth_tasks, authorized=auth)

        prev_cand = task["candidate_tree"]
        free_rework = rev2(state) and prev_cand is not None and prev_cand == task.get("free_rework_from")
        advances = prev_cand is not None and tree_before != prev_cand and prev_cand in task["code_reviewed_trees"] and not free_rework
        max_r = max_rounds_for(state)
        if advances and task["round"] >= max_r and not hook_recovery:
            halt("MAX_ROUNDS_EXCEEDED", round=task["round"], max_rounds=max_r)

        new_cred, warnings = verify_snapshot_rev2(repo, state, args, tree_before) if rev2(state) else (None, [])
        changed = [p for p in all_changed if not is_under_any(p, auth)]
        new_har: dict[str, Any] | None = None
        new_sup: dict[str, Any] | None = None
        new_sc: list[dict[str, Any]] = []
        if rev2(state) and new_cred is not None:
            new_har = harness_state(repo, state, tree_before, new_cred["checks"])
            new_sup, new_sc = scan_suppressions(repo, state, tree_before, product_diff=sorted(changed))
            unapproved_har_items = unapproved_harness_items(new_har, task["approvals"])
            unapproved_har = bool(unapproved_har_items)
            unapproved_sup = bool(new_sup.get("digest")) and f"suppress:{new_sup['digest']}" not in task["approvals"]
            if (unapproved_har or unapproved_sup) and not args.request_approval and not hook_recovery:
                task["verification"] = {**new_cred, "status": "failed", "reason": "UNAPPROVED_SUPPRESSION_OR_HARNESS"}
                save_state(repo, state)
                emit({
                    "status": "OK", "action": "FIX_CHECKS", "reason": "UNAPPROVED_SUPPRESSION_OR_HARNESS",
                    "attempt": new_cred["attempt"], "dir": new_cred["dir"],
                    **({"harness": {**new_har, "unapproved": [it["path"] for it in unapproved_har_items]}} if unapproved_har else {}),
                    **({"suppression": new_sup} if unapproved_sup else {}),
                    "warnings": warnings,
                    "message": (
                        "Unapproved lint/test harness drift or suppression/excuse/silent-except markers detected. "
                        "Remove them and re-run `loop.py snapshot`, or pass `--request-approval` if a human exception is genuinely needed."
                    ),
                })
        checks = list(dict.fromkeys(task["registered_checks"] + (args.check or [])))
        attests = list(args.attest or [])
        if not rev2(state) and not checks and not attests and not args.no_checks_reason:
            emit({"status": "OK", "action": "FIX_CHECKS", "reason": "MISSING_VERIFICATION_EVIDENCE", "message": "Pass --check, --attest, or --no-checks-reason."})

        results, chunks, failed = [], [], False
        log_p = rt_dir(repo) / state["run_id"] / task["task_uid"] / f"checks-r{task['round'] + (1 if advances or prev_cand is None else 0)}.log"
        for cmd in checks if not rev2(state) else []:
            t0 = time.monotonic()
            try:
                r = run_cmd(["sh", "-c", cmd], cwd=repo, timeout=CHECK_TIMEOUT_S)
                rc, out, er = r.returncode, r.stdout, r.stderr
            except subprocess.TimeoutExpired:
                rc, out, er = 124, "", f"Timed out after {CHECK_TIMEOUT_S}s"
            dur = round(time.monotonic() - t0, 2)
            results.append({"cmd": cmd, "exit_code": rc, "duration_s": dur})
            chunks.append(f"$ {cmd} (rc={rc}, {dur}s)\n{out}\n{er}\n")
            if rc != 0:
                failed = True
                continue
            if git_out(repo, "rev-parse", "--abbrev-ref", "HEAD") != state["branch"]:
                atomic_write(log_p, "\n---\n".join(chunks))
                emit({"status": "OK", "action": "FIX_CHECKS", "reason": "CHECK_MUTATED_WORKTREE", "cmd": cmd, "detail": "Branch changed during check", "log_path": str(log_p)})
            tree_mid, err_mid = snap_tree(repo, state)
            if err_mid or tree_mid != tree_before:
                atomic_write(log_p, "\n---\n".join(chunks))
                mutated = (diff_files(repo, tree_before, tree_mid)[0] or ["<diff unavailable>"]) if tree_mid else []
                emit({"status": "OK", "action": "FIX_CHECKS", "reason": "CHECK_MUTATED_WORKTREE", "cmd": cmd, "mutated_files": mutated, "detail": err_mid, "log_path": str(log_p)})

        if chunks:
            atomic_write(log_p, "\n---\n".join(chunks))
        if failed:
            emit({"status": "OK", "action": "FIX_CHECKS", "checks": results, "log_path": str(log_p)})

        state["code_author_families"] = new_authors
        if not rev2(state):
            task["registered_checks"] = checks
        task["schema_halted"] = None
        if prev_cand is None:
            task["round"] = 1
        elif tree_before != prev_cand:
            if advances:
                task["round"] = min(max_r, task["round"] + 1)
            else:
                run_cmd(["git", "update-ref", "-d", f"refs/dev-loop/{sanitize_seg(state['run_id'])}/{sanitize_seg(task['task_uid'])}/{prev_cand[:12]}"], cwd=repo)
            for j in task["jobs"].values():
                if j["mode"] == "code" and j["status"] == "pending":
                    j["status"] = "stale"
            for st in task["slots"].values():
                st["active_job_id"] = None

        task["candidate_tree"] = tree_before
        if rev2(state):
            task["free_rework_from"] = None
            task["hook_recovery_tree"] = None
        pin_tree_ref(repo, state["run_id"], task["task_uid"], tree_before)
        if rev2(state):  # protected paths (base manifest + `protect`) match the full candidate diff with no pre-authorization
            task["sensitive_hits"] = sorted(set(match_globs(changed, state["sensitive_globs"])) | set(match_globs(all_changed, protected_globs(task))))
            task["rule_or_test_hits"] = policy.rule_test_hits(changed)
            _, soft_hits, _ = split_sensitive_hits(repo, state)
            task["sensitive_audit_notice"] = soft_hits
            cur_p4 = list(task.get("p4_slots") or state["reviewer_names"])
            if task["risk"] != "high" and len(cur_p4) < len(state["reviewer_names"]) and len(cur_p4) < 2:
                threshold = int(state["review_policy"].get("regression_recheck_line_threshold", 120))
                line_delta, delta_err = diff_line_delta(repo, base_tree, tree_before, auth)
                esc_reasons: list[str] = []
                if task["sensitive_hits"]:
                    esc_reasons.append(f"sensitive_hits:{task['sensitive_hits'][:5]}")
                if task["rule_or_test_hits"]:
                    esc_reasons.append(f"rule_or_test_hits:{task['rule_or_test_hits'][:5]}")
                if delta_err or (line_delta is not None and line_delta > threshold):
                    esc_reasons.append(f"lines_changed:{line_delta}>{threshold}" if not delta_err else f"diff_failed:{delta_err}")
                if esc_reasons:
                    new_p4 = list(state["reviewer_names"][:2])
                    task["p4_slots"] = new_p4
                    log_event(repo, state, "p4_escalated_second_reviewer", reasons=esc_reasons, p4_slots=new_p4, line_delta=line_delta)
        else:
            task["sensitive_hits"] = match_globs(changed, state["sensitive_globs"])
            task["rule_or_test_hits"] = match_globs(changed, RULE_TEST_GLOBS)
        if is_v4(state):
            task["product_diff"] = sorted(changed)
            log_event(repo, state, "snapshot", candidate_tree=tree_before, round=task["round"], files=len(changed))
        if new_cred is not None:
            task["verification"] = new_cred
            backfill_harness_item_approvals(task)
            task["harness"] = new_har if new_har is not None else harness_state(repo, state, tree_before, new_cred["checks"])
            if new_sup is not None:
                task["suppression"], task["shortcuts"] = new_sup, new_sc
            else:
                task["suppression"], task["shortcuts"] = scan_suppressions(repo, state, tree_before)
        else:
            task["verification"] = {
                "tree": tree_before, "checks": results, "attestations": attests,
                "no_checks_reason": args.no_checks_reason, "log_path": str(log_p) if chunks else None,
            }
        save_state(repo, state)
        payload, code = route(repo, state)
        emit({**payload, "warnings": [*payload.get("warnings", []), *warnings]} if warnings else payload, code)

def verify_tamper(repo: Path, state: dict[str, Any], job: dict[str, Any]) -> str | None:
    task = state["task"]
    if git_out(repo, "rev-parse", "--abbrev-ref", "HEAD") != state["branch"]:
        return "Branch changed during review"
    if git_out(repo, "rev-parse", "HEAD") != task["base_sha"]:
        return "HEAD moved during review"
    if is_v4(state) and (cerrs := validate_contract_files(repo, task["task_dir"], policy.P2_CONTRACT_DOCS)):
        return f"Invalid contract files during review: {cerrs}"
    if job["mode"] == "plan" or (job["mode"] == "council" and not task["candidate_tree"]):
        cur_fp = state_plan_fp(repo, state)
        if not matches_plan_fp(repo, task["task_dir"], job["fingerprint"], cur_fp):
            return "Plan files changed during P2 review"
        pre_files = ((task.get("acceptance_pre") or task.get("acceptance") or {}).get("files")) or {}
        prd_p, prd_err = safe_task_file(repo, task["task_dir"], "prd.md")
        prd_txt = prd_p.read_text(encoding="utf-8", errors="replace") if (prd_p is not None and not prd_err) else ""
        decl_red = declared_untracked_red_files(repo, prd_txt, task["base_sha"]) if rev2(state) else set()
        dirty = [
            p for p in list_dirty_paths(repo, is_v4(state))
            if not is_under_any(p, auth_dirs(state))
            and not (p in decl_red and p in pre_files and file_sha(repo / p) == pre_files[p])
        ]
        return f"Unexpected changes during P2: {dirty}" if (dirty or has_staged_changes(repo, task["base_sha"])) else None
    if rev2(state) and contract_mode(task) != "dir" and (exp_fp := frozen_contract_fp(task)) and state_plan_fp(repo, state) != exp_fp:
        return "Off-tree contract docs changed during review"
    tree, err = snap_tree(repo, state)
    return err or (None if tree == task["candidate_tree"] == job["fingerprint"] else f"Tree {tree} != {task['candidate_tree']}")

def cmd_ingest(args: argparse.Namespace) -> None:
    repo = git_root()
    with RepoLock(repo):
        assert_lease(repo, args.run)
        state = load_state(repo, args.run)
        if state["pause"].get("active"):
            halt("RUN_IS_PAUSED")
        task = state["task"]
        assert_not_terminal(task)
        reconcile_shared_meta(repo, state)
        shared_jdir = rt_dir(repo) / state["run_id"] / task["task_uid"] / "jobs"
        # Read reply bytes & mtime ONCE so parsed text, reply_sha256, and SHARED archive are guaranteed identical (B4).
        prepared: list[tuple[dict[str, Any], Path, bytes, float]] = []

        def locate_reply(j: dict[str, Any], explicit: str | None = None) -> Path | None:
            if explicit:
                p = Path(explicit)
                return p if p.is_file() else None
            if is_native_layout(state):
                rp = safe_view_path(repo, state["run_id"], task["task_uid"], "jobs", f"{j['job_id']}.reply.md")
            else:
                rp = Path(j["reply_path"])
            if rp.is_file() and not rp.is_symlink():
                return rp
            sp = shared_jdir / f"{j['job_id']}.reply.md"
            return sp if sp.is_file() and not sp.is_symlink() else None

        if args.job:
            job = task["jobs"].get(args.job)
            if not job or job["status"] != "pending":
                halt("STALE_OR_UNKNOWN_REVIEW_JOB", job_id=args.job)
            rp = locate_reply(job, args.file)
            if rp is None:
                halt("REPLY_FILE_MISSING", path=args.file or job["reply_path"])
            prepared.append((job, rp, rp.read_bytes(), rp.stat().st_mtime))
        else:
            pending = sorted((x for x in task["jobs"].values() if x["status"] == "pending"), key=lambda x: x["slot"])
            if not pending:
                halt("NO_PENDING_REVIEW_JOBS")
            for j in pending:
                rp = locate_reply(j)
                if rp is not None:
                    raw_b = rp.read_bytes()
                    if raw_b.decode("utf-8", errors="replace").strip():
                        prepared.append((j, rp, raw_b, rp.stat().st_mtime))
            if not prepared:
                emit(*route(repo, state, peek=True))

        for job, _, _, _ in prepared:
            if err := verify_tamper(repo, state, job):
                for j in task["jobs"].values():
                    if j["status"] == "pending":
                        j["status"] = "stale"
                for st in task["slots"].values():
                    st["active_job_id"] = None
                save_state(repo, state)
                emit({"status": "TAMPERED", "action": "TIER2_TAMPERED", "reason": "TAMPERED_WORKTREE", "detail": err}, EXIT_TAMPERED)

        ingested, rejected = [], []
        max_rej = int(state["review_policy"].get("max_hard_rejects", 2))
        for job, rp, raw_bytes, mtime in prepared:
            rsha = sha256_hex(raw_bytes)
            job["reply_sha256"] = rsha
            res, err = parse_and_apply_reply(repo, state, job, raw_bytes.decode("utf-8", errors="replace"), rp, reply_mtime=mtime)
            log_event(repo, state, "ingest", job_id=job["job_id"], reply_sha256=rsha, error=err,
                      verdict=(res or {}).get("verdict"), added=(res or {}).get("added_findings"))
            if err:
                job["status"] = "rejected"
                task["slots"][job["slot"]]["active_job_id"] = None
                slot_stat(state, job["slot"])["hard_rejects"] += 1
                rkey = f"{job['mode']}:{job['round']}:{job['fingerprint']}:{job['slot']}"
                task["hard_rejects"][rkey] = int(task["hard_rejects"].get(rkey, 0)) + 1
                rejected.append({"job_id": job["job_id"], "slot": job["slot"], "error": err, "rejects": task["hard_rejects"][rkey]})
            else:
                ingested.append(res)

        exceeded = [r for r in rejected if r["rejects"] >= max_rej]
        if exceeded:
            task["schema_halted"] = (task["schema_halted"] or []) + exceeded
        # Pre-check invariants before writing archives, then archive exact parsed bytes to SHARED BEFORE publishing state.
        if rev2(state) and (errs := kernel.check_invariants(task)):
            _EVENTS.clear()
            halt("KERNEL_INVARIANT_VIOLATED", violations=errs)
        for job, rp, raw_bytes, _ in prepared:
            dst = shared_jdir / f"{job['job_id']}.reply.md"
            if rp.resolve() != dst.resolve():
                atomic_write_bytes(dst, raw_bytes)
        save_state(repo, state)
        # Update SHARED meta for both ingested and rejected replies (with reply_sha256) after state is durable.
        for job, _, _, _ in prepared:
            mp = shared_jdir / f"{job['job_id']}.meta.json"
            if mp.is_file():
                meta_obj = json.loads(mp.read_text(encoding="utf-8"))
                meta_obj["status"] = job["status"]
                meta_obj["reply_sha256"] = job.get("reply_sha256")
                atomic_json(mp, meta_obj)
        if rejected:
            if exceeded:
                emit({"status": "HALT", "action": "TIER2_SCHEMA_HALT", "ingested": ingested, "rejected": rejected}, EXIT_HALT)
            nxt, ncode = route(repo, state)
            emit({"status": "SCHEMA_ERROR", "ingested": ingested, "rejected": rejected, "next": nxt}, EXIT_SCHEMA_ERR if ncode == EXIT_OK else ncode)
        nxt, code = route(repo, state)
        nxt["ingested"] = ingested
        emit(nxt, code)

def assert_no_pending_decision(state: dict[str, Any], f: dict[str, Any]) -> None:
    if rev2(state) and f.get("needs_decision"):
        halt("FINDING_NEEDS_DECISION", id=f["id"], needs_decision=f["needs_decision"],
             recovery=f"Resolve {f['id']} via `loop.py approve` on its decision card.")

def cmd_dispute(args: argparse.Namespace) -> None:
    repo = git_root()
    with RepoLock(repo):
        assert_lease(repo, args.run)
        state = load_state(repo, args.run)
        if state["pause"].get("active"):
            halt("RUN_IS_PAUSED")
        if not args.evidence.strip():
            halt("EMPTY_DISPUTE_EVIDENCE")
        task = state["task"]
        assert_not_terminal(task)
        if rev2(state) and (gd := gate_drift_decision(state)) is not None:
            halt("UNRESOLVED_DISPUTE_OR_TIER2_DECISION", gate=gd[0]["gate"])
        f = next((x for x in task["findings"] if x["id"] == args.id), None)
        if not f or f["status"] != "open":
            halt("FINDING_NOT_OPEN", id=args.id)
        assert_no_pending_decision(state, f)
        if rev2(state) and f.get("carry_to_p4") and not task["candidate_tree"]:
            halt("CARRIED_OBLIGATION_NEEDS_CANDIDATE", id=f["id"],
                 recovery="Implement the plan and run `loop.py snapshot` before disputing a carried P2 obligation.")
        if int(f.get("dispute_count", 0)) >= int(state["review_policy"].get("max_dispute_rechecks", 2)):
            halt("DISPUTE_RECHECK_LIMIT_REACHED", id=args.id)
        if rev2(state):
            if not (args.check or args.cite):
                halt("DISPUTE_NEEDS_CHECK_OR_CITE", id=args.id, detail="Prose alone is not dispute evidence: add --check <cmd> and/or --cite <path[:a[-b]]>.")
            if stop := work_deadline_halt(state):
                emit(*stop)
            f["dispute_proof"] = dispute_proof(repo, state, f, args)
        if is_v4(state) and council_enabled(state) and f["severity"] != "blocker" and not f.get("carry_to_p4") and not f.get("council_ran"):
            # v4: non-Blocker disputes go to the cross-model council, anchored to the current artifact.
            if stop := work_deadline_halt(state):
                emit(*stop)
            f.update({"dispute_evidence": args.evidence.strip(), "dispute_count": int(f.get("dispute_count", 0)) + 1})
            if not open_council(repo, state, [f["id"]], "dispute"):
                save_state(repo, state)
                emit(*route(repo, state))
            f["dispute_count"] -= 1  # council unavailable: fall back to the original-reviewer recheck
        if is_v4(state) and f["mode"] == "plan" and not task["candidate_tree"]:
            f["reviewed_fp"] = state_plan_fp(repo, state)  # recheck the current plan, no "unchanged plan" deadlock
        elif f["mode"] == "plan" and not task["candidate_tree"]:
            exp_fp = f.get("reviewed_fp") or task.get("p2_reviewed_fp")
            if exp_fp and not matches_plan_fp(repo, task["task_dir"], exp_fp, compute_plan_fp(repo, task["task_dir"])):
                halt("PLAN_CHANGED_SINCE_P2_REVIEW", id=args.id)
        if stop := work_deadline_halt(state):
            emit(*stop)
        f.update({"status": "disputed", "dispute_evidence": args.evidence.strip(), "dispute_count": int(f.get("dispute_count", 0)) + 1})
        save_state(repo, state)
        emit(*route(repo, state))

def dispute_proof(repo: Path, state: dict[str, Any], f: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    """Engine-verified dispute evidence: commands run on the pinned candidate, and quoted file excerpts."""
    task = state["task"]
    cand = task.get("candidate_tree")
    checks: list[dict[str, Any]] = []
    if args.check:
        if not cand:
            halt("DISPUTE_CHECK_NEEDS_CANDIDATE", id=f["id"])
        p_reason, p_detail, p_extra = inspect_pending_queue(repo, task["base_sha"], pending_dirs(state))
        if p_reason:
            halt(p_reason, detail=p_detail, **p_extra)
        items = [{"cmd": c, "kind": "sh", "sources": [f"dispute:{f['id']}"]} for c in dict.fromkeys(args.check)]
        if conflicts := pending_check_conflicts(repo, state, items):
            halt("PENDING_QUEUE_CHECK_CONFLICT", conflicts=conflicts)
        tree, err = snap_tree(repo, state)
        if err or tree != cand:
            halt("DISPUTE_WORKTREE_NOT_CANDIDATE", id=f["id"], detail=err or f"tree {tree} != candidate {cand}")
        was_valid = credential_ok(task, repo)  # judged before anything below can touch the registered checks
        pend_now = collect_pending_files(repo, pending_dirs(state))
        prev_pend = ((task.get("verification") or {}).get("pending_inputs") or {}).get("files") or {}
        task["attempt"] = n = int(task.get("attempt") or 0) + 1
        save_state(repo, state)  # the attempt dir is claimed on disk first: never reused, even after a crash
        adir = rt_dir(repo) / state["run_id"] / task["task_uid"] / "attempts" / f"a{n}"
        results, problem = run_checks(repo, state, items, adir, cand, "candidate")
        if problem:  # a check rewrote the candidate or dynamic/ignored/external harness: void the credential immediately
            task["verification"] = {**(task.get("verification") or {}), "status": "failed", "reason": "CHECK_MUTATED_WORKTREE"}
            save_state(repo, state)
            halt(problem["reason"], EXIT_TAMPERED, **{k: v for k, v in problem.items() if k != "reason"}, dir=str(adir))
        if bad := [r for r in results if r["outcome"] != "pass"]:  # no dispute_count, no council budget, not registered
            halt("DISPUTE_CHECK_FAILED", id=f["id"], checks=[{k: r[k] for k in ("cmd", "rc", "log")} for r in bad])
        for r in results:
            srcs = task.setdefault("check_sources", {}).setdefault(r["cmd"], [])
            if f"dispute:{f['id']}" not in srcs:
                srcs.append(f"dispute:{f['id']}")
            checks.append({"cmd": r["cmd"], "rc": r["rc"], "log": r["log"], "tree_before": cand, "tree_after": cand})
        task["registered_checks"] = check_cmds(task)
        # A4: only extend existing credential in place when pending queue inputs also match the credential's recorded digest.
        if was_valid and pend_now == prev_pend and not credential_drifted_files(repo, task):
            task["verification"]["checks"] = [*task["verification"]["checks"], *results]
        elif was_valid and pend_now != prev_pend:
            # Invalidate the old credential explicitly so an already-registered dispute check cannot leave stale pending_inputs passing.
            task["verification"] = {**(task.get("verification") or {}), "status": "stale", "reason": "PENDING_QUEUE_INPUTS_CHANGED"}
    cites = []
    for raw in args.cite or []:
        m = re.match(r"^(.*?)(?::(\d+)(?:-(\d+))?)?$", raw.strip())
        path, a, b = policy.norm_path(m.group(1)), m.group(2), m.group(3)
        if cand:
            revs = [(cand, "candidate"), (task["base_sha"], "base")]
            text = next(((git_text(repo, rv, path), kind, rv) for rv, kind in revs if git_has(repo, rv, path)), None)
            if text is None and contract_mode(task) != "dir":
                plan_p = policy.resolve_plan_path(path, task["task_dir"])
                exp_fp, cur_fp = frozen_contract_fp(task), state_plan_fp(repo, state)
                if policy.classify_plan_artifact(plan_p, task["task_dir"]) == "contract":
                    disk, derr = safe_task_file(repo, task["task_dir"], Path(plan_p).name)
                    if derr:
                        halt("INVALID_CONTRACT_FILE", task_dir=task["task_dir"], errors=[derr])
                    if disk is not None and (not exp_fp or cur_fp == exp_fp):
                        text = (disk.read_text(encoding="utf-8", errors="replace"), "contract", cur_fp)
                        path = plan_p
        else:
            plan_p = policy.resolve_plan_path(path, task["task_dir"])
            if policy.classify_plan_artifact(plan_p, task["task_dir"]) == "contract":  # disk fallback: contract docs only
                disk, derr = safe_task_file(repo, task["task_dir"], Path(plan_p).name)
                if derr:
                    halt("INVALID_CONTRACT_FILE", task_dir=task["task_dir"], errors=[derr])
                if disk is not None:
                    text = (disk.read_text(encoding="utf-8", errors="replace"), "plan", state_plan_fp(repo, state))
                    path = plan_p
                else:
                    text = None
            else:
                text = (git_text(repo, task["base_sha"], path), "base", task["base_sha"]) if git_has(repo, task["base_sha"], path) else None
        lines = text[0].splitlines() if text else []
        lo = int(a) if a else 1
        hi = int(b) if b else (lo if a else len(lines))
        if not text or not 1 <= lo <= hi <= len(lines) or hi - lo >= 40:
            halt("DISPUTE_CITE_NOT_FOUND", cite=raw, detail="path must exist and lines must be in range (at most 40 lines)")
        excerpt = "\n".join(lines[lo - 1:hi])
        cites.append({"path": path, "lines": f"{lo}-{hi}" if hi != lo else str(lo), "excerpt": excerpt,
                      "sha256": sha256_hex(excerpt.encode()), "source": text[1], "rev": text[2]})
    src_kind = "candidate" if cand else "plan"
    return {"claim": args.evidence.strip(), "source": {"kind": src_kind, "rev": cand or state_plan_fp(repo, state)}, "cites": cites, "checks": checks}

def apply_approval(repo: Path, state: dict[str, Any], t: str, rec: dict[str, Any], pre_outcome: dict[str, Any] | None = None) -> None:
    task = state["task"]
    if t.startswith("sensitive:"):
        if t.split(":", 1)[1] != task.get("candidate_tree") or not task.get("sensitive_hits"):
            halt("APPROVAL_TREE_MISMATCH", target=t, candidate_tree=task.get("candidate_tree"))
    elif t.startswith("sensitive-scope:"):
        sc = refresh_sensitive_scope(repo, task) if is_v4(state) else {}
        if not is_v4(state) or t != f"sensitive-scope:{state_plan_fp(repo, state)}" or not sc.get("globs"):
            halt("SENSITIVE_SCOPE_TARGET_MISMATCH", target=t, plan_fp=is_v4(state) and state_plan_fp(repo, state), scope=sc.get("globs"))
    elif t.startswith("dispute:"):
        fid = t.split(":", 1)[1]
        f = next((x for x in task["findings"] if x["id"] == fid), None)
        if not f or f["status"] not in ("recheck_failed", "disputed", "open", "deferred_to_p4", "council_pending", "ledger_reopened"):
            halt("FINDING_NOT_APPROVABLE", id=fid)
        f.update({"status": "accepted_dispute", "close_evidence": f"Human approved: {rec['user_said']}", "closed_at": iso_now()})
        if rev2(state):
            f.update(close_source=f"human:{rec['approved_at']}", waived_by=rec["user_said"])
            if task.get("candidate_tree"):
                f["waived_in_code_round"] = int(task.get("round") or 0)
        slot_stat(state, f["slot"])["human_waived"] += 1
        by_id = {x["id"]: x for x in task["findings"]}
        for j in task["jobs"].values():
            if j["status"] == "pending" and j["scope"] in ("recheck", "council") and j["slot"] in (f["slot"], *f.get("council_slots", [])):
                if all(by_id.get(rid, {}).get("status") in kernel.CLOSED for rid in j["required_ids"]):
                    j["status"] = "stale"
                    if task["slots"][j["slot"]].get("active_job_id") == j["job_id"]:
                        task["slots"][j["slot"]]["active_job_id"] = None
    elif t.startswith("rework:"):
        fid = t.split(":", 1)[1]
        f = next((x for x in task["findings"] if x["id"] == fid), None)
        split = bool(f) and rev2(state) and f["status"] == "open" and f.get("needs_decision") == "council_split"
        p2_upheld_rw = (
            bool(f) and rev2(state) and f["mode"] == "plan" and not task["candidate_tree"]
            and f["status"] == "open" and f.get("needs_decision") == "plan_risk_upheld" and _has_uphold_vote(f)
        )
        catch_all = bool(f) and rev2(state) and f["status"] == "deferred_to_p4" and bool(task["candidate_tree"])
        if not f or not (f["status"] in ("recheck_failed", "ledger_reopened") or split or p2_upheld_rw or catch_all):
            halt("FINDING_NOT_RECHECK_FAILED", id=fid)
        plan_phase = f["mode"] == "plan" and not task["candidate_tree"]
        if (split or p2_upheld_rw) and plan_phase:
            if int(task["slots"][f["slot"]]["p2_round"]) >= int(task["slots"][f["slot"]].get("p2_round_cap", 2)):
                halt("PLAN_REWORK_LIMIT_REACHED", id=fid)
        elif split and task["round"] >= max_rounds_for(state):
            halt("REWORK_AT_ROUND_CAP", id=fid, recovery=f"At the round cap a split is decided on the cap card: waive (dispute:{fid}) or extend:<tree>.")
        elif f["mode"] == "plan" and f["status"] == "recheck_failed" and plan_phase and int(task["slots"][f["slot"]]["p2_round"]) >= 2:
            halt("PLAN_REWORK_LIMIT_REACHED", id=fid)  # only a P2-phase limit; deferred obligations are reworked in code
        if split or p2_upheld_rw:
            f["needs_decision"] = None
        elif catch_all:
            kstep(repo, state, {"type": "p4_still_open", "id": fid})
        elif f["status"] == "ledger_reopened":
            kstep(repo, state, {"type": "ledger_reopen_accept", "id": fid})
        else:
            f["status"] = "open"
    elif t.startswith(("suppress:", "harness:")):
        kind, d = t.split(":", 1)
        info = task.get("suppression" if kind == "suppress" else "harness") or {}
        if not rev2(state) or not info.get("digest") or d != info["digest"]:
            halt("APPROVAL_TARGET_MISMATCH", target=t, current=info.get("digest"))
        if kind == "harness":
            for it in info.get("drift") or []:
                if isinstance(it, dict) and "path" in it and "candidate" in it:
                    task["approvals"][harness_item_key(it)] = rec
    elif t.startswith("drop-check:"):
        h, _, src = t.split(":", 1)[1].partition("/")
        if src.startswith(("gate:", "acceptance:", "verify:")):
            halt("DROP_CHECK_NOT_ALLOWED", target=t, detail="manifest gates, verify rules, and frozen acceptance are never dropped")
        srcs = task.get("check_sources") or {}
        cmd = next((c for c in srcs if sha256_hex(c.encode())[:12] == h and src in srcs[c]), None)
        if not rev2(state) or cmd is None:
            halt("APPROVAL_TARGET_MISMATCH", target=t, registered={sha256_hex(c.encode())[:12]: s for c, s in srcs.items()})
        srcs[cmd].remove(src)  # only this obligation is released; the command stays while any source remains
        if not srcs[cmd]:
            del srcs[cmd]
        task["registered_checks"] = check_cmds(task)
    elif t.startswith("schema:"):
        slot = t.split(":", 1)[1]
        halted = task.get("schema_halted") or []
        rejects = task.get("hard_rejects", {})
        max_rej = int(state["review_policy"].get("max_hard_rejects", 2))
        remaining = [x for x in halted if not (isinstance(x, dict) and x.get("slot") == slot)]
        at_limit = any(k.endswith(f":{slot}") and v >= max_rej for k, v in rejects.items())
        if slot not in state["reviewer_names"] or (len(remaining) == len(halted) and not at_limit):
            halt("SCHEMA_HALT_TARGET_MISMATCH", target=t, schema_halted=task.get("schema_halted"))
        task["schema_halted"] = remaining or None
        task["hard_rejects"] = {k: v for k, v in rejects.items() if not k.endswith(f":{slot}")}
    elif t.startswith("extend:"):
        cand = task["candidate_tree"]
        if not cand or t != f"extend:{cand}":
            halt("APPROVAL_TREE_MISMATCH", target=t, candidate_tree=cand)
        if int(task["round_extensions"]) >= 1:
            halt("ROUND_EXTENSION_ALREADY_USED")
        outcome = pre_outcome or route(repo, state, peek=True)[0]  # judged on the pre-batch state: order-independent
        if outcome.get("gate", outcome["action"]) != "TIER2_MAX_ROUNDS_EXCEEDED":
            halt("EXTEND_NOT_ELIGIBLE", action=outcome["action"], candidate_tree=cand)
        cur_tree, err = snap_tree(repo, state)
        if err or cur_tree != cand:
            halt("TAMPERED_WORKTREE", EXIT_TAMPERED, detail=err or f"tree {cur_tree} != {cand}")
        task["round_extensions"] = 1
        if rev2(state):  # the extra round must actually be reachable: split cards no longer gate `snapshot`
            for x in task["findings"]:
                if x["status"] == "open" and x.get("needs_decision") == "council_split":
                    x["needs_decision"] = None
    elif t.startswith("rework-gate:"):
        cand = task.get("candidate_tree")
        if not rev2(state) or not cand or t != f"rework-gate:{cand}":
            halt("APPROVAL_TREE_MISMATCH", target=t, candidate_tree=cand)
        outcome = pre_outcome or route(repo, state, peek=True)[0]
        if outcome.get("gate") not in GATE_DRIFT_GATES:
            halt("REWORK_GATE_NOT_ELIGIBLE", gate=outcome.get("gate"), action=outcome.get("action"), candidate_tree=cand)
        task["free_rework_from"] = cand
    elif t.startswith("stop:"):
        cand = task["candidate_tree"]
        if not rev2(state) or not cand or t != f"stop:{cand}":
            halt("APPROVAL_TREE_MISMATCH", target=t, candidate_tree=cand)
        outcome = pre_outcome or route(repo, state, peek=True)[0]
        if outcome.get("gate", outcome["action"]) != "TIER2_MAX_ROUNDS_EXCEEDED":
            halt("STOP_NOT_ELIGIBLE", gate=outcome.get("gate"), action=outcome["action"], candidate_tree=cand)
        cur_tree, err = snap_tree(repo, state)
        if err or cur_tree != cand:
            halt("TAMPERED_WORKTREE", EXIT_TAMPERED, detail=err or f"tree {cur_tree} != {cand}")
    else:
        halt("UNKNOWN_APPROVAL_TARGET", target=t)
    task["approvals"][t] = rec

def cmd_approve(args: argparse.Namespace) -> None:
    repo = git_root()
    with RepoLock(repo):
        assert_lease(repo, args.run)
        state = load_state(repo, args.run)
        task = state["task"]
        if not args.user_said.strip():
            halt("EMPTY_USER_SAID")
        targets = list(dict.fromkeys(x.strip() for raw in args.target for x in raw.split(",") if x.strip()))
        if not targets:
            halt("UNKNOWN_APPROVAL_TARGET", target=args.target)
        assert_not_terminal(task)
        rec = {"user_said": args.user_said.strip(), "approved_at": iso_now()}
        ids = lambda kind: {t.split(":", 1)[1] for t in targets if t.startswith(kind + ":")}  # noqa: E731
        if any(t.startswith("stop:") for t in targets) and len(targets) > 1:
            halt("CONTRADICTORY_APPROVAL", detail="stop:<tree> must be approved standalone without waiving or extending", targets=targets)
        if both := sorted(ids("dispute") & ids("rework")):
            halt("CONTRADICTORY_APPROVAL", detail=f"cannot both waive and rework {both}", targets=targets)
        if any(t.startswith("rework-gate:") for t in targets) and any(
            t.startswith(("harness:", "suppress:", "sensitive:")) for t in targets
        ):
            halt("CONTRADICTORY_APPROVAL", detail="cannot both approve gate content and reject via rework-gate", targets=targets)
        pre = route(repo, state, peek=True)[0] if any(t.startswith(("extend:", "rework-gate:", "stop:")) for t in targets) else None
        if any(t.startswith("extend:") for t in targets) and pre is not None:
            open_ids = {f["id"] for f in task["findings"] if f["status"] == "open"}
            if open_ids and open_ids <= {t.split(":", 1)[1] for t in targets if t.startswith("dispute:")}:
                halt("CONTRADICTORY_APPROVAL", detail="extend:<tree> with every open finding waived leaves nothing to rework", targets=targets)
        # F5: P2 R2+ extra rework is budgeted once per task (not per finding); keep p2_round monotonic and raise each slot's cap.
        waive_guard: dict[str, Any] | None = None
        if rev2(state) and not task["candidate_tree"]:
            by_id = {x["id"]: x for x in task["findings"]}
            has_plan_rework = any(
                t.startswith("rework:") and (fx := by_id.get(t.split(":", 1)[1])) and fx["mode"] == "plan"
                for t in targets
            )
            plan_waives = [
                fid for t in targets if t.startswith("dispute:")
                and (fid := t.split(":", 1)[1]) and (fx := by_id.get(fid)) and fx["mode"] == "plan"
            ]
            if plan_waives and not has_plan_rework and task["needs_p2"] and not task.get("p2_credential"):
                cur_fp = state_plan_fp(repo, state)
                waive_guard = {"ids": plan_waives, "expected_fp": cur_fp, "final_verified": False, "saved": False}
                _verify_waive_plan_fp(repo, state, cur_fp, waive_guard)
            split_slots: list[tuple[str, str]] = []
            for t in targets:
                if t.startswith("rework:"):
                    fid = t.split(":", 1)[1]
                    f = by_id.get(fid)
                    if f and f["mode"] == "plan" and f["status"] == "open" and (
                        f.get("needs_decision") == "council_split"
                        or (f.get("needs_decision") == "plan_risk_upheld" and _has_uphold_vote(f))
                    ):
                        st = task["slots"][f["slot"]]
                        if int(st["p2_round"]) >= int(st.get("p2_round_cap", 2)):
                            split_slots.append((fid, f["slot"]))
            if split_slots:
                if int(task.get("p2_split_rework_used") or 0) >= 1:
                    halt("PLAN_REWORK_LIMIT_REACHED", id=split_slots[0][0])
                task["p2_split_rework_used"] = int(task.get("p2_split_rework_used") or 0) + 1
                for s in dict.fromkeys(s for _, s in split_slots):
                    task["slots"][s]["p2_round_cap"] = int(task["slots"][s]["p2_round"]) + 1
        # All-or-nothing: any invalid target halts before the state (or any event) is saved.
        for t in targets:
            apply_approval(repo, state, t, rec, pre)
        grace = now_utc() + dt.timedelta(hours=2)
        existing_grace = parse_iso(task.get("approve_grace_until"))
        task["approve_grace_until"] = max(existing_grace or grace, grace).isoformat()
        if is_v4(state):
            metric(task, "human_interrupts")
            log_event(repo, state, "approve", targets=targets, user_said=rec["user_said"])
        if any(t.startswith("stop:") for t in targets):
            residual = [f for f in task["findings"] if f["status"] in kernel.LIVE]
            emit(*stop_with_evidence(repo, state, residual, "human_stopped_at_max_rounds"))
        if waive_guard is not None:
            emit(*route(repo, state, waive_guard=waive_guard))
        else:
            save_state(repo, state)
            emit(*route(repo, state))

def cmd_wake(args: argparse.Namespace) -> None:
    repo = git_root()
    with RepoLock(repo):
        state = load_state(repo, args.run)
        if args.owner_thread != state["owner_thread_id"]:
            halt("OWNER_THREAD_MISMATCH")
        pause = state["pause"]
        if state["status"] != "active" or not pause.get("active") or int(pause.get("generation", -1)) != args.gen:
            emit({"status": "OK", "action": "STALE_NOOP", "run_id": args.run, "gen": args.gen})
        assert_lease(repo, args.run)
        base = pause.get("baseline") or {}
        cur_br, cur_hd = git_out(repo, "rev-parse", "--abbrev-ref", "HEAD"), git_out(repo, "rev-parse", "HEAD")
        if cur_br != base.get("branch") or cur_hd != base.get("head_sha"):
            halt("WORKTREE_CHANGED_DURING_SLEEP", EXIT_TAMPERED, expected=base, got={"branch": cur_br, "head_sha": cur_hd})
        cur_tree, err = snap_tree(repo, state, cur_hd)
        if err or cur_tree != base.get("tree_sha"):
            halt("WORKTREE_CHANGED_DURING_SLEEP", EXIT_TAMPERED, detail=err or f"tree {cur_tree} != {base.get('tree_sha')}")
        pdt = parse_iso(pause.get("paused_at"))
        state["stats"]["quota_sleeps"] = int(state["stats"].get("quota_sleeps", 0)) + 1
        state["stats"]["sleep_total_s"] = round(float(state["stats"].get("sleep_total_s", 0.0)) + (max(0.0, (now_utc() - pdt).total_seconds()) if pdt else 0.0), 1)
        pause["active"] = False
        pause["last_slot_resets"] = pause.get("slot_resets") or {}
        save_state(repo, state)
        emit(*route(repo, state))

def trellis_auto_commit_enabled(repo: Path) -> bool:
    cfg_py = repo / ".trellis" / "scripts" / "common" / "config.py"
    if cfg_py.is_file():
        r = run_cmd([sys.executable, "-c", "import sys, pathlib; sys.path.insert(0, '.trellis/scripts'); from common.config import get_session_auto_commit; print('1' if get_session_auto_commit(pathlib.Path.cwd()) else '0')"], cwd=repo)
        if r.returncode == 0 and r.stdout.strip() in ("0", "1"):
            return r.stdout.strip() == "1"
    cfg_yaml = repo / ".trellis" / "config.yaml"
    if not cfg_yaml.is_file():
        return True
    m = re.search(r"(?im)^\s*session_auto_commit\s*:\s*['\"]?([^\s'\"#]+)['\"]?", cfg_yaml.read_text(encoding="utf-8"))
    return not (m and m.group(1).strip().lower() in ("false", "no", "0", "off"))

def inspect_journal_state(repo: Path, work_sha: str, auto_on: bool, v4: bool = False, pending: list[str] | None = None) -> dict[str, Any]:
    short_sha = work_sha[:7]
    ws = repo / ".trellis" / "workspace"
    journals = [p for p in (ws.rglob("journal-*.md") if ws.exists() else []) if short_sha in p.read_text(encoding="utf-8", errors="ignore")]
    all_indexes = list(ws.rglob("index.md")) if ws.exists() else []
    indexes = [p for p in all_indexes if short_sha in p.read_text(encoding="utf-8", errors="ignore")]
    in_journal = bool(journals)
    in_index = (not all_indexes) or bool(indexes)
    matched_rels = sorted({str(p.relative_to(repo)).replace("\\", "/") for p in (journals + indexes)})
    committed = bool(
        auto_on and in_journal and in_index and not list_dirty_paths(repo, v4, pending)
        and short_sha in run_cmd(["git", "diff", f"{work_sha}..HEAD", "--", ".trellis/workspace"], cwd=repo).stdout
    )
    return {"in_journal": in_journal, "in_index": in_index, "committed": committed, "matched_files": matched_rels}

def cmd_finish_task(args: argparse.Namespace) -> None:
    repo = git_root()
    with RepoLock(repo):
        assert_lease(repo, args.run)
        state = load_state(repo, args.run)
        if state["pause"].get("active"):
            halt("RUN_IS_PAUSED")
        task, fin = state["task"], state["task"]["finish"]
        if fin["stage"] == "archive_mutated_head":
            emit(*route(repo, state))
        if git_out(repo, "rev-parse", "--abbrev-ref", "HEAD") != state["branch"]:
            halt("BRANCH_CHANGED")
        if fin["stage"] == "done":
            reconcile_shared_meta(repo, state)
            flush_pending_stats(repo, state)
            if is_v4(state) and task.get("terminal_state") == "PASS":
                append_stats(repo, [task_stats_row(state, "PASS")])
            emit(*route(repo, state))
        assert_not_terminal(task)
        peek_res, peek_code = route(repo, state, peek=True)
        if peek_res.get("action") != "FINISH_TASK":
            emit(peek_res, peek_code if peek_code != EXIT_OK else EXIT_HALT)

        if fin["stage"] is None:
            if not (args.title and args.title.strip() and args.summary and args.summary.strip()):
                halt("MISSING_TITLE_OR_SUMMARY")
            fin.update({"stage": "commit", "title": args.title.strip(), "summary": args.summary.strip(), "branch": state["branch"]})
            save_state(repo, state)

        if fin["stage"] == "commit":
            work_sha = find_finish_work_sha(repo, state) or ""
            # OBL-A1-3: on resumed `commit`, let an existing hook-modified commit reach the hook_modified_tree
            # transition below; when tree matches (or no commit yet), run the full close guard first.
            if rev2(state) and not commit_hook_modified_tree(repo, state, work_sha or None) and (probs := close_guard(repo, state, work_sha=work_sha or None)):
                halt("CLOSE_GUARD_FAILED", problems=probs, work_sha=work_sha or None)
            if not work_sha:
                # A1 + A2: enforce queue guards unconditionally BEFORE reuse_index so resume never skips queue validation.
                p_reason, p_detail, p_extra = inspect_pending_queue(repo, task["base_sha"], pending_dirs(state))
                if p_reason:
                    halt(p_reason, detail=p_detail, **p_extra)
                reuse_index = False
                excl = snap_excludes(state)
                if git_out(repo, "rev-parse", "HEAD") == task["base_sha"] and has_staged_changes(repo, task["base_sha"]):
                    idx_tree = git_out(repo, "write-tree")
                    wt_matches_idx = run_cmd(["git", "diff", "--quiet", "--", ".", *excl], cwd=repo).returncode == 0
                    no_untracked = not git_out(repo, "ls-files", "--others", "--exclude-standard", "--", ".", *excl)
                    if idx_tree == task["candidate_tree"] and wt_matches_idx and no_untracked:
                        reuse_index = True
                    else:
                        halt("TAMPERED_WORKTREE", EXIT_TAMPERED, detail="Real git index has staged changes that do not match candidate_tree.")
                if not reuse_index:
                    cur_tree, err = snap_tree(repo, state)
                    if err or cur_tree != task["candidate_tree"]:
                        halt("TAMPERED_WORKTREE", EXIT_TAMPERED, detail=err or f"tree {cur_tree} != {task['candidate_tree']}")
                    excl_paths = snap_exclude_paths(state)
                    ar_add = run_cmd(["git", "add", "-A", "--", "."], cwd=repo)
                    ar_rst = (
                        run_cmd(["git", "reset", "-q", task["base_sha"], "--", *(f":(literal){p}" for p in excl_paths)], cwd=repo)
                        if ar_add.returncode == 0 and excl_paths else ar_add
                    )
                    if ar_add.returncode != 0 or ar_rst.returncode != 0:
                        run_cmd(["git", "reset", "-q", "--mixed", "HEAD"], cwd=repo)
                        halt("GIT_ADD_FAILED", stderr=(ar_add.stderr or ar_rst.stderr).strip())
                    if git_out(repo, "write-tree") != task["candidate_tree"]:
                        run_cmd(["git", "reset", "-q", "--mixed", "HEAD"], cwd=repo)
                        halt("STAGED_TREE_MISMATCH", EXIT_TAMPERED)
                if rev2(state):
                    msg = f"{fin['title']}\n\n{fin['summary']}\n\n{rev2_trailer(state)}"
                else:
                    v = task.get("verification") or {}
                    c_str = f"{len(v['checks'])}/{len(v['checks'])}" if v.get("checks") else f"none({v.get('no_checks_reason') or 'attest-only'})"
                    revs = ",".join(format_reviewer_stamp(state["roles"][s]) for s in state["reviewer_names"])
                    stamp = f"checks={c_str} attest={len(v.get('attestations') or [])} reviews={revs} rounds={task['round']}"
                    if waived := [f["id"] for f in task["findings"] if f["status"] == "accepted_dispute"]:
                        stamp += " waived=" + ",".join(waived)
                    msg = f"{fin['title']}\n\n{fin['summary']}\n\nDev-Loop-Run: {state['run_id']}\nDev-Loop-Task: {task_ref(task)}\nDev-Loop-Verified: {stamp}\n"
                    if is_v4(state) and task.get("sensitive_hits"):
                        msg += f"Dev-Loop-Sensitive: {','.join(task['sensitive_hits'])}\n"
                cres = run_cmd(["git", "commit", "-F", "-"], cwd=repo, stdin_text=msg)
                if cres.returncode != 0:
                    run_cmd(["git", "reset", "-q", "--mixed", "HEAD"], cwd=repo)
                    halt("WORK_COMMIT_FAILED", stderr=cres.stderr.strip(), stdout=cres.stdout.strip())
                work_sha = git_out(repo, "rev-parse", "HEAD")

            if git_out(repo, "rev-parse", f"{work_sha}^") != task["base_sha"]:
                halt("WORK_COMMIT_PARENT_MISMATCH", expected=task["base_sha"])
            fin["work_sha"] = work_sha
            task_key = f"{state['run_id']}:{task['task_uid']}:{task_ref(task)}"
            fin["idempotency_key"] = f"dl-{hashlib.sha1(task_key.encode()).hexdigest()[:16]}-{work_sha[:12]}"
            ctree = git_out(repo, "rev-parse", f"{work_sha}^{{tree}}")
            if ctree != task["candidate_tree"]:
                if not rev2(state):
                    fin.update({"stage": "hook_modified_tree", "committed_tree": ctree})
                    save_state(repo, state)
                    emit({
                        "status": "HALT", "action": "TIER2_HOOK_MODIFIED_TREE", "reason": "HOOK_MODIFIED_TREE",
                        "work_sha": work_sha, "base_sha": task["base_sha"], "candidate_tree": task["candidate_tree"],
                        "committed_tree": ctree, "recovery": f"git reset --mixed {task['base_sha']} && re-run loop.py snapshot",
                    }, EXIT_HALT)
                recoveries = int(task.get("hook_recoveries") or 0)
                if recoveries < 1:
                    rst = run_cmd(["git", "reset", "-q", "--mixed", task["base_sha"]], cwd=repo)
                    if rst.returncode != 0:
                        halt("HOOK_RESET_FAILED", stderr=rst.stderr.strip(), stdout=rst.stdout.strip())
                    fin.update({"stage": None, "work_sha": None, "committed_tree": None, "idempotency_key": None})
                    task["hook_recoveries"] = recoveries + 1
                    task["hook_recovery_tree"] = task["candidate_tree"]
                    log_event(repo, state, "hook_modified_tree_auto_reset", work_sha=work_sha,
                              candidate_tree=task["candidate_tree"], committed_tree=ctree,
                              hook_recoveries=task["hook_recoveries"])
                    save_state(repo, state)
                    emit({
                        "status": "OK", "action": "FIX_CHECKS", "reason": "HOOK_MODIFIED_TREE_REVERIFY",
                        "run_id": state["run_id"], "work_sha": work_sha, "base_sha": task["base_sha"],
                        "candidate_tree": task["candidate_tree"], "committed_tree": ctree,
                        "hook_recoveries": task["hook_recoveries"],
                        "message": "Commit hook modified the committed tree. Automatically ran `git reset --mixed <base_sha>` preserving hook edits; re-run `loop.py snapshot` to verify & review.",
                    }, EXIT_OK)
                fin["committed_tree"] = ctree
                emit(*stop_with_evidence(repo, state, [], "non_idempotent_commit_hook"))
            if finish_mode(task) == "native":
                if rev2(state) and (probs := close_guard(repo, state, work_sha=work_sha)):
                    halt("CLOSE_GUARD_FAILED", problems=probs, work_sha=work_sha)
                if contract_mode(task) != "dir":
                    snapshot_contract_to_shared(repo, state["run_id"], task["task_uid"], task["task_dir"])
                # B3: keep `stage="commit"` on disk until evidence, counts, stats & PASS save atomically at the end.
                fin["stage"] = "done"
            else:
                fin["stage"] = "archive"
                save_state(repo, state)

        work_sha = fin["work_sha"]
        if fin["stage"] in ("archive", "journal"):
            task_name, auto_on = Path(task["task_dir"]).name, trellis_auto_commit_enabled(repo)
        else:
            task_name, auto_on = "", False
        if fin["stage"] == "archive":
            if rev2(state) and (probs := close_guard(repo, state, work_sha=work_sha)):
                halt("CLOSE_GUARD_FAILED", problems=probs, work_sha=work_sha)
            if (repo / task["task_dir"]).exists():
                if rev2(state):
                    # rev2: archive subcommand may ONLY move the task dir; the engine commits after close_guard passes.
                    head_before = git_out(repo, "rev-parse", "HEAD")
                    branch_before = git_out(repo, "rev-parse", "--abbrev-ref", "HEAD")
                    task_py = repo / ".trellis" / "scripts" / "task.py"
                    ar_cmd = [sys.executable, "./.trellis/scripts/task.py", "archive", task_name]
                    if task_py.is_file() and "--no-commit" in task_py.read_text(encoding="utf-8", errors="ignore"):
                        ar_cmd.append("--no-commit")
                    with tempfile.TemporaryDirectory(prefix="dev-loop-arch-guard-") as htmp:
                        hdir = Path(htmp)
                        blocked_flag = hdir / "blocked"
                        qflag = shlex.quote(str(blocked_flag))
                        for hname, hbody in (
                            ("pre-commit", f"#!/bin/sh\necho pre > {qflag}\nexit 1\n"),
                            ("reference-transaction", f"#!/bin/sh\nif [ \"$1\" = \"prepared\" ]; then echo ref > {qflag}; exit 1; fi\nexit 0\n"),
                        ):
                            hp = hdir / hname
                            hp.write_text(hbody, encoding="utf-8")
                            hp.chmod(0o755)
                        try:
                            cfg_n = max(0, int(os.environ.get("GIT_CONFIG_COUNT") or 0))
                        except ValueError:
                            cfg_n = 0
                        ar_env: dict[str, str | None] = {
                            "TRELLIS_CONTEXT_ID": state["owner_thread_id"],
                            "DEVLOOP_ARCHIVE_NO_COMMIT": "1",
                            # Strip GIT_CONFIG_PARAMETERS (`git -c ...` alias env) so it cannot outrank GIT_CONFIG_COUNT.
                            "GIT_CONFIG_PARAMETERS": None,
                            "GIT_CONFIG_COUNT": str(cfg_n + 1),
                            f"GIT_CONFIG_KEY_{cfg_n}": "core.hooksPath",
                            f"GIT_CONFIG_VALUE_{cfg_n}": str(hdir),
                        }
                        ar = run_cmd(ar_cmd, cwd=repo, env=ar_env)
                        commit_blocked = blocked_flag.exists()
                    if commit_blocked:
                        run_cmd(["git", "reset", "-q", "--mixed", "HEAD"], cwd=repo)
                    head_after = git_out(repo, "rev-parse", "HEAD")
                    branch_after = git_out(repo, "rev-parse", "--abbrev-ref", "HEAD")
                    if head_after != head_before or branch_after != branch_before:
                        fin.update({
                            "stage": "archive_mutated_head",
                            "expected_head": head_before, "actual_head": head_after,
                            "expected_branch": branch_before, "actual_branch": branch_after,
                        })
                        save_state(repo, state)
                        halt("ARCHIVE_MUTATED_HEAD", EXIT_TAMPERED, expected_head=head_before, actual_head=head_after,
                             expected_branch=branch_before, actual_branch=branch_after,
                             recovery=f"Archive subcommand mutated HEAD/branch before close_guard. Reset to {head_before} or `finish-run --abort`.")
                    if ar.returncode != 0 and not (commit_blocked and not (repo / task["task_dir"]).exists()):
                        halt("ARCHIVE_FAILED", stderr=ar.stderr.strip(), stdout=ar.stdout.strip())
                else:
                    ar = run_cmd([sys.executable, "./.trellis/scripts/task.py", "archive", task_name], cwd=repo,
                                 env={"TRELLIS_CONTEXT_ID": state["owner_thread_id"]})
                    if ar.returncode != 0:
                        halt("ARCHIVE_FAILED", stderr=ar.stderr.strip(), stdout=ar.stdout.strip())
            matches = sorted((repo / ".trellis" / "tasks" / "archive").glob(f"*/{task_name}"))
            if (repo / task["task_dir"]).exists() or len(matches) != 1:
                halt("ARCHIVE_VERIFICATION_FAILED", task_dir=task["task_dir"], matches=len(matches))
            if run_cmd(["git", "merge-base", "--is-ancestor", work_sha, "HEAD"], cwd=repo).returncode != 0:
                halt("WORK_COMMIT_NOT_ANCESTOR")
            arch_rel = str(matches[0].relative_to(repo)).replace("\\", "/")
            pending = pending_dirs(state)
            child_files: list[str] = []
            tj_res = run_cmd(["git", "show", f"{work_sha}:{task['task_dir']}/task.json"], cwd=repo)
            if tj_res.returncode == 0:
                try:
                    tj = json.loads(tj_res.stdout)
                    for ch in (tj.get("children") or []) if isinstance(tj, dict) else []:
                        if isinstance(ch, str) and ch.strip():
                            cf = f".trellis/tasks/{Path(ch.strip()).name}/task.json"
                            # B2 + A1: permit tracked bookkeeping updates under pending dirs; never stage untracked pending files.
                            if not is_under_any(cf, pending) or git_has(repo, work_sha, cf):
                                child_files.append(cf)
                except json.JSONDecodeError:
                    pass
            archive_scope = [task["task_dir"], arch_rel] + child_files
            fin["archive_paths"] = archive_scope
            if rev2(state) and (probs := close_guard(repo, state, work_sha=work_sha)):
                halt("CLOSE_GUARD_FAILED", problems=probs, work_sha=work_sha)
            allowed_child = set(child_files)
            if auto_on:
                dirty = dirty_paths(repo, state)
                if dirty and all(is_under_any(p, [task["task_dir"], arch_rel]) or p in child_files for p in dirty):
                    add_r = run_cmd(["git", "add", "-A", "--", *archive_scope], cwd=repo)
                    if add_r.returncode != 0:
                        run_cmd(["git", "reset", "-q", "HEAD", "--", *archive_scope], cwd=repo)
                        halt("ARCHIVE_COMMIT_RECOVERY_FAILED", stderr=add_r.stderr.strip())
                    bad_staged = [
                        p for p in staged_paths(repo)
                        if (not is_under_any(p, [task["task_dir"], arch_rel]) and p not in allowed_child)
                        or (is_under_any(p, pending) and (p not in allowed_child or not git_has(repo, work_sha, p)))
                        or is_under_any(p, [VIEW_REL, *ledger.LEDGER_RELS])
                    ]
                    if bad_staged:
                        run_cmd(["git", "reset", "-q", "HEAD", "--", *archive_scope], cwd=repo)
                        halt("ARCHIVE_SCOPE_VIOLATION", files=bad_staged)
                    cr = run_cmd(["git", "commit", "-m", f"chore(trellis): archive {task_name}"], cwd=repo)
                    if cr.returncode != 0:
                        run_cmd(["git", "reset", "-q", "HEAD", "--", *archive_scope], cwd=repo)
                        halt("ARCHIVE_COMMIT_RECOVERY_FAILED", stderr=cr.stderr.strip())
                    dirty = dirty_paths(repo, state)
                if dirty:
                    halt("ARCHIVE_LEFT_DIRTY_WORKTREE", files=dirty)
                if git_out(repo, "ls-tree", "-r", "--name-only", "HEAD", "--", task["task_dir"]) or not git_out(repo, "ls-tree", "-r", "--name-only", "HEAD", "--", arch_rel):
                    halt("ARCHIVE_NOT_IN_HEAD")
            else:
                if bad_arch_staged := [
                    p for p in staged_paths(repo)
                    if (not is_under_any(p, [task["task_dir"], arch_rel]) and p not in allowed_child)
                    or (is_under_any(p, pending) and (p not in allowed_child or not git_has(repo, work_sha, p)))
                    or is_under_any(p, [VIEW_REL, *ledger.LEDGER_RELS])
                ]:
                    halt("ARCHIVE_SCOPE_VIOLATION", EXIT_TAMPERED, files=bad_arch_staged,
                         detail="Unexpected staged paths left in real index after archive step.")
            cur_arch_head = git_out(repo, "rev-parse", "HEAD")
            if auto_on or cur_arch_head != work_sha:
                # B2: post-commit verification catches any path added by git hooks or archive scripts (even when auto_on=False).
                arch_committed, arch_err = diff_files(repo, work_sha, "HEAD")
                bad_arch = [
                    p for p in (arch_committed or [])
                    if (not is_under_any(p, [task["task_dir"], arch_rel]) and p not in allowed_child)
                    or (is_under_any(p, pending) and (p not in allowed_child or not git_has(repo, work_sha, p)))
                    or is_under_any(p, [VIEW_REL, *ledger.LEDGER_RELS])
                ]
                if arch_err or bad_arch:
                    halt("ARCHIVE_SCOPE_VIOLATION", EXIT_TAMPERED, files=bad_arch, detail=arch_err,
                         work_sha=work_sha, archive_sha=cur_arch_head)
                fin["archive_sha"] = cur_arch_head
            fin["stage"] = "journal"
            save_state(repo, state)

        if fin["stage"] == "journal":
            if rev2(state) and (probs := close_guard(repo, state, work_sha=work_sha)):
                halt("CLOSE_GUARD_FAILED", problems=probs, work_sha=work_sha)
            add_sess_py = repo / ".trellis" / "scripts" / "add_session.py"
            has_idem = add_sess_py.is_file() and "--idempotency-key" in add_sess_py.read_text(encoding="utf-8", errors="ignore")
            pending = pending_dirs(state)
            j_base = fin.get("archive_sha") or work_sha
            # B2: never invoke add_session.py or commit when unrelated/queued paths are already staged in the real index.
            if bad_pre := [
                p for p in staged_paths(repo)
                if not is_under_any(p, [".trellis/workspace"]) or is_under_any(p, [*pending, VIEW_REL, *ledger.LEDGER_RELS])
            ]:
                halt("JOURNAL_SCOPE_VIOLATION", files=bad_pre, detail="Unexpected staged paths in real index before journal commit.")
            jst = inspect_journal_state(repo, work_sha, auto_on, is_v4(state), pending)
            if has_idem:
                if not (jst["committed"] if auto_on else (jst["in_journal"] and jst["in_index"])):
                    jr = run_cmd([
                        sys.executable, "./.trellis/scripts/add_session.py", "--title", fin["title"],
                        "--commit", work_sha, "--summary", fin["summary"], "--branch", fin["branch"],
                        "--idempotency-key", fin["idempotency_key"],
                    ], cwd=repo)
                    if jr.returncode != 0:
                        halt("JOURNAL_FAILED", stderr=jr.stderr.strip(), stdout=jr.stdout.strip())
            else:
                if auto_on and jst["committed"]:
                    pass
                elif jst["in_journal"] and jst["in_index"]:
                    if auto_on:
                        dirty = dirty_paths(repo, state)
                        matched = set(jst["matched_files"])
                        if dirty and matched and all(p in matched for p in dirty):
                            j_scope = sorted(p for p in matched if not is_under_any(p, [*pending, VIEW_REL, *ledger.LEDGER_RELS]))
                            if not j_scope or set(j_scope) != matched:
                                halt("JOURNAL_SCOPE_VIOLATION", files=sorted(matched - set(j_scope)))
                            add_r = run_cmd(["git", "add", "--", *j_scope], cwd=repo)
                            if add_r.returncode != 0:
                                run_cmd(["git", "reset", "-q", "HEAD", "--", *j_scope], cwd=repo)
                                halt("JOURNAL_COMMIT_RECOVERY_FAILED", stderr=add_r.stderr.strip())
                            bad_staged = [
                                p for p in staged_paths(repo)
                                if p not in matched or is_under_any(p, [*pending, VIEW_REL, *ledger.LEDGER_RELS])
                            ]
                            if bad_staged:
                                run_cmd(["git", "reset", "-q", "HEAD", "--", *j_scope], cwd=repo)
                                halt("JOURNAL_SCOPE_VIOLATION", files=bad_staged)
                            cr = run_cmd(["git", "commit", "-m", f"chore(trellis): session {fin['title']}"], cwd=repo)
                            if cr.returncode != 0:
                                run_cmd(["git", "reset", "-q", "HEAD", "--", *j_scope], cwd=repo)
                                halt("JOURNAL_COMMIT_RECOVERY_FAILED", stderr=cr.stderr.strip())
                elif jst["in_journal"] and not jst["in_index"]:
                    halt("JOURNAL_HALF_WRITTEN_REPAIR_NEEDED", short_sha=work_sha[:7])
                else:
                    jr = run_cmd([
                        sys.executable, "./.trellis/scripts/add_session.py", "--title", fin["title"],
                        "--commit", work_sha, "--summary", fin["summary"], "--branch", fin["branch"],
                    ], cwd=repo)
                    if jr.returncode != 0:
                        halt("JOURNAL_FAILED", stderr=jr.stderr.strip(), stdout=jr.stdout.strip())

            jst2 = inspect_journal_state(repo, work_sha, auto_on, is_v4(state), pending)
            if not (jst2["committed"] if auto_on else (jst2["in_journal"] and jst2["in_index"])):
                halt("JOURNAL_VERIFICATION_FAILED", short_sha=work_sha[:7], state=jst2, dirty=dirty_paths(repo, state))
            if bad_post := [
                p for p in staged_paths(repo)
                if not is_under_any(p, [".trellis/workspace"]) or is_under_any(p, [*pending, VIEW_REL, *ledger.LEDGER_RELS])
            ]:
                halt("JOURNAL_SCOPE_VIOLATION", EXIT_TAMPERED, files=bad_post,
                     detail="Unexpected staged paths left in real index after journal step.")
            cur_j_head = git_out(repo, "rev-parse", "HEAD")
            if auto_on or cur_j_head != j_base:
                # B2: post-commit verification catches anything add_session.py or git hooks swept into HEAD (even when session_auto_commit=false).
                if run_cmd(["git", "merge-base", "--is-ancestor", j_base, "HEAD"], cwd=repo).returncode != 0:
                    halt("JOURNAL_SCOPE_VIOLATION", EXIT_TAMPERED, detail=f"HEAD {cur_j_head} is not a descendant of {j_base}", journal_sha=cur_j_head)
                j_committed, j_err = diff_files(repo, j_base, "HEAD")
                bad_j = [
                    p for p in (j_committed or [])
                    if not is_under_any(p, [".trellis/workspace"]) or is_under_any(p, [*pending, VIEW_REL, *ledger.LEDGER_RELS])
                ]
                if j_err or bad_j:
                    halt("JOURNAL_SCOPE_VIOLATION", EXIT_TAMPERED, files=bad_j, detail=j_err,
                         journal_sha=cur_j_head)
                fin["journal_sha"] = cur_j_head
            if rev2(state) and (probs := close_guard(repo, state, work_sha=work_sha)):
                halt("CLOSE_GUARD_FAILED", problems=probs, work_sha=work_sha)
            fin["stage"] = "done"

        reconcile_shared_meta(repo, state)
        cleanup_refs(repo, state["run_id"], task["task_uid"])
        state["head_sha"] = git_out(repo, "rev-parse", "HEAD")
        state["tasks_completed"] = int(state.get("tasks_completed", 0)) + 1
        state["stats"]["task_rounds"].append(task["round"])
        state["completed_tasks"].append({
            "task_uid": task["task_uid"], "task_ref": task_ref(task), "task_dir": task["task_dir"], "work_sha": work_sha,
            "archive_sha": fin.get("archive_sha"), "journal_sha": fin.get("journal_sha"),
            "rounds": task["round"], "completed_at": iso_now(),
        })
        if is_v4(state):
            kstep(repo, state, {"type": "terminal", "state": "PASS", "reason": "finish_task"})
            if rev2(state) and (errs := kernel.check_invariants(task)):
                _EVENTS.clear()
                halt("KERNEL_INVARIANT_VIOLATED", violations=errs)
            if rev2(state):  # after the commit is verified, before the terminal PASS state is persisted
                task["evidence_path"] = write_evidence(repo, state, "PASS")
        # B3: persist state FIRST (atomic commit point); write PASS stats row AFTER so an abort before save_state is never blocked.
        save_state(repo, state)
        flush_pending_stats(repo, state)
        if is_v4(state):
            append_stats(repo, [task_stats_row(state, "PASS")])
        payload, code = route(repo, state)
        payload["finished_task"] = state["completed_tasks"][-1]
        if rev2(state):
            payload.update(evidence_path=task.get("evidence_path"), work_sha=work_sha)
        emit(payload, code)

def is_worktree_live_for_run(repo: Path, state: dict[str, Any]) -> bool:
    """True when the run's owning git_dir is a live (non-prunable, existing or locked) worktree AND either holds its
    RepoLock right now or still holds this run's lease."""
    rinfo = state.get("repo") or {}
    raw_gdir = rinfo.get("git_dir")
    if not raw_gdir:
        return True
    target_gdir = Path(raw_gdir).resolve()
    # I4: if a foreign worktree has an active loop.py holding its wt.flock, it is live (even mid-start/mid-finish).
    if target_gdir != layout(repo)[1]:
        flock_p = target_gdir / "dev-loop" / "wt.flock"
        if flock_p.is_file():
            try:
                with open(flock_p, "r+", encoding="utf-8") as fh:
                    try:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        return True
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
    lease = read_lease_at(target_gdir / "dev-loop" / "active-run.json")
    if not lease or lease.get("run_id") != state["run_id"]:
        return False
    common = layout(repo)[0]
    r = run_cmd(["git", "worktree", "list", "--porcelain"], cwd=repo)
    if r.returncode != 0:
        return True  # fail safe: never reclaim if git worktree listing failed
    wt_gitdir_by_top: dict[Path, Path] = {}
    wt_root = common / "worktrees"
    if wt_root.is_dir():
        for gd in wt_root.iterdir():
            gf = gd / "gitdir"
            if gd.is_dir() and gf.is_file():
                try:
                    wt_gitdir_by_top[Path(gf.read_text(encoding="utf-8").strip()).parent.resolve()] = gd.resolve()
                except OSError:
                    pass
    live_gdirs: set[Path] = set()
    stanza: list[str] = []

    def finish_stanza(lines: list[str]) -> None:
        wt_path: str | None = None
        is_bare = is_prunable = is_locked = False
        for ln in lines:
            if ln.startswith("worktree "):
                wt_path = ln[len("worktree "):]
            elif ln == "bare":
                is_bare = True
            elif ln == "prunable" or ln.startswith("prunable "):
                is_prunable = True
            elif ln == "locked" or ln.startswith("locked "):
                is_locked = True
        if not wt_path or is_bare or is_prunable:
            return
        wp = Path(wt_path)
        exists = wp.is_dir()
        if not exists and not is_locked:
            return
        if exists and (gd_s := git_out(wp, "rev-parse", "--git-dir")):
            live_gdirs.add((wp / gd_s).resolve())
            return
        wpr = wp.resolve()
        if wpr in wt_gitdir_by_top:
            live_gdirs.add(wt_gitdir_by_top[wpr])
        elif wpr == common.parent.resolve():
            live_gdirs.add(common)

    for ln in r.stdout.splitlines():
        if not ln.strip():
            if stanza:
                finish_stanza(stanza)
                stanza = []
        else:
            stanza.append(ln)
    if stanza:
        finish_stanza(stanza)
    return target_gdir in live_gdirs

def reconcile_shared_meta(repo: Path, state: dict[str, Any]) -> None:
    """Reconcile any SHARED `pending` meta.json files against authoritative `state['task']['jobs']` (B4)."""
    task = state.get("task") or {}
    tuid = task.get("task_uid")
    if not tuid:
        return
    sjdir = rt_dir(repo) / state["run_id"] / tuid / "jobs"
    if not sjdir.is_dir():
        return
    for jid, job in (task.get("jobs") or {}).items():
        if job.get("status") not in ("ingested", "rejected", "stale"):
            continue
        mp = sjdir / f"{jid}.meta.json"
        if mp.is_file():
            try:
                m = json.loads(mp.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                continue
            if m.get("status") == "pending":
                m["status"] = job["status"]
                if job.get("reply_sha256"):
                    m["reply_sha256"] = job["reply_sha256"]
                atomic_json(mp, m)

def sync_view_replies_to_shared(repo: Path, state: dict[str, Any]) -> None:
    """Before deleting VIEW/<run_id>/, archive any unarchived known-job VIEW replies into SHARED marked `uningested` (B4 + I5)."""
    reconcile_shared_meta(repo, state)
    top = layout(repo)[2]
    cur = top
    for seg in Path(VIEW_REL).parts:
        cur = cur / seg
        if cur.is_symlink() or not cur.is_dir():
            return
    vroot = cur
    vroot_real = vroot.resolve()
    if not vroot_real.is_relative_to(top):
        return
    vrun = vroot / state["run_id"]
    if vrun.is_symlink() or not vrun.is_dir() or not vrun.resolve().is_relative_to(vroot_real):
        return
    cur_task = state.get("task") or {}
    cur_uid = cur_task.get("task_uid") or ""
    cur_jobs = cur_task.get("jobs") or {}
    for tdir in sorted(vrun.glob("t*")):
        if tdir.is_symlink() or not tdir.is_dir() or not tdir.resolve().is_relative_to(vroot_real):
            continue
        vjdir = tdir / "jobs"
        if vjdir.is_symlink() or not vjdir.is_dir() or not vjdir.resolve().is_relative_to(vroot_real):
            continue
        sjdir = rt_dir(repo) / state["run_id"] / tdir.name / "jobs"
        if not sjdir.is_dir():
            continue
        for vrp in sorted(vjdir.glob("*.reply.md")):
            if vrp.is_symlink() or not vrp.is_file() or not vrp.resolve().is_relative_to(vroot_real):
                continue
            jid = vrp.name[:-len(".reply.md")]
            mp = sjdir / f"{jid}.meta.json"
            known_job = (
                mp.is_file()
                or (sjdir / f"{jid}.prompt.md").is_file()
                or (tdir.name == cur_uid and jid in cur_jobs)
            )
            if not known_job:
                continue
            srp = sjdir / vrp.name
            if srp.exists():
                continue
            raw = vrp.read_bytes()
            atomic_write_bytes(srp, raw)
            if mp.is_file():
                try:
                    m = json.loads(mp.read_text(encoding="utf-8"))
                except json.JSONDecodeError:
                    continue
                if m.get("status") == "pending":
                    m["status"] = "uningested"
                    m["reply_sha256"] = sha256_hex(raw)
                    atomic_json(mp, m)

def clear_uncommitted_pass_evidence(repo: Path, run_id: str, task_uid: str) -> None:
    """Independently remove uncommitted PASS evidence.md and/or evidence.json (safe across mid-write or mid-delete crashes)."""
    ev_base = rt_dir(repo) / run_id / task_uid
    ev_md = ev_base / "evidence.md"
    if ev_md.is_file():
        try:
            with open(ev_md, "r", encoding="utf-8", errors="replace") as fh:
                first_line = fh.readline().strip()
            if first_line == "# Dev-Loop Evidence: PASS":
                ev_md.unlink()
        except OSError:
            pass
    ev_json = ev_base / "evidence.json"
    if ev_json.is_file():
        try:
            if json.loads(ev_json.read_text(encoding="utf-8")).get("verdict") == "PASS":
                ev_json.unlink()
        except (OSError, json.JSONDecodeError):
            pass

def cmd_finish_run(args: argparse.Namespace) -> None:
    if args.orphan and args.abort:
        halt("CONFLICTING_FLAGS", flags=["--orphan", "--abort"], detail="--orphan and --abort are mutually exclusive.")
    repo = git_root()
    with RepoLock(repo):
        # I4: allow `finish-run --run <id> --abort` to recover a dangling lease left by SIGKILL before initial save_state.
        if (args.abort and not (shared_dir(repo) / "runs" / f"{args.run}.json").is_file()
                and not (legacy_dir(repo) / "runs" / f"{args.run}.json").is_file()):
            with SharedLock(repo):
                if reap_dangling_start_lease(repo, only_run_id=args.run):
                    emit({"status": "OK", "action": "DONE", "run_id": args.run, "run_status": "aborted_dangling_lease",
                          "refs_cleaned": 0, "stats_rows": []})
        # I4: acquire SharedLock BEFORE load_state for `--orphan` so concurrent reclaims serialize cleanly.
        lock_ctx = SharedLock(repo) if args.orphan else None
        if lock_ctx is not None:
            lock_ctx.__enter__()
        try:
            state = load_state(repo, args.run, allow_old_rev=True)
            if is_v4(state) and not rev2(state) and state["status"] == "active" and not args.abort and not args.orphan:
                halt("POLICY_REV_UNSUPPORTED", policy_rev=state.get("policy_rev"), recovery=f"loop.py finish-run --run {args.run} --abort")
            was_active = state["status"] == "active"
            if args.orphan:
                if was_active:
                    if not is_native_layout(state) or not isinstance(state.get("repo"), dict):
                        halt("RUN_NOT_ORPHANED", detail="Legacy run resides in this worktree; use `finish-run --abort` instead.")
                    if Path(state["repo"]["common_dir"]).resolve() != layout(repo)[0]:
                        halt("REPO_IDENTITY_MISMATCH", expected=str(layout(repo)[0]), got=state["repo"].get("common_dir"))
                    if is_worktree_live_for_run(repo, state):
                        halt("RUN_NOT_ORPHANED", toplevel=state["repo"].get("toplevel"), git_dir=state["repo"].get("git_dir"))
                    task = state["task"]
                    if task.get("candidate_tree") and task["finish"]["stage"] != "done" and not task.get("evidence_ref"):
                        task["evidence_ref"] = pin_tree_ref(repo, state["run_id"], task["task_uid"], task["candidate_tree"], "refs/dev-loop-evidence")
                    if rev2(state):
                        task["evidence_path"] = write_evidence(repo, state, "ORPHANED", reason="orphaned")
                    else:
                        ep = rt_dir(repo) / state["run_id"] / task["task_uid"] / "evidence.json"
                        atomic_json(ep, {"run_id": state["run_id"], "task_uid": task["task_uid"], "task_ref": task_ref(task),
                                         "verdict": "ORPHANED", "reason": "orphaned", "candidate_tree": task.get("candidate_tree"),
                                         "pinned_ref": task.get("evidence_ref"), "base_sha": task["base_sha"]})
                        task["evidence_path"] = str(ep)
                    state["status"] = "orphaned"
                    state["finished_at"] = iso_now()
                    gdir_hash = sha256_hex(str((state.get("repo") or {}).get("git_dir") or "").encode())[:12]
                    log_event(repo, state, "orphan_reclaimed", task_ref=task_ref(task), git_dir_hash=gdir_hash)
                    reconcile_shared_meta(repo, state)
            elif was_active:
                assert_lease(repo, args.run)
                stopped = state["task"].get("terminal_state") == "STOPPED_WITH_EVIDENCE"
                if not args.abort and state["task"]["finish"]["stage"] != "done" and not stopped:
                    halt("TASK_NOT_FINISHED_USE_ABORT")
                state["status"] = "aborted" if args.abort else "stopped_with_evidence" if stopped else "completed"
                state["finished_at"] = iso_now()
            # B3: persist terminal run status BEFORE appending stats, keeping `stats_written=False` until stats are durable!
            if was_active:
                save_state(repo, state)

            cur_t = state["task"]
            if (is_v4(state) and state["status"] == "aborted"
                    and cur_t["finish"]["stage"] != "done"
                    and cur_t.get("terminal_state") != "STOPPED_WITH_EVIDENCE"):
                # B3: crash-safe cleanup of any uncommitted PASS evidence.md / evidence.json (runs on initial abort AND retries).
                clear_uncommitted_pass_evidence(repo, state["run_id"], cur_t["task_uid"])

            # B3: idempotently reconstruct task terminal stats row from persisted state (survives crash before append_stats).
            task_stats_backfill: list[dict[str, Any]] = []
            if is_v4(state):
                if cur_t["finish"]["stage"] == "done" and cur_t.get("terminal_state") == "PASS":
                    task_stats_backfill.append(task_stats_row(state, "PASS"))
                elif cur_t.get("terminal_state") == "STOPPED_WITH_EVIDENCE":
                    task_stats_backfill.append(task_stats_row(state, "STOPPED_WITH_EVIDENCE"))
                elif state["status"] == "aborted":
                    task_stats_backfill.append(task_stats_row(state, "ABORTED"))
                elif state["status"] == "orphaned":
                    task_stats_backfill.append(task_stats_row(state, "ORPHANED"))

            cleaned = cleanup_refs(repo, state["run_id"])
            pend_stats = list(state.get("pending_stats") or [])
            rows: list[dict[str, Any]] = []
            need_run_rows = not state.get("stats_written")
            if need_run_rows:
                rounds = state["stats"].get("task_rounds") or []
                avg_r = round(sum(rounds) / len(rounds), 2) if rounds else 0.0
                rows = [
                    {
                        "ts": iso_now(), "run_id": state["run_id"], "run_status": state["status"], "slot": slot,
                        **{k: st[k] for k in ("family", "model", "jobs", "scopes", "raised_important", "fixed_after_rework", "withdrawn_after_dispute", "human_waived", "unverified_dropped", "verdict_mismatch", "ingest_repairs", "hard_rejects")},
                        "mean_latency_s": round(st["latency_sum_s"] / max(1, int(st["jobs"])), 2),
                        "quota_sleeps": state["stats"].get("quota_sleeps", 0), "sleep_total_s": state["stats"].get("sleep_total_s", 0.0),
                        "tasks_done": state["tasks_completed"], "rounds_per_task": avg_r,
                    }
                    for slot, st in (state["stats"].get("slots") or {}).items()
                ] or [{"ts": iso_now(), "run_id": state["run_id"], "run_status": state["status"], "tasks_done": state["tasks_completed"], "quota_sleeps": state["stats"].get("quota_sleeps", 0)}]
                if is_v4(state):
                    council = state["stats"].get("council") or {}
                    for row in rows:
                        st = (state["stats"].get("slots") or {}).get(row.get("slot")) or {}
                        row.update({"repair_cosmetic": st.get("repair_cosmetic", 0), "repair_semantic": st.get("repair_semantic", 0)})
                        if rev2(state):
                            row.update({k: st.get(k, 0) for k in ("fixed_without_evidence", "withdrawn_without_evidence", "late_blockers")})
                        if (c := council.get(row.get("family"))) and c.get("votes"):
                            row["council_dismiss_rate"] = round(c["dismiss"] / c["votes"], 2)

            all_stats = [*pend_stats, *task_stats_backfill, *rows]
            if all_stats:
                append_stats(repo, all_stats)
            if need_run_rows or pend_stats:
                if need_run_rows:
                    state["stats_written"] = True
                if pend_stats:
                    state["pending_stats"] = []
                save_state(repo, state)
            if args.orphan:
                raw_gdir = (state.get("repo") or {}).get("git_dir")
                if raw_gdir and Path(raw_gdir).resolve() != layout(repo)[1]:
                    olp = Path(raw_gdir) / "dev-loop" / "active-run.json"
                    if (olease := read_lease_at(olp)) and olease.get("run_id") == state["run_id"]:
                        try:
                            olp.unlink()
                        except FileNotFoundError:
                            pass
            else:
                lp = active_lease_path(repo)
                if (lease := read_lease_at(lp)) and lease.get("run_id") == state["run_id"]:
                    try:
                        lp.unlink()
                    except FileNotFoundError:
                        pass
                if (is_native_layout(state) and (state.get("repo") or {}).get("git_dir") == str(layout(repo)[1])
                        and (rt_dir(repo) / "runs" / f"{state['run_id']}.json").is_file()):
                    sync_view_replies_to_shared(repo, state)
                    safe_remove_view_run(repo, state["run_id"])
            out = {"status": "OK", "action": "DONE", "run_id": state["run_id"], "run_status": state["status"], "refs_cleaned": cleaned, "stats_rows": rows}
            if state["task"].get("evidence_ref"):  # also on --abort / --orphan: the pinned evidence tree outlives the run
                out.update(preserved_evidence_ref=state["task"]["evidence_ref"], unprocessed_queue=state.get("queue") or [])
            if args.orphan and state["task"].get("evidence_path"):
                out["evidence_path"] = state["task"]["evidence_path"]
            creport: dict[str, Any] | None = None
            try:
                creport = compute_correct_report([str(rt_dir(repo))], min_count=2)
            except (OSError, ValueError, json.JSONDecodeError):
                creport = None
            if creport and (clusters := creport.get("clusters")):
                out["correct_summary"] = {"clusters_count": len(clusters), "top_clusters": clusters[:5]}
            emit(out)
        finally:
            if lock_ctx is not None:
                lock_ctx.__exit__(None, None, None)

def assert_not_terminal(task: dict[str, Any]) -> None:
    if task.get("terminal_state"):
        halt("TASK_TERMINAL", terminal_state=task["terminal_state"])

def load_v4_active(repo: Path, run_id: str) -> dict[str, Any]:
    assert_lease(repo, run_id)
    state = load_state(repo, run_id)
    if not is_v4(state):
        halt("REQUIRES_V4_RUN", schema_version=state.get("schema_version"))
    if state["status"] != "active" or state["pause"].get("active"):
        halt("RUN_NOT_ACTIVE_OR_PAUSED")
    assert_not_terminal(state["task"])
    return state

def cmd_defer(args: argparse.Namespace) -> None:
    repo = git_root()
    with RepoLock(repo):
        state = load_v4_active(repo, args.run)
        task = state["task"]
        f = next((x for x in task["findings"] if x["id"] == args.id), None)
        if not f or f["mode"] != "plan" or f["status"] != "open" or task["candidate_tree"]:
            halt("FINDING_NOT_DEFERRABLE", id=args.id, status=f and f["status"])
        if f.get("class") == "irreversible":
            halt("IRREVERSIBLE_NOT_DEFERRABLE", id=args.id)
        if policy.is_locked(f):
            halt("P2_LOCKED_NOT_DEFERRABLE", id=args.id, detail="Blockers and contract_conflict findings are resolved in the plan, never deferred")
        assert_no_pending_decision(state, f)
        verify = args.verify.strip()
        if not verify:
            halt("EMPTY_VERIFY_BY")
        if run_cmd(["sh", "-n", "-c", verify]).returncode != 0:
            halt("VERIFY_NOT_A_COMMAND", verify=verify, detail="--verify becomes a required check: it must be a shell command")
        if conflicts := pending_check_conflicts(repo, state, [{"cmd": verify, "kind": "sh"}]):
            halt("PENDING_QUEUE_CHECK_CONFLICT", conflicts=conflicts)
        kstep(repo, state, {"type": "defer", "id": f["id"], "verify_by": verify})
        srcs = task.setdefault("check_sources", {}).setdefault(verify, [])
        if f"obligation:{f['id']}" not in srcs:
            srcs.append(f"obligation:{f['id']}")
        metric(task, "obligations_deferred")
        save_state(repo, state)
        emit(*route(repo, state))

def cmd_split(args: argparse.Namespace) -> None:
    repo = git_root()
    with RepoLock(repo):
        state = load_v4_active(repo, args.run)
        task = state["task"]
        parent = task["task_dir"]
        if task["candidate_tree"] or task["finish"]["stage"] is not None:
            halt("SPLIT_AFTER_IMPLEMENTATION")
        if args.decline:
            if not (args.reason or "").strip() or not task.get("split"):
                halt("SPLIT_DECLINE_NEEDS_REASON_AND_RECOMMENDATION")
            task["split"].update(status="declined", decline_reason=args.reason.strip())
            log_event(repo, state, "split_declined", reason=args.reason.strip())
            save_state(repo, state)
            emit(*route(repo, state))
        if (task.get("split") or {}).get("status") != "recommended":
            halt("SPLIT_NOT_RECOMMENDED", split=task.get("split"))
        if task.get("split_parent"):
            halt("SPLIT_DEPTH_EXCEEDED", parent=task["split_parent"])
        if pend := [j["job_id"] for j in task["jobs"].values() if j["mode"] in ("plan", "council") and j["status"] == "pending"]:
            halt("SPLIT_PENDING_JOBS", jobs=pend, recovery="Ingest the outstanding reviews before splitting.")
        if owed := [f["id"] for f in task["findings"] if f["status"] in kernel.LIVE]:
            halt("PARENT_OBLIGATIONS_UNRESOLVED", findings=owed, recovery="Resolve or waive these before splitting; children do not inherit them.")
        proot = task_root_of(parent)
        if not proot:
            halt("SPLIT_CHILD_ROOT_MISMATCH", parent=parent)
        is_ephem = contract_mode(task) == "ephemeral"
        raw_kids = [x.strip() for x in (args.children or "").split(",") if x.strip()]
        children: list[str] = []
        for x in raw_kids:
            c = validate_task_dir(repo, x, ephemeral=(is_ephem and "/" not in x))
            if c not in children:
                children.append(c)
        if not 2 <= len(children) <= 3:
            halt("INVALID_SPLIT_CHILD_COUNT", children=children)
        scope = list((task.get("sensitive_scope") or {}).get("cli") or [])
        done = {c["task_dir"] for c in state.get("completed_tasks") or []}
        for c in children:
            if task_root_of(c) != proot:
                halt("SPLIT_CHILD_ROOT_MISMATCH", child=c, parent=parent)
            if is_under_any(c, [parent]) or is_under_any(parent, [c]) or c in done or c in state.get("queue", []):
                halt("SPLIT_CYCLE_OR_DUPLICATE", child=c)
            try:
                meta = json.loads((repo / c / "task.json").read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                halt("SPLIT_CHILD_TASK_JSON_INVALID", child=c)
            if not isinstance(meta, dict) or str(meta.get("parent") or "").strip().rstrip("/") not in (parent, Path(parent).name, task_ref(task)):
                halt("SPLIT_CHILD_PARENT_MISMATCH", child=c, parent=parent)
            if meta.get("children"):
                halt("SPLIT_DEPTH_EXCEEDED", child=c)
            if finish_mode(task) == "trellis" and ((repo / c / "design.md").is_file() or task["risk"] == "high") and compute_needs_p2(repo, c, task["risk"], state["review_policy"], True, scope)[0] and not (repo / c / "implement.md").is_file():
                halt("PLAN_INCOMPLETE", task_dir=c, missing=["implement.md"])
        total = int(state["tasks_completed"]) + len(children) + len(state.get("queue") or [])
        if total > MAX_RUN_TASKS:
            halt("SPLIT_TASK_CAP_EXCEEDED", total=total, cap=MAX_RUN_TASKS)
        auth = list(dict.fromkeys(auth_dirs(state) + (children if contract_mode(task) == "dir" else [])))
        extra_red_sp: set[str] = set()
        if rev2(state) and children:
            c0_prd, c0_err = safe_task_file(repo, children[0], "prd.md")
            c0_txt = c0_prd.read_text(encoding="utf-8", errors="replace") if (c0_prd is not None and not c0_err) else ""
            extra_red_sp = declared_untracked_red_files(repo, c0_txt, git_out(repo, "rev-parse", "HEAD"))
        check_clean_except(repo, auth, True, extra_files=extra_red_sp)
        new_queue = children[1:] + [q for q in state.get("queue") or [] if q not in children]
        child_uid = f"t{int(state.get('task_seq', 1)) + 1}"
        # Build the first child before touching state/stats/events so a failure leaves nothing behind.
        child = init_task_state(
            repo, child_uid, children[0], task["risk"], state, state["plan_author_families"],
            state["reviewer_names"], state["roles"], True, scope, run_id=state["run_id"], user_request=state.get("user_request"),
        )
        child["split_parent"] = task_ref(task)
        if task.get("roster_selection") is not None:
            child["roster_selection"] = json.loads(json.dumps(task["roster_selection"]))
        if rev2(state):
            freeze_or_halt(repo, {**state, "authorized_task_dirs": auth, "queue": new_queue, "task": child})
        for j in task["jobs"].values():
            if j["status"] == "pending":
                j["status"] = "stale"
        state["budget"]["max_tasks_per_run"] = min(MAX_RUN_TASKS, max(int(state["budget"]["max_tasks_per_run"]), total))
        state["authorized_task_dirs"] = auth
        child_refs = [derive_contract_meta(repo, c, state.get("user_request"))[1] for c in children]
        state.setdefault("splits", []).append({"parent": task_ref(task), "task_uid": task["task_uid"], "children": child_refs, "recommendation": task.get("split"), "at": iso_now()})
        for c in children[1:]:
            state.setdefault("queue_meta", {})[c] = {"split_parent": task_ref(task), "risk": task["risk"], "sensitive_cli": scope}
        # B4 + B3: reconcile parent task's SHARED meta and durably queue SPLIT stats row before switching tasks.
        reconcile_shared_meta(repo, state)
        state.setdefault("pending_stats", []).append(task_stats_row(state, "SPLIT"))
        log_event(repo, state, "split", parent=task_ref(task), children=child_refs)
        state["queue"] = new_queue
        state["task_seq"] = int(state.get("task_seq", 1)) + 1
        state["task"] = child
        log_event(repo, state, "task_start", task_ref=task_ref(child), split_parent=task_ref(task))
        save_state(repo, state)
        flush_pending_stats(repo, state)
        emit(*route(repo, state))

def cmd_ledger(args: argparse.Namespace) -> None:
    repo = git_root()
    if args.action == "list":
        emit({"status": "OK", "path": ledger.LEDGER_REL, "paths": list(ledger.LEDGER_RELS), "entries": ledger.read(repo)})
    if not args.kind or not (args.text or "").strip():
        halt("LEDGER_ADD_NEEDS_KIND_AND_TEXT", kinds=list(ledger.KINDS))
    if args.kind == "waive_class" and not args.cls:
        halt("WAIVE_CLASS_NEEDS_CLASS")
    cls = policy.normalize_class(args.cls) if args.cls else None
    if args.cls and not cls:
        halt("UNKNOWN_FINDING_CLASS", cls=args.cls, allowed=sorted(policy.CLASSES))
    if args.kind == "waive_class" and not (args.glob and all(ledger.is_exact_path(g) for g in args.glob)):
        halt("WAIVE_CLASS_NEEDS_EXACT_PATH", globs=args.glob, detail="A class waiver settles findings only for exact file paths (no * ? [).")
    if errs := [e for g in args.glob or [] if (e := policy.validate_scope_glob(g))]:
        halt("INVALID_LEDGER_GLOB", errors=errs)
    with RepoLock(repo):
        rec = ledger.append(repo, {
            "kind": args.kind, "match": {"globs": list(args.glob or []), "class": cls}, "text": args.text.strip(),
            "by": "user", "run_id": args.run, "created_at": iso_now(),
        })
    emit({"status": "OK", "entry": rec,
          "note": ("waive_class entries auto-settle findings only once committed: runs read them from the task's base_sha." if rec["kind"] in ledger.SETTLING_KINDS
                   else "dont/do entries are binding guidance in reviewer prompts (context only); they never auto-settle a finding.")})

_JOB_RE = re.compile(r"^(t\d+)-j(\d+)-(plan|code|council)-r(\d+)-(reviewer_\d+)-([a-z_]+)$")

def replay_prompt_meta(prompt: str) -> dict[str, Any]:
    g = lambda rx: (m.group(1) if (m := re.search(rx, prompt)) else None)  # noqa: E731
    diff = re.search(r"git diff --no-renames --no-ext-diff --no-textconv (\S+) ([0-9a-f]{40}) -- \. ([^\n`]*)", prompt)
    task_dirs: list[str] = []
    if diff:
        try:
            dtoks = shlex.split(diff.group(3))
        except ValueError:
            dtoks = diff.group(3).split()
        task_dirs = [t[len(":(exclude)"):] for t in dtoks if t.startswith(":(exclude)")]
    vline = g(r"Verified checks on this candidate: ([^\n]*)") or ""
    sep = "`) | implementer claims (unverified): "
    checks_seg = vline.split(sep, 1)[0] + "`)" if sep in vline else vline
    checks_inner = cm.group(1) if (cm := re.match(r"^\d+/\d+ checks passed \((.*)\)$", checks_seg)) else ""
    return {
        "task_dir": g(r"Task (?:dir|docs): `([^`]+)`"),
        "base_sha": g(r"Base: `([0-9a-f]{7,40})`") or g(r"real codebase at `([0-9a-f]{7,40})`"),
        "candidate": g(r"Candidate tree: `([0-9a-f]{40})`"),
        "from_tree": diff.group(1) if diff else None,
        "task_dirs": task_dirs,
        # Only backtick-quoted commands inside the "N/N checks passed (...)" segment are registered checks.
        "checks": re.findall(r"`([^`]+)`", checks_inner),
        "required": re.findall(r"^- \*\*([PF]\d+-\d+)\*\*", prompt, re.M),
    }

_COUNCIL_DISPUTE_SUB_RX = re.compile(r"^  - \*\*(?:Engine-verified dispute evidence|Implementer Dispute Evidence)\*\*:")


def _council_prompt_has_dispute_evidence(prompt: str, fid: str) -> bool:
    sec_m = re.search(r"^## Findings to Adjudicate\b.*$", prompt, re.M)
    if not sec_m:
        return False
    body = prompt[sec_m.end():]
    hdr = f"- **{fid}**"
    in_entry = False
    for ln in body.splitlines():
        if ln.startswith("## "):
            break
        if ln.startswith("- **"):
            if in_entry:
                break
            if ln == hdr or ln.startswith(hdr + " "):
                in_entry = True
            continue
        if in_entry and _COUNCIL_DISPUTE_SUB_RX.match(ln):
            return True
    return False


def replay_task(
    repo: Path, git_ok: bool, jobs: list[tuple[re.Match[str], Path]], sensitive_globs: list[str], threshold: int,
    state_jobs: dict[str, dict[str, Any]] | None = None,
    *,
    task_events: list[dict[str, Any]] | None = None,
    task_state: dict[str, Any] | None = None,
    user_request: dict[str, Any] | None = None,
    non_author_reviewers: int = 2,
    review_policy: dict[str, Any] | None = None,
    is_active_task: bool = False,
    is_v4_rev2: bool = True,
) -> dict[str, Any]:
    """Re-score one historical task's replies under v3 (as ingested) and v4 policy. Read-only."""
    v3_open: dict[str, dict[str, Any]] = {}
    v4_open: dict[str, dict[str, Any]] = {}
    v4_all: dict[str, dict[str, Any]] = {}
    v4_round_open_counts: dict[str, int] = {}
    nums: dict[str, int] = {}
    v4_nums: dict[str, int] = {}
    v4_to_v3: dict[str, str] = {}
    rows: list[dict[str, Any]] = []
    regress: list[dict[str, Any]] = []
    open_at_round: dict[int, list[str]] = {}
    res: dict[str, Any] = {"jobs": 0, "unparsable": 0, "plan_r2_jobs": 0, "max_code_round": 0}
    degraded: set[str] = set()
    sjobs = state_jobs or {}
    tstate = task_state or {}
    if task_events is None and any(f.get("status") == "accepted_dispute" for f in (tstate.get("findings") or [])):
        degraded.add("missing_event_log")
    has = lambda rev, p: git_ok and bool(rev) and git_has(repo, rev, p)  # noqa: E731
    verified_jobs: list[tuple[re.Match[str], Path, bytes, dict[str, Any] | None]] = []
    for m, reply in jobs:
        jid = m.group(0)
        meta_p = reply.with_name(reply.name.replace(".reply.md", ".meta.json"))
        jm = json.loads(meta_p.read_text(encoding="utf-8")) if meta_p.is_file() else None
        sj = sjobs.get(jid)
        if jm is not None:
            eff_status = jm.get("status")
            # B4 read-only reconciliation: if crash happened after save_state and before meta.json update, honor state.
            if eff_status == "pending" and sj and sj.get("status") in ("ingested", "rejected"):
                eff_status = sj["status"]
            if eff_status != "ingested":
                continue  # the run never acted on this reply
        raw_bytes = reply.read_bytes()
        exp_sha = (sj or {}).get("reply_sha256") or (jm or {}).get("reply_sha256")
        if exp_sha and sha256_hex(raw_bytes) != exp_sha:
            degraded.add("reply_digest_mismatch")
        else:
            verified_jobs.append((m, reply, raw_bytes, jm))
    if "reply_digest_mismatch" in degraded:
        # B4: fail closed for the entire task — skipping one reply would renumber F<r>-<n>/P<r>-<n> IDs and misapply later dispositions.
        return {
            **res, "findings": [], "regression_only": [], "degraded": sorted(degraded),
            "p2_halt_before": False, "p2_open_before": [], "p2_halt_after": False,
            "p2_council_after": [], "p2_decide_after": [], "p2_deferred_after": [], "p2_carried_after": [], "p2_stopped_after": [],
            "p4_halt_before": False, "p4_open_before": [], "p4_halt_after": False,
            "p4_council_after": [], "p4_stopped_after": [], "p4_auto_extended_after": False,
        }

    ur_obj = user_request or {}
    ur_lines = len(str(ur_obj.get("text") or "").splitlines()) if ur_obj.get("status") == "given" else 0
    task_risk = str(tstate.get("risk") or "normal")
    split_rec = bool((tstate.get("split") or {}).get("status") == "recommended" and (tstate.get("contract_mode") or "dir") != "goal")
    quorum_err = "INSUFFICIENT_COUNCIL_QUORUM" if non_author_reviewers < 2 else None
    need_council_votes = max(2, non_author_reviewers)
    rpol = review_policy or {}
    high_base = min(MAX_ROUNDS_HARD_CAP, max(1, int(rpol.get("max_code_review_rounds", MAX_ROUNDS_HARD_CAP))))
    base_r = (
        min(high_base, max(1, int(rpol["normal_max_code_review_rounds"])))
        if (is_v4_rev2 and task_risk != "high" and rpol.get("normal_max_code_review_rounds") is not None)
        else high_base
    )
    auto_cap = max(base_r, min(6, int(rpol.get("max_auto_blocker_rounds", 4))))
    c_enabled = task_risk == "high" or bool(rpol.get("normal_council_enabled", False))
    has_code_jobs = any(m.groups()[2] == "code" for m, _, _, _ in verified_jobs)
    state_expected_council_slots: dict[str, set[str]] = {
        str(fx["id"]): set(fx["council_slots"])
        for fx in (tstate.get("findings") or [])
        if isinstance(fx, dict) and fx.get("id") and fx.get("council_slots")
    }
    state_council_triggers: dict[str, str] = {
        str(fx["id"]): str(fx["council_trigger"])
        for fx in (tstate.get("findings") or [])
        if isinstance(fx, dict) and fx.get("id") and fx.get("council_trigger")
    }
    state_findings: list[dict[str, Any]] = [
        fx for fx in (tstate.get("findings") or [])
        if isinstance(fx, dict) and fx.get("id")
    ]
    used_state_ids: set[str] = set()
    prompt_summaries_cache: dict[str, str] | None = None
    event_council_triggers: dict[str, str] = {}

    ev_list = list(task_events or [])
    ingest_idx: dict[str, int] = {}
    ingest_added: dict[str, list[str]] = {}
    for idx_e, ev in enumerate(ev_list):
        if ev.get("kind") == "ingest" and ev.get("job_id") and ev["job_id"] not in ingest_idx:
            jid_e = str(ev["job_id"])
            ingest_idx[jid_e] = idx_e
            if isinstance(ev.get("added"), list):
                ingest_added[jid_e] = [str(x) for x in ev["added"] if isinstance(x, str)]
    all_live_ids: set[str] = {aid for aids in ingest_added.values() for aid in aids} | {str(fx["id"]) for fx in state_findings}
    ev_cursor = 0
    cur_phase = "plan"
    cur_code_round = 0
    last_task_dir = str(tstate.get("task_dir") or "")
    cand_by_round: dict[int, str] = {}
    p2_snap: dict[str, Any] | None = None
    p4_auto_extended_any = False
    last_round_auto_extended = False
    replay_auto_rounds = 0
    replay_extensions = 0
    replay_council_rw = 0
    code_open_v3_at_cap: list[str] | None = None
    max_plan_round_by_slot: dict[str, int] = {}
    council_round_by_fid: dict[str, int] = {}

    def _eff_max_rounds() -> int:
        return base_r + replay_extensions + replay_council_rw + min(max(0, auto_cap - base_r), replay_auto_rounds)

    def _council_complete(f_rec: dict[str, Any]) -> bool:
        cv = f_rec.get("council_votes") or {}
        if not cv:
            return False
        exp = state_expected_council_slots.get(str(f_rec.get("id") or ""))
        if exp:
            return exp <= set(cv)
        return len(cv) >= need_council_votes

    def _settle_councils(target_phase: str | None = None) -> None:
        nonlocal replay_council_rw
        code_upheld_at_cap = False
        for f_rec in list(v4_all.values()):
            cv = f_rec.get("council_votes")
            if not cv or f_rec.get("_council_settled_in_replay"):
                continue
            cph = f_rec.get("council_phase", "code")
            if target_phase and cph != target_phase:
                continue
            if not _council_complete(f_rec):
                continue
            f_rec["council_ran"] = True
            f_slot = f_rec.get("slot")
            f_vote = cv.get(f_slot) if f_slot else None
            filer_retracted = bool(
                f_slot
                and isinstance(f_vote, dict)
                and policy.normalize_vote(f_vote.get("vote")) == "dismiss"
            )
            o = policy.council_decide(
                f_rec.get("severity") or "important",
                f_rec.get("class"),
                [v["vote"] for v in cv.values()],
                cph,
                carried=bool(f_rec.get("carry_to_p4")),
                filer_retracted=filer_retracted,
            )
            f_rec["council_outcome"] = o
            f_rec["_council_settled_in_replay"] = True
            if o == "withdrawn":
                f_rec["status"] = "withdrawn"
                v4_open.pop(f_rec["id"], None)
            elif o == "deferred" and cph != "plan":
                f_rec["status"] = "council_settled"
                v4_open.pop(f_rec["id"], None)
            elif o == "split":
                f_rec["council_split"] = True
                if cph != "plan" and is_v4_rev2 and f_rec.get("severity") != "blocker":
                    f_rec["status"] = "council_settled"
                    v4_open.pop(f_rec["id"], None)
                else:
                    f_rec["needs_decision"] = "council_split"
            rework_os = ("upheld", "blocking") if is_v4_rev2 else ("upheld", "split", "blocking")
            if cph != "plan" and o in rework_os and cur_code_round >= _eff_max_rounds():
                code_upheld_at_cap = True
        if (
            not ev_list
            and code_upheld_at_cap
            and replay_council_rw < 1
            and not any(x.get("severity") == "blocker" for x in v4_open.values() if x["mode"] == "code")
            and kernel.budget_left({"budgets": {"council_rework": replay_council_rw}}, "council_rework", rpol.get("council_rework_budget")) > 0
        ):
            replay_council_rw = 1

    def _apply_approvals_until(limit_idx: int) -> None:
        nonlocal ev_cursor, replay_extensions, replay_council_rw
        while ev_cursor < limit_idx and ev_cursor < len(ev_list):
            ev = ev_list[ev_cursor]
            ev_cursor += 1
            if ev.get("kind") == "kernel" and ev.get("event") == "budget_consumed" and ev.get("budget") == "council_rework":
                replay_council_rw = max(replay_council_rw, min(1, int(ev.get("used") or 1)))
                continue
            if ev.get("kind") == "council_open_trigger" and ev.get("id") and ev.get("trigger"):
                event_council_triggers[str(ev["id"])] = str(ev["trigger"])
                continue
            if ev.get("kind") != "approve":
                continue
            for t in ev.get("targets") or []:
                if not isinstance(t, str):
                    continue
                if t.startswith("dispute:"):
                    fid = t.split(":", 1)[1]
                    v3_open.pop(v4_to_v3.get(fid, fid), None)
                    v4_open.pop(fid, None)
                    if fid in v4_all:
                        v4_all[fid]["status"] = "accepted_dispute"
                        if cur_phase == "code" and cur_code_round >= 1:
                            v4_all[fid]["waived_in_code_round"] = cur_code_round
                elif t.startswith("rework:"):
                    fid = t.split(":", 1)[1]
                    if fid in v4_all:
                        if v4_all[fid].get("status") in ("recheck_failed", "ledger_reopened"):
                            v4_all[fid]["status"] = "open"
                            v4_all[fid]["needs_decision"] = None
                            v4_open[fid] = v4_all[fid]
                        elif v4_all[fid].get("needs_decision") in ("council_split", "plan_risk_upheld"):
                            v4_all[fid]["needs_decision"] = None
                elif t.startswith("extend:"):
                    replay_extensions = 1
                    for fx in v4_open.values():
                        if fx.get("needs_decision") == "council_split":
                            fx["needs_decision"] = None

    def _is_p2_job(j: dict[str, Any]) -> bool:
        m_j = j.get("mode")
        if m_j == "plan":
            return True
        if m_j == "council":
            return j.get("council_phase") == "plan" or str(j.get("fingerprint") or "").startswith("plan")
        return False

    def _p2_rework_still_open(non_def: list[dict[str, Any]]) -> bool:
        if is_active_task and not has_code_jobs and not tstate.get("p2_credential") and not tstate.get("candidate_tree"):
            if any(_is_p2_job(j) and j.get("status") == "pending" for j in sjobs.values()):
                return True
            tslots = tstate.get("slots") or {}
            for f in non_def:
                st_s = tslots.get(f.get("slot") or "") or {}
                if int(st_s.get("p2_round", 0)) < int(st_s.get("p2_round_cap", 2)):
                    return True
                if tslots and p2_rework_eligible(tstate, f):
                    return True
        if not has_code_jobs and not tstate.get("p2_credential") and is_v4_rev2:
            for f in non_def:
                if f.get("council_ran") and not f.get("council_split"):
                    c_rnd = council_round_by_fid.get(f["id"], 2)
                    if max_plan_round_by_slot.get(str(f.get("slot") or ""), 0) <= c_rnd:
                        return True
        tslots = tstate.get("slots") if isinstance(tstate.get("slots"), dict) else {}
        shared_spent = (
            any(r >= 3 for r in max_plan_round_by_slot.values())
            or (bool(tslots) and int(tstate.get("p2_split_rework_used") or 0) >= 1)
        )
        for f in non_def:
            if f.get("council_ran") and f.get("council_split") and f.get("council_trigger") == "p2_residual":
                f_slot = str(f.get("slot") or "")
                s_round = max_plan_round_by_slot.get(f_slot, 0)
                s_cap = int((tslots.get(f_slot) or {}).get("p2_round_cap", 2)) if f_slot in tslots else max(2, s_round)
                if not shared_spent or s_round < s_cap:
                    return True
        return False

    def _is_replay_irrev_hard_stop(f_rec: dict[str, Any]) -> bool:
        if f_rec.get("class") != "irreversible":
            return False
        if f_rec.get("council_ran") and _has_uphold_vote(f_rec):
            return True
        return task_risk == "high" and (bool(f_rec.get("residual_error")) or bool(quorum_err))

    def _snapshot_p2() -> None:
        nonlocal p2_snap
        if p2_snap is not None:
            return
        _settle_councils("plan")
        p_v3 = [f["id"] for f in v3_open.values() if f["mode"] == "plan"]
        p_v4 = [f for f in v4_open.values() if f["mode"] == "plan"]
        p2_deferred = [f["id"] for f in p_v4 if policy.p2_residual(f) == "defer"]
        non_def = [f for f in p_v4 if policy.p2_residual(f) != "defer"]
        p2_carried: list[str] = []
        p2_council: list[str] = []
        p2_decide: list[str] = []
        p2_stopped: list[str] = []
        if res["plan_r2_jobs"] > 0 and non_def and not _p2_rework_still_open(non_def):
            cand_carry: list[dict[str, Any]] = []
            for f in non_def:
                if policy.p2_residual(f) == "council" and not f.get("council_ran") and not f.get("council_votes"):
                    if not c_enabled:
                        f["residual_error"] = "NORMAL_COUNCIL_DISABLED"
                    elif quorum_err:
                        f["residual_error"] = quorum_err
                if policy.p2_can_carry_to_p4(
                    f, task_dir=last_task_dir, request_lines=ur_lines, risk=task_risk,
                    split_recommended=split_rec, allow_split_carry=True,
                )[0]:
                    cand_carry.append(f)
            if len(cand_carry) == len(non_def):
                for f in cand_carry:
                    f["carry_to_p4"] = True
                    p2_carried.append(f["id"])
            else:
                p2_council = [f["id"] for f in non_def if c_enabled and policy.p2_residual(f) == "council" and not f.get("residual_error")]
                rem = [f for f in non_def if f["id"] not in p2_council]
                p2_decide = [f["id"] for f in rem if _is_replay_irrev_hard_stop(f)] if is_v4_rev2 else [f["id"] for f in rem]
                p2_stopped = [f["id"] for f in rem if f["id"] not in p2_decide]
        else:
            p2_council = [f["id"] for f in non_def if c_enabled and policy.p2_residual(f) == "council"]
            rem = [f for f in non_def if f["id"] not in p2_council]
            p2_decide = [f["id"] for f in rem if _is_replay_irrev_hard_stop(f)] if is_v4_rev2 else [f["id"] for f in rem]
            p2_stopped = [f["id"] for f in rem if f["id"] not in p2_decide]
        p2_irrev_council = any(f.get("class") == "irreversible" for f in non_def if f["id"] in p2_council)
        p2_snap = {
            "p2_halt_before": bool(res["plan_r2_jobs"] and p_v3),
            "p2_open_before": p_v3,
            "p2_halt_after": bool(p2_decide or p2_irrev_council) if is_v4_rev2 else bool(p2_council or p2_decide),
            "p2_council_after": p2_council,
            "p2_decide_after": p2_decide,
            "p2_deferred_after": p2_deferred,
            "p2_carried_after": p2_carried,
            "p2_stopped_after": p2_stopped,
        }

    def _finalize_code_round(r_done: int) -> None:
        nonlocal p4_auto_extended_any, last_round_auto_extended, replay_auto_rounds, code_open_v3_at_cap
        if r_done <= 0:
            return
        _settle_councils("code")
        open_cnt = sum(1 for x in v4_open.values() if x["mode"] == "code" or x.get("carry_to_p4"))
        v4_round_open_counts[str(r_done)] = open_cnt
        if r_done == base_r and code_open_v3_at_cap is None:
            code_open_v3_at_cap = [f["id"] for f in v3_open.values() if f["mode"] == "code"]
        last_round_auto_extended = False
        eff_cap = _eff_max_rounds()
        round_pending = is_active_task and any(
            j.get("mode") == "code" and int(j.get("round") or 0) == r_done and j.get("status") == "pending"
            for j in sjobs.values()
        )
        if r_done >= eff_cap and not round_pending and "missing_event_log" not in degraded:
            auto_ok = policy.p4_auto_round_ok(
                list(v4_all.values()),
                r_done,
                v4_round_open_counts,
                candidate_tree=cand_by_round.get(r_done),
                base_rounds=base_r,
                max_auto_rounds=auto_cap,
                auto_rounds_used=replay_auto_rounds,
            )[0]
            if auto_ok:
                replay_auto_rounds += 1
                p4_auto_extended_any = True
                last_round_auto_extended = True

    for m, reply, raw_bytes, jm in verified_jobs:
        jid = m.group(0)
        _tuid, _seq, mode, rnd_s, slot, scope = m.groups()
        rnd = int(rnd_s)
        ev_idx = ingest_idx.get(jid)
        if mode == "code" and cur_phase == "plan":
            _snapshot_p2()
            if ev_idx is not None:
                _apply_approvals_until(ev_idx)
            cur_phase = "code"
        elif mode == "code" and cur_code_round >= 1 and rnd > cur_code_round:
            if ev_idx is not None:
                _apply_approvals_until(ev_idx)
            _finalize_code_round(cur_code_round)
            cur_code_round = rnd
        else:
            if mode != "council":
                _settle_councils(cur_phase)
            if ev_idx is not None:
                _apply_approvals_until(ev_idx)

        text = raw_bytes.decode("utf-8", errors="replace")
        prompt_p = reply.with_name(reply.name.replace(".reply.md", ".prompt.md"))
        if jm is None:
            degraded.add("prompt_parse")
            meta = replay_prompt_meta(prompt_p.read_text(encoding="utf-8", errors="replace") if prompt_p.is_file() else "")
            auth_tdirs = meta["task_dirs"] or [meta["task_dir"] or ""]
            p4_tdirs = list(auth_tdirs)
        else:  # rev2 jobs carry their real filters: auth dirs (even an empty list), p4_task_dirs, diffs and required checks
            meta = {"task_dir": jm["task_dir"], "base_sha": jm["base_sha"], "candidate": jm["fingerprint"], "from_tree": jm["from_tree"],
                    "checks": [c["cmd"] for c in jm.get("required_checks") or []], "required": jm.get("required_ids") or []}
            auth_tdirs = list(jm.get("auth_dirs") or [])
            p4_tdirs = list(jm["p4_task_dirs"]) if "p4_task_dirs" in jm else list(auth_tdirs)
        if meta["task_dir"]:
            last_task_dir = meta["task_dir"]
        res["jobs"] += 1
        obj, _ = extract_last_json(text, mode) if text.strip() else (None, False)
        if obj is None:
            res["unparsable"] += 1
            continue
        if mode == "council":
            if isinstance(obj.get("votes"), dict):
                c_ph = "plan" if str(meta["candidate"] or "").startswith("plan") or cur_phase == "plan" else "code"
                req_ids_known = jm is not None or prompt_p.is_file()
                req_ids = set(meta.get("required") or [])
                prompt_txt: str | None = None
                for fid, raw_v in obj["votes"].items():
                    if req_ids_known and fid not in req_ids:
                        continue
                    nv = policy.normalize_vote(raw_v.get("vote") if isinstance(raw_v, dict) else raw_v)
                    if nv is None or fid not in v4_all:
                        continue
                    f_rec = v4_all[fid]
                    f_rec.setdefault("council_votes", {})[slot] = {"vote": nv}
                    f_rec["council_phase"] = c_ph
                    trig = event_council_triggers.get(fid) or state_council_triggers.get(fid)
                    if trig is None and prompt_p.is_file():
                        if prompt_txt is None:
                            prompt_txt = prompt_p.read_text(encoding="utf-8", errors="replace")
                        if _council_prompt_has_dispute_evidence(prompt_txt, fid):
                            trig = "dispute"
                    if trig is None and c_ph == "plan" and res["plan_r2_jobs"] > 0 and rnd >= 2:
                        trig = "p2_residual"
                    if trig is not None:
                        f_rec["council_trigger"] = trig
                    if c_ph == "plan":
                        council_round_by_fid[fid] = rnd
                    f_rec.pop("_council_settled_in_replay", None)
            continue
        if mode == "plan":
            if scope != "recheck":
                max_plan_round_by_slot[slot] = max(max_plan_round_by_slot.get(slot, 0), rnd)
            if rnd >= 2:
                res["plan_r2_jobs"] += 1
        if mode == "code":
            res["max_code_round"] = max(res["max_code_round"], rnd)
            cur_code_round = max(cur_code_round, rnd)
            if meta["candidate"]:
                cand_by_round[rnd] = meta["candidate"]
            open_at_round.setdefault(rnd, [f["file"] for f in v4_open.values() if f["mode"] == "code" or f.get("carry_to_p4")])
        disp = obj.get("dispositions") if isinstance(obj.get("dispositions"), dict) else {}
        for fid in meta["required"]:
            v = disp.get(fid)
            st = DISP_MAP.get(str((v.get("status") if isinstance(v, dict) else v) or "").strip().lower().replace("-", "_").replace(" ", "_"), "still_open")
            if st in ("fixed", "withdrawn"):
                v3_open.pop(v4_to_v3.get(fid, fid), None)
                v4_open.pop(fid, None)
                if fid in v4_all:
                    v4_all[fid]["status"] = "withdrawn" if (st == "withdrawn" or scope == "recheck") else "closed"
                    if mode == "code" and scope != "recheck":
                        v4_all[fid]["closed_in_code_round"] = rnd
                        v4_all[fid]["closed_on_tree"] = meta["candidate"]
            elif fid in v4_all:
                if scope == "recheck":
                    v4_all[fid]["status"] = "recheck_failed"
                elif mode == "code":
                    v4_all[fid]["still_open_rounds"] = sorted({*(int(x) for x in (v4_all[fid].get("still_open_rounds") or [])), rnd})
        task_dir = meta["task_dir"] or ""
        cand, base = meta["candidate"], meta["base_sha"]
        product: set[str] | None = None
        rework: set[str] | None = None
        if mode == "code" and jm is not None and jm.get("product_diff") is not None:
            product = set(jm["product_diff"])
            rework = set(jm["rework_files"]) if jm.get("rework_files") is not None else None
        if mode == "code" and git_ok:
            if (cand and run_cmd(["git", "cat-file", "-e", cand], cwd=repo).returncode != 0) or (
                    base and run_cmd(["git", "cat-file", "-e", base], cwd=repo).returncode != 0):
                degraded.add("missing_objects")
        if mode == "code" and git_ok and cand and base and product is None:
            files, _e = diff_files(repo, f"{base}^{{tree}}", cand)
            product = {p for p in files if not is_under_any(p, auth_tdirs)} if files is not None else None
            rfiles, _e = diff_files(repo, meta["from_tree"] or f"{base}^{{tree}}", cand)
            rework = set(rfiles) if rfiles is not None else None
            if files is None or rfiles is None:
                degraded.add("missing_objects")
        found_blocking = False
        prefix = f"{'P' if mode == 'plan' else 'F'}{rnd}-"
        job_v4_recs: list[tuple[dict[str, Any], str, int]] = []
        for it in obj.get("new") or []:
            if not isinstance(it, dict):
                continue
            raw_sev = str(it.get("severity") or "").strip().lower()
            v3_sev = SEV_MAP.get(raw_sev or "important") or "important"
            summary = str(it.get("summary") or it.get("title") or "").strip()
            fpath = str(it.get("file") or "").strip()
            if v3_sev not in BLOCKING_SEV or not (fpath or (mode == "plan" and summary)):
                continue
            nums[prefix] = nums.get(prefix, 0) + 1
            v3_fid = f"{prefix}{nums[prefix]}"
            ftext = lambda *keys: next((it[k].strip() for k in keys if isinstance(it.get(k), str) and it[k].strip()), "")  # noqa: E731
            v4_sev_raw = ftext("severity").lower()
            v4_fpath = policy.resolve_plan_path(ftext("file"), task_dir) if mode == "plan" else policy.norm_path(ftext("file"))
            scenario = ftext("failure_scenario") if "failure_scenario" in it else ftext("scenario", "impact")
            rec: dict[str, Any] = {
                "id": v3_fid, "mode": mode, "round": rnd, "scope": scope, "slot": slot, "severity": SEV_MAP.get(v4_sev_raw),
                "file": v4_fpath or (policy.resolve_plan_path(fpath, task_dir) if mode == "plan" else policy.norm_path(fpath)),
                "summary": summary, "failure_scenario": scenario, "class": policy.normalize_class(it.get("class")),
                "evidence_ref": it.get("evidence_ref") if isinstance(it.get("evidence_ref"), str) else None,
                "caller_of": policy.norm_path(ftext("caller_of")) or None, "line": it.get("line"),
                "verify_by": ftext("verify_by") or None, "status": "open",
            }
            v3_open[v3_fid] = {**rec}
            found_blocking = True
            if not v4_sev_raw or rec["severity"] is None or not v4_fpath or not scenario:
                decision, reason = "unverified_dropped", "missing_severity" if not v4_sev_raw else "unknown_severity" if rec["severity"] is None else "missing_file" if not v4_fpath else "missing_failure_scenario"
            elif mode == "plan":
                # No historical plan snapshots: assume every contract doc changed in R2 (conservative = more blocking).
                changed = {f"{task_dir}/{n}": set() for n in policy.P2_CONTRACT_DOCS}
                decision, reason = policy.p2_decide(rec, task_dir=task_dir, rnd=rnd, base_has=lambda p: has(base, p), changed=changed, request_lines=max(ur_lines, 9999 if not ur_obj else 0))
                if reason == "class_not_blocking" and "class" not in it:
                    reason = "legacy_missing_class"  # v3 prompts never asked for `class`: counterfactual, not structural
            elif product is None:
                decision, reason = "blocking", "git_unavailable_fail_closed"
            else:
                decision, rec["severity"], reason = policy.p4_decide(
                    rec, rnd=rnd, scope=scope, product_diff=product, rework_changed=rework, task_dirs=p4_tdirs,
                    registered_checks=meta["checks"], cand_has=lambda p: has(cand, p))
            rows.append({k: rec[k] for k in ("id", "mode", "round", "scope", "slot", "severity", "file", "summary")} | {"v4": decision, "reason": reason})
            if decision == "blocking":
                job_v4_recs.append((rec, v3_fid, len(rows) - 1))

        if job_v4_recs:
            def _bump_v4(fid_s: str, pfx: str) -> None:
                if fid_s.startswith(pfx) and fid_s[len(pfx):].isdigit():
                    v4_nums[pfx] = max(v4_nums.get(pfx, 0), int(fid_s[len(pfx):]))

            def _alloc_v4(pfx: str, reserved: set[str]) -> str:
                n = v4_nums.get(pfx, 0) + 1
                while (cand_id := f"{pfx}{n}") in v4_all or cand_id in reserved:
                    n += 1
                v4_nums[pfx] = n
                return cand_id

            def _match_state_fid(r_obj: dict[str, Any], allowed: set[str] | None, *, strict: bool) -> str | None:
                for fx in state_findings:
                    fxid = str(fx["id"])
                    if fxid in used_state_ids or fxid in v4_all:
                        continue
                    if allowed is not None and fxid not in allowed:
                        continue
                    if fx.get("mode") != r_obj["mode"] or int(fx.get("round") or 0) != int(r_obj["round"]):
                        continue
                    if fx.get("slot") != r_obj["slot"] or fx.get("file") != r_obj["file"]:
                        continue
                    if strict and _single_line(fx.get("summary", "")) != _single_line(r_obj["summary"]):
                        continue
                    if not strict and (fx.get("severity") != r_obj["severity"] or fx.get("class") != r_obj["class"]):
                        continue
                    used_state_ids.add(fxid)
                    return fxid
                return None

            def _prompt_summary_map() -> dict[str, str]:
                nonlocal prompt_summaries_cache
                if prompt_summaries_cache is not None:
                    return prompt_summaries_cache
                pmap: dict[str, str] = {}
                for _, rep_p, _, _ in verified_jobs:
                    pp = rep_p.with_name(rep_p.name.replace(".reply.md", ".prompt.md"))
                    if not pp.is_file():
                        continue
                    for pm in re.finditer(r"^- \*\*([PF]\d+-\d+)\*\* \([^)]*\): (.+)$", pp.read_text(encoding="utf-8", errors="replace"), re.M):
                        pmap.setdefault(pm.group(1), _single_line(pm.group(2)))
                prompt_summaries_cache = pmap
                return pmap

            assigned: list[str | None] = [None] * len(job_v4_recs)
            if jid in ingest_added:
                added_ids = [aid for aid in ingest_added[jid] if aid not in v4_all]
                if len(added_ids) == len(job_v4_recs):
                    assigned = list(added_ids)
                    used_state_ids.update(added_ids)
                elif added_ids:
                    rem_added = list(added_ids)
                    # Phase 1: strict state match across all candidates before any loose match.
                    for idx_r, (rec_i, _, _) in enumerate(job_v4_recs):
                        if mid := _match_state_fid(rec_i, set(rem_added), strict=True):
                            assigned[idx_r] = mid
                            rem_added.remove(mid)
                    # Phase 2: prompt summary match across remaining unmatched candidates.
                    if rem_added:
                        pmap = _prompt_summary_map()
                        for idx_r, (rec_i, _, _) in enumerate(job_v4_recs):
                            if assigned[idx_r] is not None:
                                continue
                            s_line = _single_line(rec_i["summary"])
                            hit = next((aid for aid in rem_added if pmap.get(aid) == s_line), None)
                            if hit:
                                assigned[idx_r] = hit
                                rem_added.remove(hit)
                                used_state_ids.add(hit)
                    # Phase 3: loose state match only after all strict & prompt matches settle.
                    if rem_added:
                        for idx_r, (rec_i, _, _) in enumerate(job_v4_recs):
                            if assigned[idx_r] is not None:
                                continue
                            if mid := _match_state_fid(rec_i, set(rem_added), strict=False):
                                assigned[idx_r] = mid
                                rem_added.remove(mid)
                    unmatched_idx = [i for i, a in enumerate(assigned) if a is None]
                    if rem_added and len(unmatched_idx) == len(rem_added):
                        for idx_r, aid in zip(unmatched_idx, rem_added):
                            assigned[idx_r] = aid
                            used_state_ids.add(aid)
                for idx_r, (rec_i, _, _) in enumerate(job_v4_recs):
                    if assigned[idx_r] is None:
                        assigned[idx_r] = _alloc_v4(prefix, all_live_ids)
            if jid not in ingest_added:
                for strict_pass in (True, False):
                    for idx_r, (rec_i, _, _) in enumerate(job_v4_recs):
                        if assigned[idx_r] is None:
                            assigned[idx_r] = _match_state_fid(rec_i, None, strict=strict_pass)
                for idx_r, (rec_i, _, _) in enumerate(job_v4_recs):
                    if assigned[idx_r] is None:
                        assigned[idx_r] = _alloc_v4(prefix, all_live_ids)

            for (rec_i, v3_fid_i, row_idx), v4_fid in zip(job_v4_recs, assigned):
                assert v4_fid is not None
                _bump_v4(v4_fid, prefix)
                rec_i["id"] = v4_fid
                rows[row_idx]["id"] = v4_fid
                v4_open[v4_fid] = rec_i
                v4_all[v4_fid] = rec_i
                v4_to_v3[v4_fid] = v3_fid_i
        if mode == "code" and scope == "regression_only":
            files, err = diff_files(repo, meta["from_tree"], cand) if git_ok else (None, "git unavailable")
            files = product_files(files, auth_tdirs, meta["checks"])
            delta, err2 = diff_line_delta(repo, meta["from_tree"], cand, auth_tdirs) if files is not None else (None, err)
            if git_ok and (err or err2):
                degraded.add("missing_objects")
            trig = policy.impact_triggers(files, delta, open_at_round.get(rnd, []), sensitive_globs, threshold, err or err2)
            regress.append({"job": m.group(0), "historical_blocking_findings": found_blocking, "v4_skip": not trig, "triggers": trig})

    if cur_phase == "plan":
        _snapshot_p2()
        _apply_approvals_until(len(ev_list))
    else:
        _apply_approvals_until(len(ev_list))
        _finalize_code_round(cur_code_round)
    assert p2_snap is not None
    code_open_v3 = [f["id"] for f in v3_open.values() if f["mode"] == "code"]
    code_open_v4 = [f for f in v4_open.values() if f["mode"] == "code" or f.get("carry_to_p4")]
    at_cap = res["max_code_round"] >= base_r
    v3_cap_ids = code_open_v3_at_cap if (code_open_v3_at_cap is not None and res["max_code_round"] > base_r) else code_open_v3
    p4_at_eff_cap = res["max_code_round"] >= _eff_max_rounds()
    p4_council_after: list[str] = []
    p4_stopped_after: list[str] = []
    if not at_cap or not p4_at_eff_cap or last_round_auto_extended or not code_open_v4:
        p4_halt_after = False
    elif is_v4_rev2:
        p4_crit = [
            f for f in code_open_v4
            if f["severity"] == "blocker" or f.get("needs_decision") or f.get("council_split") or f.get("carry_to_p4")
        ]
        p4_fresh = [f["id"] for f in code_open_v4 if not f.get("council_ran")]
        if not p4_crit and p4_fresh and c_enabled and not quorum_err:
            p4_council_after = p4_fresh
        else:
            p4_stopped_after = [f["id"] for f in code_open_v4]
        p4_halt_after = False
    else:
        p4_halt_after = bool(any(f["severity"] == "blocker" or f.get("carry_to_p4") for f in code_open_v4))
        if not p4_halt_after:
            p4_council_after = [f["id"] for f in code_open_v4]
    return {
        **res, "findings": rows, "regression_only": regress, "degraded": sorted(degraded),
        **p2_snap,
        "p4_halt_before": bool(at_cap and v3_cap_ids), "p4_open_before": v3_cap_ids,
        "p4_halt_after": p4_halt_after,
        "p4_council_after": p4_council_after,
        "p4_stopped_after": p4_stopped_after,
        "p4_auto_extended_after": p4_auto_extended_any,
    }

def cmd_replay(args: argparse.Namespace) -> None:
    """Read-only re-evaluation of historical replies under the v4 policy. Never writes to the scanned dirs."""
    cfg = json.loads(DEFAULT_CONFIG.read_text(encoding="utf-8"))
    threshold = int(cfg["review_policy"].get("regression_recheck_line_threshold", 120))
    tasks: list[dict[str, Any]] = []
    skipped: list[str] = []
    skipped_seen: set[tuple[str, str]] = set()
    for rd in args.runtime_dir:
        rdir = Path(rd).expanduser().resolve()
        if not (rdir / "runs").is_dir():
            halt("REPLAY_RUNTIME_DIR_INVALID", runtime_dir=str(rdir))
        repo = rdir.parents[2] if rdir.parent.name == ".runtime" else rdir.parent
        git_ok = run_cmd(["git", "rev-parse", "--git-dir"], cwd=repo).returncode == 0
        for state_p in sorted((rdir / "runs").glob("*.json")):
            if state_p.name.endswith(".events.jsonl"):
                continue
            state = json.loads(state_p.read_text(encoding="utf-8"))
            run_id = state.get("run_id") or state_p.stem
            events_p = rdir / "runs" / f"{run_id}.events.jsonl"
            events_by_task: dict[str, list[dict[str, Any]]] | None = None
            if events_p.is_file():
                events_by_task = {}
                for ln in events_p.read_text(encoding="utf-8", errors="ignore").splitlines():
                    if not ln.strip():
                        continue
                    try:
                        ev_rec = json.loads(ln)
                        if isinstance(ev_rec, dict):
                            events_by_task.setdefault(str(ev_rec.get("task_uid") or "t1"), []).append(ev_rec)
                    except json.JSONDecodeError:
                        pass
            plan_authors = set(state.get("plan_author_families") or [])
            roles_map = state.get("roles") or {}
            rev_names = state.get("reviewer_names") or []
            non_author_revs = sum(1 for s in rev_names if (roles_map.get(s) or {}).get("family") not in plan_authors) if rev_names else 2
            cur_task = state.get("task") or {}
            cur_uid = cur_task.get("task_uid", "")
            cur_jobs = cur_task.get("jobs") or {}
            comp_by_uid = {str(ct.get("task_uid") or ""): ct for ct in (state.get("completed_tasks") or []) if isinstance(ct, dict)}
            # Replies the run state knows were never ingested (stale/rejected/pending) never influenced a decision.
            dead = {j: x.get("status") for j, x in cur_jobs.items() if x.get("status") != "ingested"}
            for j, st in dead.items():
                if (rdir / run_id / cur_uid / "jobs" / f"{j}.reply.md").is_file() and (run_id, j) not in skipped_seen:
                    skipped_seen.add((run_id, j))
                    skipped.append(f"{run_id}/{j} ({st})")
            for tdir in sorted(p for p in (rdir / run_id).glob("t*") if (p / "jobs").is_dir()):
                t_sjobs = cur_jobs if tdir.name == cur_uid else {}
                t_state = cur_task if tdir.name == cur_uid else comp_by_uid.get(tdir.name, {})
                t_events = None if events_by_task is None else events_by_task.get(tdir.name, [])
                for rp in sorted((tdir / "jobs").glob("*.reply.md")):
                    jid = rp.name[:-len(".reply.md")]
                    if (run_id, jid) in skipped_seen:
                        continue
                    mp = rp.with_name(f"{jid}.meta.json")
                    if mp.is_file():
                        try:
                            mst = json.loads(mp.read_text(encoding="utf-8")).get("status")
                        except json.JSONDecodeError:
                            mst = None
                        if mst == "pending" and t_sjobs.get(jid, {}).get("status") in ("ingested", "rejected"):
                            mst = t_sjobs[jid]["status"]
                        if mst and mst != "ingested":
                            skipped_seen.add((run_id, jid))
                            skipped.append(f"{run_id}/{jid} ({mst})")
                jobs = sorted(((m, rp) for rp in (tdir / "jobs").glob("*.reply.md")
                               if (m := _JOB_RE.match(rp.name[:-len(".reply.md")])) and not (tdir.name == cur_uid and m.group(0) in dead)),
                              key=lambda x: int(x[0].group(2)))
                if jobs:
                    t = replay_task(
                        repo, git_ok, jobs, state.get("sensitive_globs") or cfg["sensitive_globs"], threshold,
                        state_jobs=t_sjobs, task_events=t_events, task_state=t_state,
                        user_request=state.get("user_request"), non_author_reviewers=non_author_revs,
                        review_policy=state.get("review_policy") or cfg["review_policy"],
                        is_active_task=bool(state.get("status") == "active" and tdir.name == cur_uid),
                        is_v4_rev2=rev2(state),
                    )
                    tasks.append({"runtime_dir": str(rdir), "run_id": run_id, "task_uid": tdir.name, "git": git_ok, **t})
    findings = [f | {"run_id": t["run_id"], "task_uid": t["task_uid"]} for t in tasks for f in t["findings"]]
    p4_early = [f for f in findings if f["mode"] == "code" and f["round"] <= 2]
    regress = [r for t in tasks for r in t["regression_only"]]
    total = lambda k: sum(1 for t in tasks if t[k])  # noqa: E731
    report = {
        "policy": args.policy, "runtime_dirs": args.runtime_dir, "tasks": len(tasks),
        "jobs_replayed": sum(t["jobs"] for t in tasks), "skipped_never_ingested": skipped,
        "unparsable_replies": sum(t["unparsable"] for t in tasks),
        "findings_replayed": len(findings),
        "findings_by_v4_decision": {d: sum(f["v4"] == d for f in findings) for d in sorted({f["v4"] for f in findings})},
        "p2_legacy_missing_class": sum(f["reason"] == "legacy_missing_class" for f in findings),
        "note": ("Structural cuts (task_artifact, unauthorized_task_dir, implement_doc_advice, round_funnel, impact gate) are deterministic. "
                 "legacy_missing_class is a counterfactual estimate: v3 replies carry no `class`, so those P2 findings could only block as "
                 "severity Blocker; under v4 prompts reviewers tag a class and more would block in R1."),
        "p2_r2_halts": {
            "before": total("p2_halt_before"), "after": total("p2_halt_after"),
            "deferred_to_p4_after": sum(len(t["p2_deferred_after"]) for t in tasks),
            "carried_to_p4_after": sum(len(t["p2_carried_after"]) for t in tasks),
            "stopped_with_evidence_after": sum(1 for t in tasks if t.get("p2_stopped_after")),
        },
        "p4_r3_halts": {
            "before": total("p4_halt_before"), "after": total("p4_halt_after"),
            "council_instead_of_halt": sum(1 for t in tasks if t["p4_council_after"]),
            "auto_extended_instead_of_halt": sum(1 for t in tasks if t["p4_auto_extended_after"]),
            "stopped_with_evidence_after": sum(1 for t in tasks if t.get("p4_stopped_after")),
        },
        "regression_only": {"jobs": len(regress), "historically_clean": sum(not r["historical_blocking_findings"] for r in regress),
                            "v4_skipped": sum(r["v4_skip"] for r in regress),
                            "v4_skipped_but_historically_found_blocking": sum(r["v4_skip"] and r["historical_blocking_findings"] for r in regress)},
        "p4_r1_r2_audit": {"total": len(p4_early), "kept_blocking": sum(f["v4"] == "blocking" for f in p4_early),
                           "downgraded": [f for f in p4_early if f["v4"] != "blocking"]},
        "per_task": [{k: t[k] for k in ("run_id", "task_uid", "jobs", "p2_halt_before", "p2_halt_after", "p2_open_before",
                                         "p2_council_after", "p2_decide_after", "p2_deferred_after", "p2_carried_after", "p2_stopped_after",
                                         "p4_halt_before", "p4_halt_after", "p4_open_before", "p4_council_after", "p4_stopped_after",
                                         "p4_auto_extended_after", "degraded")}
                     for t in tasks],
    }
    if not args.summary_only:
        report["findings"] = findings
        report["regression_only_detail"] = regress
    emit({"status": "OK", "action": "REPLAY", **report})

_REPORT_TASK_DOCS = set(policy.P2_CONTRACT_DOCS) | set(policy.P2_ADVICE_DOCS)

def _normalize_report_path(raw: Any) -> str:
    p = policy.norm_path(raw)
    if not p:
        return "<unknown>"
    for root in policy.ALL_TASK_ROOTS:
        if p.startswith(root + "/"):
            parts = p[len(root) + 1:].split("/")
            if len(parts) == 2 and parts[0] and parts[0] != "archive" and parts[1] in _REPORT_TASK_DOCS:
                return f"<task_dir>/{parts[1]}"
            if len(parts) == 3 and parts[0] == "archive" and parts[1] and parts[2] in _REPORT_TASK_DOCS:
                return f"<task_dir>/{parts[2]}"
            return p
    if p.startswith(VIEW_REL + "/"):
        parts = p[len(VIEW_REL) + 1:].split("/")
        if len(parts) == 4 and parts[2] == "contract" and parts[3] in _REPORT_TASK_DOCS:
            return f"<task_dir>/{parts[3]}"
    return p

def compute_correct_report(runtime_dirs: list[str], min_count: int = 2) -> dict[str, Any]:
    """Read-only clustering of recurring findings across historical evidence.json and active run states."""
    min_count = int(min_count)
    if min_count < 1:
        raise ValueError(f"min_count must be >= 1, got {min_count}")
    tasks_seen: set[tuple[str, str]] = set()
    by_record: dict[tuple[str, str, str], dict[str, Any]] = {}
    corrupt_files: list[str] = []

    def _merge_finding(run_id: str, tuid: str, f: dict[str, Any]) -> None:
        fid = str(f.get("id") or "").strip()
        if not run_id or not tuid or not fid:
            return
        tasks_seen.add((run_id, tuid))
        key = (run_id, tuid, fid)
        cur = by_record.get(key)
        raw_cls = f.get("class")
        norm_cls = policy.normalize_class(raw_cls) if raw_cls is not None else None
        rec = {
            "run_id": run_id,
            "task_uid": tuid,
            "id": fid,
            "severity": str(f.get("severity") or "").strip().lower() or "unknown",
            "class": norm_cls,
            "raw_class": raw_cls,
            "path": _normalize_report_path(f.get("file")),
            "status": str(f.get("status") or "unknown").strip(),
            "summary": str(f.get("summary") or "").strip(),
        }
        if cur is None:
            by_record[key] = rec
        else:
            if not cur["summary"] and rec["summary"]:
                cur["summary"] = rec["summary"]
            if cur["class"] is None and rec["class"] is not None:
                cur["class"] = rec["class"]
            if cur["status"] in ("", "unknown") and rec["status"] not in ("", "unknown"):
                cur["status"] = rec["status"]

    for rd in runtime_dirs:
        rdir = Path(rd).expanduser().resolve()
        if not (rdir / "runs").is_dir():
            raise ValueError(f"invalid runtime_dir: {rdir}")
        for ev_p in sorted(rdir.glob("*/t*/evidence.json")):
            try:
                ev = json.loads(ev_p.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                corrupt_files.append(str(ev_p))
                continue
            if not isinstance(ev, dict):
                corrupt_files.append(str(ev_p))
                continue
            rid = str(ev.get("run_id") or ev_p.parent.parent.name)
            tuid = str(ev.get("task_uid") or ev_p.parent.name)
            tasks_seen.add((rid, tuid))
            for f in ev.get("findings") or []:
                if isinstance(f, dict):
                    _merge_finding(rid, tuid, f)
        for st_p in sorted((rdir / "runs").glob("*.json")):
            if st_p.name.endswith(".events.jsonl"):
                continue
            try:
                st = json.loads(st_p.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                corrupt_files.append(str(st_p))
                continue
            if not isinstance(st, dict):
                corrupt_files.append(str(st_p))
                continue
            rid = str(st.get("run_id") or st_p.stem)
            task = st.get("task")
            if isinstance(task, dict) and task.get("task_uid"):
                tuid = str(task["task_uid"])
                tasks_seen.add((rid, tuid))
                for f in task.get("findings") or []:
                    if isinstance(f, dict):
                        _merge_finding(rid, tuid, f)

    missing_cls_ids: list[str] = []
    missing_sum_ids: list[str] = []
    buckets: dict[tuple[str, str], list[dict[str, Any]]] = {}
    class_counts: dict[str, dict[str, Any]] = {}
    for rec in sorted(by_record.values(), key=lambda x: (x["run_id"], x["task_uid"], x["id"])):
        cls_key = rec["class"] or "unclassified"
        if rec["class"] is None:
            missing_cls_ids.append(f"{rec['run_id']}/{rec['task_uid']}/{rec['id']}")
        if not rec["summary"]:
            missing_sum_ids.append(f"{rec['run_id']}/{rec['task_uid']}/{rec['id']}")
        buckets.setdefault((cls_key, rec["path"]), []).append(rec)
        cr = class_counts.setdefault(cls_key, {"class": cls_key, "count": 0, "tasks": set()})
        cr["count"] += 1
        cr["tasks"].add((rec["run_id"], rec["task_uid"]))

    clusters: list[dict[str, Any]] = []
    for (cls_key, path_key), items in buckets.items():
        d_tasks = sorted({(x["run_id"], x["task_uid"]) for x in items})
        if len(d_tasks) < min_count:
            continue
        d_runs = sorted({x["run_id"] for x in items})
        st_counts: dict[str, int] = {}
        sev_counts: dict[str, int] = {}
        for x in items:
            st_counts[x["status"]] = st_counts.get(x["status"], 0) + 1
            sev_counts[x["severity"]] = sev_counts.get(x["severity"], 0) + 1
        total_n = len(items)
        withdrawn_n = st_counts.get("withdrawn", 0)
        closed_n = st_counts.get("closed", 0) + st_counts.get("fixed", 0)
        if withdrawn_n / total_n > 0.5:
            hint = "decision_ledger_or_prompt_tuning"
        elif path_key.startswith("<task_dir>/"):
            hint = "plan_contract_check"
        elif closed_n / total_n >= 0.5:
            hint = "manifest.verify"
        else:
            hint = "review_watch"
        summaries = list(dict.fromkeys(x["summary"] for x in items if x["summary"]))[:3]
        clusters.append({
            "class": cls_key,
            "path": path_key,
            "count": total_n,
            "distinct_tasks": len(d_tasks),
            "distinct_runs": len(d_runs),
            "status_counts": dict(sorted(st_counts.items())),
            "severities": dict(sorted(sev_counts.items())),
            "sample_ids": [f"{x['run_id']}/{x['task_uid']}/{x['id']}" for x in items[:5]],
            "sample_summaries": summaries,
            "promotion_hint": hint,
        })
    clusters.sort(key=lambda c: (-c["distinct_tasks"], -c["count"], c["class"], c["path"]))
    rollup = [
        {"class": k, "count": v["count"], "distinct_tasks": len(v["tasks"])}
        for k, v in sorted(class_counts.items(), key=lambda kv: (-len(kv[1]["tasks"]), -kv[1]["count"], kv[0]))
    ]
    return {
        "runtime_dirs": list(runtime_dirs),
        "min_count": min_count,
        "tasks_scanned": len(tasks_seen),
        "findings_scanned": len(by_record),
        "clusters": clusters,
        "class_rollup": rollup,
        "coverage_gaps": {
            "missing_class_count": len(missing_cls_ids),
            "missing_class_samples": missing_cls_ids[:20],
            "missing_summary_count": len(missing_sum_ids),
            "missing_summary_samples": missing_sum_ids[:20],
            "corrupt_files": corrupt_files,
        },
    }

def cmd_correct_report(args: argparse.Namespace) -> None:
    """Read-only clustering of recurring findings across historical evidence.json and active run states."""
    min_count = int(args.min_count)
    if min_count < 1:
        halt("INVALID_MIN_COUNT", min_count=min_count)
    for rd in args.runtime_dir:
        rdir = Path(rd).expanduser().resolve()
        if not (rdir / "runs").is_dir():
            halt("CORRECT_REPORT_RUNTIME_DIR_INVALID", runtime_dir=str(rdir))
    report = compute_correct_report(list(args.runtime_dir), min_count=min_count)
    emit({"status": "OK", "action": "CORRECT_REPORT", **report})

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="loop.py", description="dev-loop v4 deterministic control engine")
    sub = p.add_subparsers(dest="cmd", required=True)
    cli_specs: list[tuple[str, list[tuple[str, dict[str, Any]]]]] = [
        ("start", [
            ("--run", {}),
            ("--task-dir", {"help": "Task contract directory (.devloop/tasks/<slug>, .trellis/tasks/<slug>, or bare slug with --ephemeral)"}),
            ("--queue", {}), ("--owner-thread", {}),
            ("--orchestrator-family", {}), ("--planner-family", {}), ("--implementer", {}), ("--reviewers", {}),
            ("--override-target", {"action": "append", "default": []}), ("--override-source", {"action": "append", "default": []}),
            ("--risk", {"choices": ["normal", "high"], "help": "Task risk tier: high for data migration, auth/security, deploy/CI/network, firmware/irreversible, or >=3 subsystems"}),
            ("--max-tasks", {"type": int}), ("--config", {"default": str(DEFAULT_CONFIG)}),
            ("--sensitive-scope", {"action": "append", "default": []}),
            ("--goal", {"help": "Clarified atomic goal lines (Goal:/Req:/Constraint:/Non-goal:; never raw chat words); '-' reads stdin"}),
            ("--ephemeral", {"action": "store_true", "help": "Store contract docs under .devloop/.runtime/tasks/<slug>/ so zero .devloop/ files enter the product commit"}),
            ("--accept", {"action": "append", "default": [], "help": "Repeatable acceptance clause ('red: <pytest nodeid>' or 'pass: <shell cmd>') for goal mode"}),
            ("--allow-same-family-model", {"action": "store_true"}),
        ]),
        ("next", [("--run", {"required": True}), ("--peek", {"action": "store_true"})]),
        ("snapshot", [
            ("--run", {"required": True}), ("--actor-family", {"required": True}),
            ("--check", {"action": "append", "default": []}), ("--attest", {"action": "append", "default": []}),
            ("--no-checks-reason", {}), ("--request-approval", {"action": "store_true"}),
        ]),
        ("ingest", [("--run", {"required": True}), ("--job", {}), ("--file", {})]),
        ("dispute", [("--run", {"required": True}), ("--id", {"required": True}), ("--evidence", {"required": True}),
                     ("--check", {"action": "append", "default": []}), ("--cite", {"action": "append", "default": []})]),
        ("approve", [("--run", {"required": True}), ("--target", {"required": True, "action": "append"}), ("--user-said", {"required": True})]),
        ("wake", [("--run", {"required": True}), ("--gen", {"type": int, "required": True}), ("--owner-thread", {"required": True})]),
        ("finish-task", [("--run", {"required": True}), ("--title", {}), ("--summary", {})]),
        ("finish-run", [("--run", {"required": True}), ("--abort", {"action": "store_true"}), ("--orphan", {"action": "store_true"})]),
        ("defer", [("--run", {"required": True}), ("--id", {"required": True}), ("--verify", {"required": True})]),
        ("split", [("--run", {"required": True}), ("--children", {}), ("--decline", {"action": "store_true"}), ("--reason", {})]),
        ("ledger", [("action", {"choices": ["list", "add"]}), ("--kind", {"choices": list(ledger.KINDS)}), ("--text", {}),
                    ("--glob", {"action": "append", "default": []}), ("--class", {"dest": "cls"}), ("--run", {})]),
        ("replay", [("--runtime-dir", {"action": "append", "required": True}), ("--policy", {"choices": ["v4"], "default": "v4"}),
                    ("--summary-only", {"action": "store_true"})]),
        ("correct-report", [("--runtime-dir", {"action": "append", "required": True}), ("--min-count", {"type": int, "default": 2})]),
    ]
    for name, flags in cli_specs:
        sp = sub.add_parser(name)
        for flag, kw in flags:
            sp.add_argument(flag, **kw)
    return p


def main() -> None:
    args = build_parser().parse_args()
    {
        "start": cmd_start, "next": cmd_next, "snapshot": cmd_snapshot, "ingest": cmd_ingest,
        "dispute": cmd_dispute, "approve": cmd_approve, "wake": cmd_wake,
        "finish-task": cmd_finish_task, "finish-run": cmd_finish_run,
        "defer": cmd_defer, "split": cmd_split, "ledger": cmd_ledger, "replay": cmd_replay,
        "correct-report": cmd_correct_report,
    }[args.cmd](args)

if __name__ == "__main__":
    main()
