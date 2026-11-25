#!/usr/bin/env python3
"""Deterministic control engine for the dev-loop multi-agent workflow (v4; v3 runs keep v3 behavior).

This file is the thin CLI + Git/Trellis/Quota/T3 I/O adapter; decisions live in the pure `devloop` package.
"""

from __future__ import annotations

import argparse
import datetime as dt
import difflib
import fcntl
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, NoReturn

sys.path.insert(0, str(Path(__file__).resolve().parent))
from devloop import kernel, ledger, policy  # noqa: E402

SKILL_DIR = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = SKILL_DIR / "roles.json"
PROMPTS_DIR = SKILL_DIR / "prompts"
LEDGER_EXCLUDE = f":(exclude){ledger.LEDGER_REL}"
INLINE_DIFF_LIMIT = 40 * 1024
MAX_RUN_TASKS = 6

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
RULE_TEST_GLOBS = policy.RULE_TEST_GLOBS
match_globs = policy.match_globs
is_under_any = policy.is_under_any
LIVE_P2 = ("open", "disputed", "recheck_failed", "council_pending", "ledger_reopened")


# ---------------------------------------------------------------------------
# Generic I/O, time, git, lock, lease
# ---------------------------------------------------------------------------

def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)

def iso_now() -> str:
    return now_utc().astimezone().isoformat(timespec="seconds")

def parse_iso(value: str | None) -> dt.datetime | None:
    if not value or not isinstance(value, str):
        return None
    s = value.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        p = dt.datetime.fromisoformat(s)
        return p if p.tzinfo else p.replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None

def emit(payload: dict[str, Any], code: int = EXIT_OK) -> NoReturn:
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    sys.exit(code)

def halt(reason: str, code: int = EXIT_HALT, **extra: Any) -> NoReturn:
    emit({"status": "TAMPERED" if code == EXIT_TAMPERED else "HALT", "reason": reason, **extra}, code)

def run_cmd(
    args: list[str], cwd: Path | None = None, env: dict[str, str] | None = None,
    stdin_text: str | None = None, timeout: int | None = None,
) -> subprocess.CompletedProcess[str]:
    merged = {**os.environ, **env} if env else os.environ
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

def rt_dir(repo: Path) -> Path:
    return repo / ".trellis" / ".runtime" / "dev-loop"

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
    atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")

class RepoLock:
    def __init__(self, repo: Path):
        self.path = rt_dir(repo) / "active.flock"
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

def read_lease(repo: Path) -> dict[str, Any] | None:
    p = rt_dir(repo) / "active-run.json"
    if not p.exists():
        return None
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {"corrupt": True}
    except Exception:
        return {"corrupt": True}

def assert_lease(repo: Path, run_id: str) -> None:
    lease = read_lease(repo)
    if not lease or lease.get("run_id") != run_id:
        halt("ACTIVE_RUN_LEASE_MISMATCH", run_id=run_id, lease=lease)

def load_state(repo: Path, run_id: str) -> dict[str, Any]:
    p = rt_dir(repo) / "runs" / f"{run_id}.json"
    if not p.exists():
        halt("RUN_NOT_FOUND", run_id=run_id)
    state = json.loads(p.read_text(encoding="utf-8"))
    # Non-destructive upgrade defaults for in-flight v3 runs
    state.setdefault("task_seq", max(1, len(state.get("completed_tasks") or []) + 1))
    state.setdefault("stats_written", state.get("status") != "active")
    if isinstance(state.get("task"), dict):
        task = state["task"]
        task.setdefault("task_uid", f"t{state['task_seq']}")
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
            slot.setdefault("p2_fp", task["p2_reviewed_fp"] if slot.get("p2_done") else None)
        state.setdefault("authorized_task_dirs", [task["task_dir"]] + list(state.get("queue") or []))
        if is_v4(state):
            for k, v in V4_TASK_DEFAULTS.items():
                task.setdefault(k, json.loads(json.dumps(v)))
    return state

V4_TASK_DEFAULTS: dict[str, Any] = {
    "p2_credential": None, "plan_advice": [], "advice": [], "budgets": {}, "metrics": {}, "terminal_state": None,
    "product_diff": None, "split": None, "split_parent": None, "sensitive_scope": {"globs": [], "cli": [], "errors": []},
}

def is_v4(state: dict[str, Any]) -> bool:
    return int(state.get("schema_version") or 3) >= 4

def save_state(repo: Path, state: dict[str, Any]) -> None:
    state["updated_at"] = iso_now()
    atomic_json(rt_dir(repo) / "runs" / f"{state['run_id']}.json", state)
    flush_events()

_EVENTS: list[tuple[Path, dict[str, Any]]] = []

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
    _, effects = kernel.step(state["task"], event)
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

def runtime_gitignored(repo: Path) -> bool:
    d = rt_dir(repo)
    d.mkdir(parents=True, exist_ok=True)
    return run_cmd(["git", "check-ignore", "-q", str((d / ".probe").relative_to(repo))], cwd=repo).returncode == 0

def list_dirty_paths(repo: Path, v4: bool = False) -> list[str]:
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
    # v4: the decision ledger is project memory, not task output: it never dirties or enters a candidate tree.
    return sorted(set(paths) - ({ledger.LEDGER_REL} if v4 else set()))

def ledger_spec(v4: bool) -> list[str]:
    return [LEDGER_EXCLUDE] if v4 else []

def has_staged_changes(repo: Path, ref: str = "HEAD") -> bool:
    return run_cmd(["git", "diff", "--cached", "--quiet", ref, "--"], cwd=repo).returncode != 0

def compute_snapshot_tree(repo: Path, expected_head: str, v4: bool = False) -> tuple[str | None, str | None]:
    head = git_out(repo, "rev-parse", "HEAD")
    if head != expected_head:
        return None, f"HEAD mismatch: expected {expected_head}, got {head}"
    if has_staged_changes(repo, expected_head):
        return None, "Real git index has staged changes relative to expected HEAD."
    if not runtime_gitignored(repo):
        return None, ".trellis/.runtime/ is NOT gitignored."
    with tempfile.TemporaryDirectory(prefix="dev-loop-idx-") as tmp:
        env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
        for cmd in (["git", "read-tree", expected_head], ["git", "add", "-A", "--", ".", *ledger_spec(v4)]):
            r = run_cmd(cmd, cwd=repo, env=env)
            if r.returncode != 0:
                return None, f"{' '.join(cmd)} failed: {r.stderr.strip()}"
        r3 = run_cmd(["git", "write-tree"], cwd=repo, env=env)
        return (r3.stdout.strip(), None) if r3.returncode == 0 else (None, r3.stderr.strip())

V3_PLAN_DOCS = ("prd.md", "design.md", "implement.md", "implement.jsonl", "check.jsonl")

def plan_hasher(base: Path, names: tuple[str, ...] = V3_PLAN_DOCS) -> Any:
    h = hashlib.sha256()
    for name in names:
        p = base / name
        if p.exists():
            h.update(name.encode() + b"\0" + p.read_bytes() + b"\0")
    return h

def compute_plan_fp(repo: Path, task_dir_rel: str, v4: bool = False) -> str:
    # v4 binds only the contract surface; implement.md/jsonl edits are advice-level and never revoke a P2 pass.
    if v4:
        return "plan4-" + plan_hasher(repo / task_dir_rel, policy.P2_CONTRACT_DOCS).hexdigest()[:32]
    return "plan-" + plan_hasher(repo / task_dir_rel).hexdigest()[:32]

def state_plan_fp(repo: Path, state: dict[str, Any]) -> str:
    return compute_plan_fp(repo, state["task"]["task_dir"], is_v4(state))

def matches_plan_fp(repo: Path, task_dir: str, fingerprint: str | None, current: str) -> bool:
    if fingerprint == current:
        return True
    if current.startswith("plan4-"):
        return False
    # In-flight v3 replies still echo the fingerprint that included task.json.
    base = repo / task_dir
    metadata = base / "task.json"
    if not fingerprint or not metadata.is_file():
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
    r = run_cmd(["git", "show", f"{task['base_sha']}:{ledger.LEDGER_REL}"], cwd=repo)
    return ledger.parse(r.stdout) if r.returncode == 0 else []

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
# Roles, overrides, heterogeneity
# ---------------------------------------------------------------------------

def infer_family(provider_id: str, model: str, cfg: dict[str, Any]) -> str | None:
    low = (model or "").strip().lower()
    if not low or low.startswith(("group/", "auto/")):
        return None
    base = low.split("/")[-1]
    if base.startswith(("gpt-", "o1", "o3", "o4", "codex")):
        return "gpt"
    if base.startswith("claude-"):
        return "claude"
    if base.startswith("gemini-"):
        return "gemini"
    for fam in cfg.get("families", {}).values():
        for k in ("t3_target", "t3_high_target", "t3_orchestrator_target"):
            t = fam.get(k)
            if t and t.get("providerInstanceId") == provider_id and t.get("model") == model:
                return fam.get("family")
    return None

def make_slot(family: str, cfg: dict[str, Any], role_kind: str, use_high: bool = False) -> dict[str, Any]:
    fcfg = cfg.get("families", {}).get(family)
    if not fcfg:
        halt("UNKNOWN_FAMILY", family=family)
    tkey = "t3_orchestrator_target" if role_kind == "orchestrator" and "t3_orchestrator_target" in fcfg else (
        "t3_high_target" if use_high and "t3_high_target" in fcfg else "t3_target"
    )
    target = json.loads(json.dumps(fcfg[tkey]))
    inferred = infer_family(target.get("providerInstanceId", ""), target.get("model", ""), cfg)
    if not inferred or inferred != fcfg.get("family"):
        halt("INVALID_OR_MISMATCHED_CONFIG_TARGET", slot=role_kind, declared=fcfg.get("family"), inferred=inferred, model=target.get("model"))
    return {
        "family": inferred,
        "role_type": "reviewer" if role_kind.startswith("reviewer") else role_kind,
        "target": target,
        # v4 effort tiering picks per job: medium by default, high for high-risk R1 and council.
        "targets": {"medium": json.loads(json.dumps(fcfg["t3_target"])), "high": json.loads(json.dumps(fcfg.get("t3_high_target") or fcfg["t3_target"]))},
        "quota_sources": json.loads(json.dumps(fcfg.get("quota_sources", []))),
    }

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

def check_heterogeneity(code_authors: list[str], rev_roles: dict[str, dict[str, Any]]) -> list[str]:
    errs, authors, seen = [], set(code_authors), {}
    for sname, s in rev_roles.items():
        fam = s.get("family")
        model = str((s.get("target") or {}).get("model") or "")
        if not fam or model.lower().startswith(("group/", "auto/")):
            errs.append(f"{sname}: invalid family or group target {model!r}")
        elif fam in authors:
            errs.append(f"{sname} family '{fam}' intersects code_author_families {sorted(authors)}")
        elif fam in seen:
            errs.append(f"{sname} shares family '{fam}' with {seen[fam]}")
        else:
            seen[fam] = sname
    return errs

def select_p2_slots(plan_authors: list[str], rev_names: list[str], roles: dict[str, Any], needed: int, risk: str) -> list[str]:
    eligible = [s for s in rev_names if roles[s]["family"] not in plan_authors]
    if risk != "high":
        needed = max(1, min(needed, len(eligible)))
    if len(eligible) < needed:
        halt("HETEROGENEITY_VIOLATION", detail=f"Need {needed} plan reviewer(s) disjoint from {plan_authors}, found {eligible}")
    return eligible[:needed]


# ---------------------------------------------------------------------------
# Quota evaluation (D1 per-account & per-source isolation)
# ---------------------------------------------------------------------------

def parse_magpie_quota(raw: str) -> tuple[list[Any] | None, str | None]:
    try:
        obj = json.loads(raw)
        if isinstance(obj, list):
            return obj, None
    except json.JSONDecodeError:
        pass
    dec = json.JSONDecoder()
    for m in re.finditer(r"(?m)^\[", raw):
        try:
            obj, _ = dec.raw_decode(raw, m.start())
            if isinstance(obj, list):
                return obj, None
        except json.JSONDecodeError:
            continue
    return None, "Could not locate JSON array in magpie quota output"

def fetch_quota() -> tuple[list[Any] | None, str | None]:
    if qfile := os.environ.get("DEV_LOOP_QUOTA_FILE"):
        p = Path(qfile)
        return parse_magpie_quota(p.read_text(encoding="utf-8")) if p.exists() else (None, f"Missing {p}")
    r = run_cmd(["magpie", "quota", "--json"], timeout=30)
    return parse_magpie_quota(r.stdout) if r.returncode == 0 else (None, f"magpie quota failed (rc={r.returncode}): {r.stderr.strip()}")

_BAL_PRE = re.compile(r"^([\$¥€£])\s*(-?\d+(?:\.\d+)?)([kKmM])?")
_BAL_SUF = re.compile(r"^(-?\d+(?:\.\d+)?)([kKmM])?\s*(credits?|点|USD|CNY)\b", re.I)

def parse_balance(raw: Any) -> tuple[float | None, str | None]:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw), "default"
    if not isinstance(raw, str) or not raw.strip():
        return None, None
    t = raw.strip()
    if m := _BAL_PRE.match(t):
        sym, num, suf = m.groups()
        cur = {"$": "USD", "¥": "CNY", "€": "EUR", "£": "GBP"}.get(sym, "default")
    elif m := _BAL_SUF.match(t):
        num, suf, unit = m.groups()
        cur = unit.upper() if unit.lower() in ("usd", "cny") else "credits"
    else:
        return None, None
    mul = 1_000.0 if suf in ("k", "K") else 1_000_000.0 if suf in ("m", "M") else 1.0
    return float(num) * mul, cur

def eval_quota_source(src: dict[str, Any], raw_entries: list[Any], role_type: str, policy: dict[str, Any], now: dt.datetime) -> dict[str, Any]:
    prov = src["provider"]
    merged = {**src, **policy.get("provider_overrides", {}).get(prov, {})}
    exp_kind, pool_filter = merged.get("kind"), merged.get("pool")
    entries = [e for e in raw_entries if isinstance(e, dict)]
    matching = [e for e in entries if e.get("provider") == prov]
    if exp_kind:
        allowed_kinds = {"subscription", "plan"} if exp_kind == "subscription" else {exp_kind}
        matching = [e for e in matching if e.get("kind") in allowed_kinds]
    if not matching:
        if exp_kind == "balance" and merged.get("allow_unmetered"):
            return {"state": "OK", "provider": prov, "warnings": ["unmetered_allowed"]}
        return {"state": "HALT", "provider": prov, "reason": "PROVIDER_NOT_FOUND"}

    kind = exp_kind or matching[0].get("kind") or "subscription"
    if kind == "balance":
        floors, ready, low, errs = policy.get("balance_floors", {}), 0, [], []
        for idx, e in enumerate(matching):
            lbl = f"{prov}#{idx}"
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
            if isinstance(rem, bool) or not isinstance(rem, (int, float)):
                local_errs.append(f"{lbl}/{wn}: bad remaining={rem!r}")
                continue
            low_n = wn.lower()
            fl = f5 if ("5 hour" in low_n or "5h" in low_n) else (f7 if ("7 day" in low_n or "7d" in low_n or "week" in low_n) else f_unk)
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

def eval_quota_gate(state: dict[str, Any], needed_slots: list[str]) -> dict[str, Any]:
    entries, err = fetch_quota()
    if err or entries is None:
        return {"decision": "HALT", "reason": "QUOTA_FETCH_FAILED", "detail": err}
    now, policy, roles = now_utc(), state["quota_policy"], state["roles"]
    halts, waits = [], {}
    warnings = ["Ignored non-object entry in magpie quota output"] if any(not isinstance(e, dict) for e in entries) else []
    for sname in dict.fromkeys(needed_slots):
        slot = roles.get(sname)
        sources = (slot or {}).get("quota_sources") or []
        if not slot or not sources:
            halts.append({"slot": sname, "reason": "UNKNOWN_OR_UNCONFIGURED_SLOT"})
            continue
        res = [eval_quota_source(src, entries, slot["role_type"], policy, now) for src in sources]
        for r in res:
            warnings.extend(r.get("warnings") or [])
        if any(r["state"] == "OK" for r in res):
            continue
        wlist = [r["unlock_at"] for r in res if r["state"] == "WAIT" and r["unlock_at"] > now]
        if wlist:
            waits[sname] = min(wlist)
        else:
            halts.append({"slot": sname, "sources": res})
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

def plan_snapshot_dir(repo: Path, state: dict[str, Any], rnd: int) -> Path:
    return rt_dir(repo) / state["run_id"] / state["task"]["task_uid"] / f"plan-r{rnd}"

def snapshot_plan(repo: Path, state: dict[str, Any], rnd: int) -> None:
    src, dst = repo / state["task"]["task_dir"], plan_snapshot_dir(repo, state, rnd)
    for name in policy.P2_CONTRACT_DOCS:
        if (src / name).is_file():
            atomic_write(dst / name, (src / name).read_text(encoding="utf-8", errors="replace"))
        elif (dst / name).exists():
            (dst / name).unlink()

def plan_changes(repo: Path, state: dict[str, Any]) -> tuple[dict[str, set[int]], str]:
    """Contract docs changed since the R1 snapshot -> changed line numbers, plus a unified diff."""
    task, snap = state["task"], plan_snapshot_dir(repo, state, 1)
    changed: dict[str, set[int]] = {}
    chunks: list[str] = []
    for name in policy.P2_CONTRACT_DOCS:
        old_p, new_p = snap / name, repo / task["task_dir"] / name
        old = old_p.read_text(encoding="utf-8", errors="replace") if old_p.is_file() else ""
        new = new_p.read_text(encoding="utf-8", errors="replace") if new_p.is_file() else ""
        if old != new:
            rel = f"{task['task_dir']}/{name}"
            changed[rel] = policy.changed_lines(old, new)
            chunks.extend(difflib.unified_diff(old.splitlines(True), new.splitlines(True), f"a/{rel} (R1)", f"b/{rel}"))
    return changed, "".join(chunks)

def job_target(state: dict[str, Any], slot: str, mode: str, rnd: int, scope: str) -> dict[str, Any]:
    role = state["roles"][slot]
    if not is_v4(state) or not role.get("targets"):
        return role["target"]
    high = mode == "council" or (state["task"]["risk"] == "high" and rnd <= 1 and scope in ("plan", "full"))
    return role["targets"]["high" if high else "medium"]

def task_check_scripts(state: dict[str, Any]) -> list[str]:
    """Registered check scripts living in task dirs: excluded from the product diff, but still reviewable."""
    auth = state.get("authorized_task_dirs") or [state["task"]["task_dir"]]
    return sorted(p for p in policy.registered_paths(state["task"].get("registered_checks") or []) if is_under_any(p, auth))

def json_skeleton(job: dict[str, Any]) -> str:
    if job["mode"] == "council":
        body: dict[str, Any] = {"votes": {fid: {"vote": "uphold|dismiss|defer", "rationale": ""} for fid in job["required_ids"]}}
    else:
        body = {"dispositions": {fid: {"status": "fixed|still_open|withdrawn", "evidence": ""} for fid in job["required_ids"]}, "new": []}
    return "```json\n" + json.dumps(body, ensure_ascii=False, indent=2) + "\n```"

def finding_line(f: dict[str, Any]) -> str:
    loc = f"{f['file']}:{f['line']}" if f.get("line") else f.get("file", "")
    cls = f" `{f['class']}`" if f.get("class") else ""
    line = f"- **{f['id']}** (`{f['mode']}`, `{f['severity']}`{cls}, `{loc}`): {f['summary']}\n  - Scenario: {f['failure_scenario']}"
    if f.get("verify_by"):
        line += f"\n  - **Verify by**: {f['verify_by']}"
    if f.get("close_evidence"):
        line += f"\n  - Last still_open note: {f['close_evidence']}"
    if f.get("dispute_evidence"):
        line += f"\n  - **Implementer Dispute Evidence**: {f['dispute_evidence']}"
    return line

def render_v4_blocks(repo: Path, state: dict[str, Any], job: dict[str, Any]) -> dict[str, str]:
    task, out = state["task"], {"{{decisions_block}}": "", "{{checklist_block}}": "", "{{inline_diff_block}}": ""}
    if not is_v4(state):
        return out
    paths = list(task.get("product_diff") or []) + [f"{task['task_dir']}/{n}" for n in policy.P2_CONTRACT_DOCS]
    base = base_ledger(repo, task)
    notes = [e for e in ledger.read(repo) if e["kind"] == "do" and e not in base]
    if entries := ledger.relevant(base + notes, paths)[-20:]:
        out["{{decisions_block}}"] = "\n## Decision Ledger (binding; do not re-raise settled items unless you set `\"reopens\": \"<DEC-id>\"` with new `evidence`)\n" + "\n".join(
            f"- **{e['id']}** `{e['kind']}` {json.dumps(e.get('match') or {}, ensure_ascii=False)}: {e['text']}" for e in entries) + "\n"
    if job["mode"] == "code" and job["scope"] == "full":
        items = [f"- **{a['id']}** (advice, `{a.get('file', '')}`): {a['summary']}" for a in task.get("plan_advice") or []]
        if items:
            out["{{checklist_block}}"] = "\n## P2 Plan Advice Checklist (non-blocking unless the code actually violates the plan contract)\n" + "\n".join(items) + "\n"
    if job["mode"] == "code" and job["scope"] != "recheck":
        excl = [f":(exclude){d}" for d in state.get("authorized_task_dirs") or [task["task_dir"]]]
        base_args = ["git", "diff", "--no-renames", "--no-ext-diff", "--no-textconv", job["from_tree"] or f"{task['base_sha']}^{{tree}}", job["fingerprint"], "--"]
        r = run_cmd([*base_args, ".", *excl], cwd=repo)
        if r.returncode == 0 and (scripts := task_check_scripts(state)):
            r2 = run_cmd([*base_args, *(f":(literal){x}" for x in scripts)], cwd=repo)
            r = subprocess.CompletedProcess(r.args, r2.returncode, r.stdout + r2.stdout, r2.stderr)
        if r.returncode == 0 and len(r.stdout.encode()) <= INLINE_DIFF_LIMIT:
            out["{{inline_diff_block}}"] = f"\n## Inline Diff\n```diff\n{r.stdout}```\n"
        elif r.returncode == 0:
            spill = Path(job["prompt_path"]).with_name(f"{job['job_id']}.diff")
            atomic_write(spill, r.stdout)
            out["{{inline_diff_block}}"] = f"\n## Diff\nDiff exceeds 40KB; read it from `{spill}`.\n"
    elif job["mode"] == "plan" and job["scope"] == "delta":
        _, udiff = plan_changes(repo, state)
        out["{{inline_diff_block}}"] = f"\n## Plan Changes Since R1 (`diff -u`)\n```diff\n{udiff or '(no contract-doc changes)'}\n```\n"
    return out

def render_job_prompt(repo: Path, state: dict[str, Any], job: dict[str, Any]) -> str:
    task, fam = state["task"], state["roles"][job["slot"]]["family"]
    tmpl = (PROMPTS_DIR / {"plan": "plan-review.md", "council": "council.md"}.get(job["mode"], "review.md")).read_text(encoding="utf-8")
    taste = (PROMPTS_DIR / "taste.md").read_text(encoding="utf-8") if fam == "gpt" and (PROMPTS_DIR / "taste.md").exists() else ""
    rev_md = run_cmd(["git", "show", f"{task['base_sha']}:REVIEW.md"], cwd=repo)
    base_review = f"\n## Project REVIEW.md (frozen from base {task['base_sha'][:12]})\n{rev_md.stdout.strip()}\n" if rev_md.returncode == 0 and rev_md.stdout.strip() else ""

    by_id = {f["id"]: f for f in task["findings"]}
    req_lines = [finding_line(by_id[fid]) for fid in job["required_ids"] if fid in by_id]

    v = task.get("verification") or {}
    vparts = [
        f"{len(v['checks'])}/{len(v['checks'])} checks passed (" + ", ".join(f"`{c['cmd']}`" for c in v["checks"]) + ")"
        if v.get("checks") else (f"none ({v['no_checks_reason']})" if v.get("no_checks_reason") else "")
    ]
    if v.get("attestations"):
        vparts.append("implementer claims (unverified): " + "; ".join(v["attestations"]))

    drift = (
        f"\n> **CONTRACT DRIFT AUDIT**: This diff modifies test/spec/rule files ({', '.join(task['rule_or_test_hits'][:10])}). "
        "Verify no assertion or rule was weakened to hide a defect.\n"
    ) if job["mode"] == "code" and task.get("rule_or_test_hits") else ""

    diff_cmd = ""
    if job["mode"] == "council":
        diff_cmd = f"git show {job['fingerprint']}:<path>" if not job["fingerprint"].startswith("plan") else f"read `{task['task_dir']}/` plan docs"
    if job["mode"] == "code":
        excl = " ".join(shlex.quote(f":(exclude){d}") for d in state.get("authorized_task_dirs") or [task["task_dir"]])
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
        "{{verification_summary}}": " | ".join(p for p in vparts if p) or "none",
        "{{contract_drift_notice}}": drift, "{{base_review_md_block}}": base_review,
        "{{required_findings_block}}": "\n".join(req_lines) or "None.", "{{taste_block}}": taste,
        "{{json_skeleton}}": json_skeleton(job), **render_v4_blocks(repo, state, job),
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

def apply_new_v4(repo: Path, state: dict[str, Any], job: dict[str, Any], raw_new: list[Any], rep: dict[str, int], unverified: list[dict[str, Any]]) -> list[str]:
    """v4: never promote, backfill or synthesize evidence; classify via policy; settle via the decision ledger."""
    task, sstat, plan = state["task"], slot_stat(state, job["slot"]), job["mode"] == "plan"
    added, prefix, aprefix = [], f"{'P' if plan else 'F'}{job['round']}-", f"{'PA' if plan else 'FA'}{job['round']}-"
    next_num, next_adv = next_finding_num(task, prefix), next_finding_num(task, aprefix)
    entries = base_ledger(repo, task)  # only rules committed at base_sha may settle findings (REVIEW.md trust boundary)
    base_has = lambda p: git_has(repo, task["base_sha"], p)  # noqa: E731
    changed = plan_changes(repo, state)[0] if plan and job["round"] >= 2 else None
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
        if plan:
            decision, reason = policy.p2_decide(rec, task_dir=task["task_dir"], rnd=job["round"], base_has=base_has, changed=changed)
        else:
            decision, rec["severity"], reason = policy.p4_decide(
                rec, rnd=job["round"], scope=job["scope"], product_diff=set(task.get("product_diff") or []),
                rework_changed=rework, task_dirs=state.get("authorized_task_dirs") or [task["task_dir"]],
                registered_checks=task.get("registered_checks") or [], cand_has=lambda p: git_has(repo, job["fingerprint"], p))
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
            rec["status"] = "ledger_reopened" if reopened else "ledger_settled"
            rec["ledger_id"] = (reopened or decs[0])["id"]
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
    by_id, upheld = {f["id"]: f for f in task["findings"]}, []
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
            resolve_council(repo, state, f)
    return upheld

def resolve_council(repo: Path, state: dict[str, Any], f: dict[str, Any]) -> None:
    task, plan = state["task"], f.get("council_phase") == "plan"
    votes = [v["vote"] for v in f["council_votes"].values()]
    outcome = policy.council_decide(f["severity"], f.get("class"), votes)
    f["council_ran"] = True
    log_event(repo, state, "council_decision", id=f["id"], votes=f["council_votes"], outcome=outcome)
    if outcome in ("blocking", "upheld"):
        kstep(repo, state, {"type": "council_uphold", "id": f["id"], "council_outcome": outcome})
        if outcome == "blocking":
            f["needs_decision"] = "council_upheld_blocker" if f["severity"] == "blocker" else "irreversible_upheld"
        elif f.get("council_trigger") == "max_rounds" and task["round"] >= max_rounds_for(state):
            # Several findings upheld in one batch share the single granted rework round.
            if kernel.budget_left(task, "council_rework", state["review_policy"].get("council_rework_budget")) > 0:
                kstep(repo, state, {"type": "consume", "budget": "council_rework", "limit": state["review_policy"].get("council_rework_budget")})
            else:
                f["needs_stop"] = True
    elif outcome == "withdrawn":
        kstep(repo, state, {"type": "council_withdraw", "id": f["id"], "council_outcome": outcome, "close_evidence": "Council unanimous dismiss"})
    elif outcome == "deferred" and plan and f.get("class") != "irreversible":
        kstep(repo, state, {"type": "council_defer", "id": f["id"], "council_outcome": outcome,
                            "verify_by": f.get("verify_by") or "P4 reviewers verify this obligation against the real code"})
        metric(task, "obligations_deferred")
    else:
        kstep(repo, state, {"type": "council_settle", "id": f["id"], "council_outcome": outcome, "close_evidence": "Council split vote; follow-up recorded in decision ledger"})
        dec = ledger.append(repo, {
            "kind": "do", "match": {"globs": [f["file"]], "class": f.get("class")},
            "text": f"Follow-up from {f['id']} (council split vote): {f['summary']}", "by": "council",
            "run_id": state["run_id"], "created_at": iso_now(),
        })
        f["ledger_id"] = dec["id"]
        log_event(repo, state, "ledger_append", id=dec["id"], finding=f["id"])

def parse_and_apply_reply(repo: Path, state: dict[str, Any], job: dict[str, Any], raw: str, reply_path: Path) -> tuple[dict[str, Any] | None, str | None]:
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
            else:
                still_open.append(fid)
                f["close_evidence"] = ev
                f["reviewed_fp"] = job["fingerprint"]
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
        replied = dt.datetime.fromtimestamp(reply_path.stat().st_mtime, tz=dt.timezone.utc)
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

def max_rounds_for(state: dict[str, Any]) -> int:
    base = min(MAX_ROUNDS_HARD_CAP, max(1, int(state["review_policy"].get("max_code_review_rounds", MAX_ROUNDS_HARD_CAP))))
    granted = min(1, int((state["task"].get("budgets") or {}).get("council_rework", 0))) if is_v4(state) else 0
    return base + min(1, int(state["task"].get("round_extensions", 0))) + granted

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
        tree, err = compute_snapshot_tree(repo, head, is_v4(state))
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
    td, problems = repo / task["task_dir"], []
    prd = td / "prd.md"
    if not prd.is_file() or not prd.read_text(encoding="utf-8", errors="replace").strip():
        problems.append("prd.md missing or empty")
    for name in ("implement.jsonl", "check.jsonl"):
        p = td / name
        for i, line in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines() if p.is_file() else [], 1):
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
        auth = state.get("authorized_task_dirs") or [task["task_dir"]]
        if dirty := [p for p in list_dirty_paths(repo, True) if not is_under_any(p, auth)]:
            problems.append(f"dirty files outside authorized task dirs: {dirty[:10]}")
        if has_staged_changes(repo, task["base_sha"]):
            problems.append("staged changes present")
    return problems

def refresh_sensitive_scope(repo: Path, task: dict[str, Any]) -> dict[str, Any]:
    sc = task.setdefault("sensitive_scope", {"globs": [], "cli": [], "errors": []})
    plan = []
    for name in ("prd.md", "design.md"):
        p = repo / task["task_dir"] / name
        plan += policy.parse_sensitive_scope(p.read_text(encoding="utf-8", errors="replace")) if p.is_file() else []
    sc["plan"] = list(dict.fromkeys(plan))
    sc["errors"] = [f"sensitive_scope: {e}" for g in sc["plan"] if (e := policy.validate_scope_glob(g))]
    sc["globs"] = list(dict.fromkeys(sc.get("cli", []) + [g for g in sc["plan"] if not policy.validate_scope_glob(g)]))
    return sc

def unauthorized_hits(repo: Path, state: dict[str, Any]) -> tuple[list[str], list[str]]:
    """(sensitive hits outside the approved plan-time scope, hits a still-unapproved declared scope would cover)."""
    allowed, declared = preauth_globs(repo, state), (state["task"].get("sensitive_scope") or {}).get("globs") or []
    hits = [h for h in state["task"]["sensitive_hits"] if not policy.scope_covers(h, allowed)]
    return hits, ([h for h in hits if policy.scope_covers(h, declared)] if not allowed else [])

def preauth_globs(repo: Path, state: dict[str, Any]) -> list[str]:
    task = state["task"]
    sc = task.get("sensitive_scope") or {}
    return list(sc.get("globs") or []) if f"sensitive-scope:{state_plan_fp(repo, state)}" in task["approvals"] else []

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

def open_council(repo: Path, state: dict[str, Any], fids: list[str], trigger: str) -> str | None:
    """Move findings to council adjudication by every heterogeneous non-author reviewer. Returns an error or None."""
    task = state["task"]
    phase = "code" if task["candidate_tree"] else "plan"
    authors = set(state["code_author_families"] if phase == "code" else state["plan_author_families"])
    voters = [s for s in state["reviewer_names"] if state["roles"][s]["family"] not in authors]
    if len(voters) < 2:  # a lone reviewer re-judging its own finding is not a council
        return "INSUFFICIENT_COUNCIL_QUORUM"
    limit = state["review_policy"].get("max_council_runs")
    if kernel.budget_left(task, "council_runs", limit) <= 0:
        return "COUNCIL_BUDGET_EXHAUSTED"
    kstep(repo, state, {"type": "consume", "budget": "council_runs", "limit": limit})
    metric(task, "council_runs")
    for fid in fids:
        kstep(repo, state, {"type": "council_open", "id": fid})
        next(f for f in task["findings"] if f["id"] == fid).update(council_slots=voters, council_votes={}, council_trigger=trigger, council_phase=phase)
    return None

def council_specs(state: dict[str, Any], fingerprint: str, rnd: int) -> list[dict[str, Any]]:
    pend = [f for f in state["task"]["findings"] if f["status"] == "council_pending"]
    specs = []
    for s in state["reviewer_names"]:
        if req := [f["id"] for f in pend if s in f.get("council_slots", []) and s not in f.get("council_votes", {})]:
            specs.append({"mode": "council", "scope": "council", "slot": s, "round": rnd, "fingerprint": fingerprint, "from_tree": None, "required_ids": req})
    return specs

def issue_p2_credential(repo: Path, state: dict[str, Any], plan_fp: str) -> None:
    task = state["task"]
    task["p2_credential"] = {"base_sha": task["base_sha"], "plan_fp": plan_fp, "slots": list(task["p2_slots"]),
                             "slot_fps": {s: task["slots"][s]["p2_fp"] for s in task["p2_slots"]}, "issued_at": iso_now()}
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
    return {
        "ts": iso_now(), "run_id": state["run_id"], "row": "task", "task_uid": task["task_uid"], "task_dir": task["task_dir"],
        "terminal_state": terminal, "rounds": task["round"], **{k: m.get(k, 0) for k in keys},
        "p4_jobs_by_scope": m.get("p4_jobs_by_scope", {}), "reviewer_minutes": round(float(m.get("reviewer_seconds", 0)) / 60, 2),
        "council_dismiss_rate": {f: round(c["dismiss"] / c["votes"], 2) for f, c in council.items() if c.get("votes")},
    }

def append_stats(repo: Path, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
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
    to_write = [r for r in rows if (r.get("run_id"), r.get("slot"), r.get("task_uid")) not in existing]
    if to_write:
        with open(sp, "a", encoding="utf-8") as fh:
            for row in to_write:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    return to_write

def stop_with_evidence(repo: Path, state: dict[str, Any], residual: list[dict[str, Any]], reason: str) -> tuple[dict[str, Any], int]:
    task = state["task"]
    # Separate namespace: finish-run's cleanup of refs/dev-loop/<run>/ must not drop the evidence tree.
    ref = pin_tree_ref(repo, state["run_id"], task["task_uid"], task["candidate_tree"], "refs/dev-loop-evidence")
    task["evidence_ref"] = ref
    path = rt_dir(repo) / state["run_id"] / task["task_uid"] / "evidence.json"
    atomic_json(path, {
        "run_id": state["run_id"], "task_uid": task["task_uid"], "task_dir": task["task_dir"], "reason": reason,
        "candidate_tree": task["candidate_tree"], "pinned_ref": ref, "round": task["round"], "base_sha": task["base_sha"],
        "residual_obligations": residual, "advice": task.get("advice") or [], "verification": task.get("verification"),
        "council": {f["id"]: f.get("council_votes") for f in task["findings"] if f.get("council_votes")},
    })
    kstep(repo, state, {"type": "terminal", "state": "STOPPED_WITH_EVIDENCE", "reason": reason})
    task["evidence_path"] = str(path)
    append_stats(repo, [task_stats_row(state, "STOPPED_WITH_EVIDENCE")])
    save_state(repo, state)
    return stopped_payload(state), EXIT_OK

def stopped_payload(state: dict[str, Any]) -> dict[str, Any]:
    task = state["task"]
    return {
        "status": "OK", "action": "STOPPED_WITH_EVIDENCE", "run_id": state["run_id"], "task_dir": task["task_dir"],
        "candidate_tree": task["candidate_tree"], "evidence_path": task.get("evidence_path"),
        "message": "Non-refillable review budget exhausted with only non-critical residual obligations. Not a PASS; run `finish-run`.",
    }

def mint_jobs(repo: Path, state: dict[str, Any], specs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    task = state["task"]
    tuid = task["task_uid"]
    jdir = rt_dir(repo) / state["run_id"] / tuid / "jobs"
    jdir.mkdir(parents=True, exist_ok=True)
    minted = []
    for sp in specs:
        task["job_seq"] = int(task.get("job_seq", 0)) + 1
        jid = f"{tuid}-j{task['job_seq']}-{sp['mode']}-r{sp['round']}-{sp['slot']}-{sp['scope']}"
        pp, rp = jdir / f"{jid}.prompt.md", jdir / f"{jid}.reply.md"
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
            if sp["mode"] == "plan":
                snapshot_plan(repo, state, sp["round"])
        atomic_write(pp, render_job_prompt(repo, state, job))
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

def route(repo: Path, state: dict[str, Any], peek: bool = False) -> tuple[dict[str, Any], int]:
    was_stopped = state["task"].get("terminal_state") == "STOPPED_WITH_EVIDENCE"
    try:
        payload, code = _route(repo, state, peek)
    finally:
        _EVENTS.clear()  # mutations route did not save (e.g. a skip before FIX_PREFLIGHT) must not reach the log
    act = str(payload.get("action") or "")
    if not peek and not (act == "STOPPED_WITH_EVIDENCE" and was_stopped) and (
            act in ("NEEDS_DECISION", "STOPPED_WITH_EVIDENCE", "SPLIT_TASK") or act.startswith("TIER2")):
        # An observation, not a state mutation: appended directly.
        _append_event(rt_dir(repo) / "runs" / f"{state['run_id']}.events.jsonl",
                      {"ts": iso_now(), "run_id": state["run_id"], "task_uid": state["task"].get("task_uid"), "kind": "escalation",
                       "action": act, "gate": payload.get("gate"), "reason": payload.get("reason")})
    return payload, code

def _route(repo: Path, state: dict[str, Any], peek: bool = False) -> tuple[dict[str, Any], int]:
    run_id, task, v4 = state["run_id"], state["task"], is_v4(state)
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
            if dirty := list_dirty_paths(repo, v4):
                return {
                    "status": "HALT", "action": "TIER2_COMMIT_TRELLIS_BEFORE_NEXT", "run_id": run_id,
                    "next_task_dir": state["queue"][0], "dirty_files": dirty,
                    "message": "Commit uncommitted Trellis archive/journal files before advancing to the next task.",
                }, EXIT_HALT
            return {"status": "OK", "action": "START_NEXT", "run_id": run_id, "next_task_dir": state["queue"][0], "tasks_completed": state["tasks_completed"]}, EXIT_OK
        return {"status": "OK", "action": "FINISH_RUN", "run_id": run_id, "tasks_completed": state["tasks_completed"]}, EXIT_OK
    if fin["stage"] == "hook_modified_tree":
        return {
            "status": "HALT", "action": "TIER2_HOOK_MODIFIED_TREE", "reason": "HOOK_MODIFIED_TREE",
            "run_id": run_id, "work_sha": fin["work_sha"], "base_sha": task["base_sha"],
            "candidate_tree": task["candidate_tree"], "committed_tree": fin.get("committed_tree"),
            "recovery": f"git reset --mixed {task['base_sha']} && re-run loop.py snapshot so hook edits are verified & reviewed.",
        }, EXIT_HALT
    if fin["stage"] in ("commit", "archive", "journal"):
        return {"status": "OK", "action": "FINISH_TASK", "run_id": run_id, "resume_stage": fin["stage"]}, EXIT_OK

    # P2 Plan review (v4: Risk Gate)
    if task["needs_p2"] and not task["candidate_tree"]:
        slots = task["slots"]
        if plan_fail := [f for f in task["findings"] if f["mode"] == "plan" and f["status"] == "recheck_failed"]:
            legacy = {
                "mode": "plan", "findings": plan_fail, "approval_targets": [f"dispute:{f['id']}" for f in plan_fail],
                "rework_targets": [f"rework:{f['id']}" for f in plan_fail if int(slots[f["slot"]]["p2_round"]) < 2],
            }
            if v4:
                return needs_decision(state, "TIER2_DISPUTE", plan_fail, legacy["approval_targets"], ["Reviewer kept a disputed Blocker open after recheck."],
                                      [("waive", legacy["approval_targets"])] + ([("revise the plan", legacy["rework_targets"])] if legacy["rework_targets"] else []), **legacy)
            return {"status": "HALT", "action": "TIER2_DISPUTE", "run_id": run_id, **legacy}, EXIT_HALT
        if pend_p2 := [j for j in task["jobs"].values() if j["mode"] in ("plan", "council") and j["status"] == "pending"]:
            return {"status": "OK", "action": "AWAIT_REPLIES", "run_id": run_id, "mode": "plan", "pending_jobs": [pending_job_summary(state, j) for j in pend_p2]}, EXIT_OK
        if v4 and (split := task.get("split")) and split.get("status") == "recommended" and not any(f["status"] in kernel.LIVE for f in task["findings"]):
            return {
                "status": "OK", "action": "SPLIT_TASK", "run_id": run_id, "task_dir": task["task_dir"], "split": split,
                "message": "Create 2-3 child task dirs (prd.md + task.json with \"parent\": \"<this task dir>\"), then run "
                           "`loop.py split --run <id> --children <d1,d2>`; or `loop.py split --run <id> --decline --reason <why>`.",
            }, EXIT_OK
        cur_fp = state_plan_fp(repo, state)
        p2_slots = task["p2_slots"]
        initial = [
            {"mode": "plan", "scope": "plan", "slot": s, "round": 1, "fingerprint": cur_fp, "required_ids": []}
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
            if specs := council_specs(state, cur_fp, 2):
                return dispatch_review_specs(repo, state, "council", specs, peek, {})
            if decide := [f for f in task["findings"] if f["mode"] == "plan" and (f["status"] == "ledger_reopened" or (f["status"] == "open" and f.get("needs_decision")))]:
                return needs_decision(state, "PLAN_RISK_UNRESOLVED", decide, [f"dispute:{f['id']}" for f in decide],
                                      ["Upheld irreversible plan risk or ledger reopen needs a human call (waive with dispute:<ID>, or revise the plan / abort)."])

        if open_plan := [f for f in task["findings"] if f["mode"] == "plan" and f["status"] == "open"]:
            revisit = [s for s in p2_slots if int(slots[s]["p2_round"]) < 2 and any(f["slot"] == s for f in open_plan)]
            if any(matches_plan_fp(repo, task["task_dir"], slots[s]["p2_fp"], cur_fp) for s in revisit):
                if stop := work_deadline_halt(state):
                    return stop
                return {"status": "OK", "action": "REVISE_PLAN", "run_id": run_id, "task_dir": task["task_dir"], "open_findings": open_plan}, EXIT_OK
            if revisit:
                # v4: a clean slot that only saw the old plan re-checks the revision too, so the credential covers every slot.
                stale = [s for s in p2_slots if s not in revisit and slots[s]["p2_fp"] != cur_fp] if v4 else []
                delta = [
                    {"mode": "plan", "scope": "delta", "slot": s, "round": 2, "fingerprint": cur_fp,
                     "required_ids": [f["id"] for f in open_plan if f["slot"] == s]}
                    for s in [*revisit, *stale]
                ]
                return dispatch_review_specs(repo, state, "plan", delta, peek, {})
            if not v4:
                return {
                    "status": "HALT", "action": "TIER2_PLAN_UNRESOLVED", "run_id": run_id, "mode": "plan",
                    "open_findings": open_plan, "approval_targets": [f"dispute:{f['id']}" for f in open_plan],
                }, EXIT_HALT
            # v4 end of P2 R2: irreversible risk -> council; everything else becomes a binding P4 obligation.
            if peek:
                return {"status": "OK", "action": "P2_RESIDUAL_PENDING", "run_id": run_id, "open_findings": open_plan}, EXIT_OK
            to_council = [f["id"] for f in open_plan if policy.p2_residual(f) == "council" and not f.get("council_ran")]
            for f in open_plan:
                if policy.p2_residual(f) == "defer":
                    kstep(repo, state, {"type": "auto_defer", "id": f["id"], "verify_by": f.get("verify_by") or "P4 reviewers verify this obligation against the real code"})
                    metric(task, "obligations_deferred")
            if to_council and (err := open_council(repo, state, to_council, "p2_irreversible")):
                stuck = [f for f in task["findings"] if f["id"] in to_council]
                save_state(repo, state)
                return needs_decision(state, "PLAN_RISK_UNRESOLVED", stuck, [f"dispute:{f['id']}" for f in stuck], [f"Irreversible plan risk open after P2 R2; council unavailable ({err})."])
            save_state(repo, state)
            return _route(repo, state, peek)

    # P3 Implement (v4: bound to the P2 pass credential)
    if not task["candidate_tree"]:
        if stop := work_deadline_halt(state):
            return stop
        plan_items: list[dict[str, Any]] = []
        if v4 and not task["needs_p2"] and (repo / task["task_dir"] / "design.md").is_file():
            # design.md written after `start`: the task now needs the P2 risk gate before any code.
            if not (repo / task["task_dir"] / "implement.md").is_file():
                return {"status": "HALT", "action": "TIER2_HALT", "reason": "DESIGN_ADDED_REQUIRES_P2", "run_id": run_id, "missing": ["implement.md"]}, EXIT_HALT
            if peek:
                return {"status": "OK", "action": "P2_ACTIVATION_REQUIRED", "run_id": run_id, "task_dir": task["task_dir"]}, EXIT_OK
            need = int(state["review_policy"]["p2_high_risk_reviewers" if task["risk"] == "high" else "p2_default_reviewers"])
            task["p2_slots"] = select_p2_slots(state["plan_author_families"], state["reviewer_names"], state["roles"], need, task["risk"])
            task["needs_p2"] = True
            log_event(repo, state, "p2_activated", reason="design.md added after start", p2_slots=task["p2_slots"])
            save_state(repo, state)
            return _route(repo, state, peek)
        if v4 and task["needs_p2"]:
            cur_fp, cred = state_plan_fp(repo, state), task.get("p2_credential")
            valid = bool(cred) and cred["plan_fp"] == cur_fp and cred["base_sha"] == task["base_sha"]
            covered = all(task["slots"][s]["p2_fp"] == cur_fp for s in task["p2_slots"])
            if not valid and not cred and covered:
                if not peek:  # peek reports IMPLEMENT without persisting the credential
                    issue_p2_credential(repo, state, cur_fp)
                    save_state(repo, state)
            elif not valid:
                if peek:
                    return {"status": "OK", "action": "P2_REENTRY_REQUIRED", "run_id": run_id, "plan_fp": cur_fp, "credential": cred}, EXIT_OK
                limit = state["review_policy"].get("max_p2_reentries")
                if kernel.budget_left(task, "p2_reentry", limit) <= 0:
                    return needs_decision(state, "PLAN_MODIFIED_AFTER_P2", [], [], [
                        f"Plan contract docs changed after the P2 pass (credential {cred and cred['plan_fp']} != {cur_fp}) and the re-review budget is spent. "
                        "Revert the plan edits or `finish-run --abort`."])
                if problems := preflight(repo, state, "plan"):  # check before burning the one re-entry
                    return {"status": "OK", "action": "FIX_PREFLIGHT", "run_id": run_id, "mode": "plan", "problems": problems,
                            "message": "Plan changed after the P2 pass; fix these so it can be re-reviewed, then run `loop.py next`."}, EXIT_OK
                kstep(repo, state, {"type": "consume", "budget": "p2_reentry", "limit": limit})
                log_event(repo, state, "p2_reentry", previous=cred, plan_fp=cur_fp)
                task["p2_credential"] = None
                for s in task["p2_slots"]:
                    task["slots"][s]["p2_round"] = 0
                save_state(repo, state)
                return _route(repo, state, peek)
            plan_items = [{k: a.get(k) for k in ("id", "file", "summary", "fix", "reason")} for a in task.get("plan_advice") or []]
            plan_items += [{"id": f["id"], "file": f["file"], "summary": f["summary"], "verify_by": f.get("verify_by"), "obligation": True}
                           for f in task["findings"] if f["status"] == "deferred_to_p4"]
        if state["implementer_mode"] == "delegate" and not peek:
            stop, code, _ = gate_or_sleep(repo, state, ["implementer", "orchestrator"], "Quota floor before delegated P3 implementation")
            if stop:
                return stop, code or EXIT_HALT
            save_state(repo, state)
        return {"status": "OK", "action": "IMPLEMENT", "run_id": run_id, "task_dir": task["task_dir"], "implementer": state["roles"]["implementer"], "implementer_mode": state["implementer_mode"], "plan_findings_to_address": plan_items}, EXIT_OK

    # P4 Code review
    cand = task["candidate_tree"]
    if pend_code := [j for j in task["jobs"].values() if j["mode"] in ("code", "council") and j["status"] == "pending"]:
        return {"status": "OK", "action": "AWAIT_REPLIES", "run_id": run_id, "mode": "code", "candidate_tree": cand, "round": task["round"], "pending_jobs": [pending_job_summary(state, j) for j in pend_code]}, EXIT_OK

    base_tree, code_specs, skipped = git_out(repo, "rev-parse", f"{task['base_sha']}^{{tree}}"), [], False
    req_states = ("open", "disputed", "recheck_failed", "deferred_to_p4") if v4 else ("open", "disputed", "recheck_failed")
    for s in state["reviewer_names"]:
        cov = task["slots"][s]["covered"]
        req_all = [f["id"] for f in task["findings"] if f["slot"] == s and f["status"] in req_states]
        disp = [f["id"] for f in task["findings"] if f["slot"] == s and f["status"] == "disputed"]
        if cov is None:
            code_specs.append({"mode": "code", "scope": "full", "slot": s, "round": task["round"], "fingerprint": cand, "from_tree": base_tree, "required_ids": req_all})
        elif cov != cand:
            if not req_all and v4:
                files, err = diff_files(repo, cov, cand)
                auth = state.get("authorized_task_dirs") or [task["task_dir"]]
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
        legacy = {"round": task["round"], "findings": rc_failed, "approval_targets": [f"dispute:{f['id']}" for f in rc_failed], "rework_targets": [f"rework:{f['id']}" for f in rc_failed]}
        if v4:
            return needs_decision(state, "TIER2_DISPUTE", rc_failed, legacy["approval_targets"], ["Reviewer kept a disputed Blocker open after recheck."],
                                  [("waive", legacy["approval_targets"]), ("fix it in a rework", legacy["rework_targets"])], **legacy)
        return {"status": "HALT", "action": "TIER2_DISPUTE", "run_id": run_id, **legacy}, EXIT_HALT
    if v4 and (reopened := [f for f in task["findings"] if f["status"] == "ledger_reopened"]):
        keep, accept = [f"dispute:{f['id']}" for f in reopened], [f"rework:{f['id']}" for f in reopened]
        return needs_decision(state, "LEDGER_REOPEN", reopened, keep, ["A reviewer reopened a ledger decision with new evidence."],
                              [("keep the ledger decision", keep), ("accept the reopen and rework", accept)], rework_targets=accept)
    if open_f := [f for f in task["findings"] if f["status"] == "open"]:
        max_r = max_rounds_for(state)
        if task["round"] >= max_r:
            legacy = {"round": task["round"], "max_rounds": max_r, "open_findings": open_f, "waive_targets": [f"dispute:{f['id']}" for f in open_f],
                      "extend_target": f"extend:{cand}" if int(task["round_extensions"]) < 1 else None}
            if not v4:
                return {"status": "HALT", "action": "TIER2_MAX_ROUNDS_EXCEEDED", "run_id": run_id, **legacy}, EXIT_HALT
            critical = [f for f in open_f if f["severity"] == "blocker" or f.get("needs_decision")]
            if critical:
                ext = [legacy["extend_target"]] if legacy["extend_target"] else []
                return needs_decision(state, "TIER2_MAX_ROUNDS_EXCEEDED", critical, legacy["waive_targets"] + ext,
                                      ["Blocker-level findings remain open at the round cap."],
                                      [("waive all open findings", legacy["waive_targets"])] + ([("one more rework round", ext)] if ext else []), **legacy)
            fresh = [f["id"] for f in open_f if not f.get("council_ran")]
            budget = kernel.budget_left(task, "council_runs", state["review_policy"].get("max_council_runs"))
            if fresh and budget > 0 and not any(f.get("needs_stop") for f in open_f):
                if peek:
                    return {"status": "OK", "action": "COUNCIL_NEEDED", "run_id": run_id, "finding_ids": fresh}, EXIT_OK
                if not open_council(repo, state, fresh, "max_rounds"):
                    save_state(repo, state)
                    return _route(repo, state, peek)
            if peek:
                return {"status": "OK", "action": "STOPPED_WITH_EVIDENCE_PENDING", "run_id": run_id, "open_findings": open_f}, EXIT_OK
            return stop_with_evidence(repo, state, open_f, "max_rounds_with_non_blocker_residuals")
        if stop := work_deadline_halt(state):
            return stop
        if state["implementer_mode"] == "delegate" and not peek:
            stop, code, _ = gate_or_sleep(repo, state, ["implementer", "orchestrator"], f"Quota floor before R{task['round'] + 1} rework")
            if stop:
                return stop, code or EXIT_HALT
            save_state(repo, state)
        return {"status": "OK", "action": "REWORK", "run_id": run_id, "round": task["round"], "open_findings": open_f, "implementer": state["roles"]["implementer"]}, EXIT_OK

    hits, coverable = unauthorized_hits(repo, state) if v4 else (task["sensitive_hits"], [])
    if hits and f"sensitive:{cand}" not in task["approvals"]:
        legacy = {"candidate_tree": cand, "sensitive_hits": hits, "verification": task.get("verification"), "approval_target": f"sensitive:{cand}"}
        if v4:
            opts = [("approve these sensitive paths for this candidate", [f"sensitive:{cand}"])]
            if coverable:  # the declared plan scope covers some hits: approving it survives rework trees
                opts.append((f"approve the declared plan scope (covers {coverable})", [f"sensitive-scope:{state_plan_fp(repo, state)}"]))
            return needs_decision(state, "TIER2_SENSITIVE", [], [t for _, ts in opts for t in ts], [f"Sensitive paths outside the pre-authorized scope: {hits}"], opts, **legacy)
        return {"status": "HALT", "action": "TIER2_SENSITIVE", "run_id": run_id, **legacy}, EXIT_HALT
    return {"status": "OK", "action": "FINISH_TASK", "run_id": run_id, "candidate_tree": cand, "round": task["round"], "task_dir": task["task_dir"]}, EXIT_OK


# ---------------------------------------------------------------------------
# Subcommands
# ---------------------------------------------------------------------------

def validate_task_dir(repo: Path, raw_dir: str) -> str:
    rel = raw_dir.replace("\\", "/").strip().rstrip("/")
    while rel.startswith("./"):
        rel = rel[2:]
    if not rel.startswith(".trellis/tasks/") or rel.startswith(".trellis/tasks/archive") or ".." in rel.split("/"):
        halt("INVALID_TASK_DIR", task_dir=raw_dir)
    repo_real = repo.resolve()
    tasks_root = (repo / ".trellis" / "tasks").resolve()
    real = (repo / rel).resolve()  # symlinks must not escape .trellis/tasks (or a symlinked root) or land in the archive
    if tasks_root != repo_real / ".trellis" / "tasks" or tasks_root not in real.parents or real.is_relative_to(tasks_root / "archive"):
        halt("INVALID_TASK_DIR", task_dir=raw_dir, resolved=str(real))
    rel = real.relative_to(repo_real).as_posix()  # canonical spelling for dedupe / cycle checks
    if not (repo / rel / "prd.md").is_file():
        halt("TASK_DIR_OR_PRD_MISSING", task_dir=rel)
    return rel

def init_task_state(repo: Path, task_uid: str, task_dir: str, risk: str, state_or_cfg: dict[str, Any], plan_authors: list[str], rev_names: list[str], roles: dict[str, Any], v4: bool = False, sensitive_cli: list[str] | None = None) -> dict[str, Any]:
    needs_p2 = (repo / task_dir / "design.md").is_file() or risk == "high"
    if needs_p2 and not (repo / task_dir / "implement.md").is_file():
        halt("PLAN_INCOMPLETE", task_dir=task_dir, missing=["implement.md"])
    rpol = state_or_cfg["review_policy"]
    p2_need = int(rpol["p2_high_risk_reviewers"] if risk == "high" else rpol["p2_default_reviewers"])
    p2_slots = select_p2_slots(plan_authors, rev_names, roles, p2_need, risk) if needs_p2 else []
    extra: dict[str, Any] = {}
    if v4:
        if errs := [e for g in sensitive_cli or [] if (e := policy.validate_scope_glob(g))]:
            halt("INVALID_SENSITIVE_SCOPE", errors=errs)
        extra = json.loads(json.dumps(V4_TASK_DEFAULTS))
        extra["sensitive_scope"] = {"globs": list(sensitive_cli or []), "cli": list(sensitive_cli or []), "errors": []}
    return {
        **extra,
        "task_uid": task_uid, "task_dir": task_dir, "risk": risk, "base_sha": git_out(repo, "rev-parse", "HEAD"),
        "needs_p2": needs_p2, "p2_slots": p2_slots, "p2_reviewed_fp": None, "schema_halted": None,
        "round": 0, "round_extensions": 0, "candidate_tree": None, "code_reviewed_trees": [],
        "registered_checks": [], "verification": None, "sensitive_hits": [], "rule_or_test_hits": [],
        "slots": {s: {"covered": None, "p2_done": False, "p2_round": 0, "p2_fp": None, "active_job_id": None} for s in rev_names},
        "jobs": {}, "job_seq": 0, "findings": [], "approvals": {}, "hard_rejects": {},
        "finish": {"stage": None, "title": None, "summary": None, "branch": None, "work_sha": None, "idempotency_key": None},
    }

def check_clean_except(repo: Path, allowed_dirs: list[str], v4: bool = False) -> None:
    if has_staged_changes(repo):
        halt("STAGED_CHANGES_PRESENT")
    if dirty := [p for p in list_dirty_paths(repo, v4) if not is_under_any(p, allowed_dirs)]:
        halt("DIRTY_WORKTREE", files=dirty)

def cmd_start(args: argparse.Namespace) -> None:
    repo = git_root()
    with RepoLock(repo):
        if args.run:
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
            next_dir = validate_task_dir(repo, args.task_dir)
            if next_dir not in state.get("queue", []):
                halt("UNAUTHORIZED_TASK_DIR", task_dir=next_dir, queue=state.get("queue", []))
            check_clean_except(repo, state["queue"], is_v4(state))
            # Split siblings inherit the parent's risk (never downgraded), scope, and split depth.
            meta = (state.get("queue_meta") or {}).get(next_dir) or {}
            risk = "high" if "high" in (args.risk, meta.get("risk")) else (args.risk or meta.get("risk") or "normal")
            scope = list(dict.fromkeys((meta.get("sensitive_cli") or []) + list(args.sensitive_scope or [])))
            new_task = init_task_state(repo, f"t{int(state.get('task_seq', 1)) + 1}", next_dir, risk, state, state["plan_author_families"], state["reviewer_names"], state["roles"], is_v4(state), scope)
            if meta.get("split_parent"):
                new_task["split_parent"] = meta["split_parent"]
            state["queue"].remove(next_dir)
            state["task_seq"] = int(state.get("task_seq", 1)) + 1
            state["code_author_families"] = [state["roles"]["implementer"]["family"]]
            state["task"] = new_task
            log_event(repo, state, "task_start", task_dir=next_dir)
            save_state(repo, state)
            emit(*route(repo, state))

        if not args.owner_thread or not args.orchestrator_family:
            halt("MISSING_REQUIRED_ARGS", need=["--owner-thread", "--orchestrator-family"])
        if existing := read_lease(repo):
            halt("ACTIVE_RUN_ALREADY_EXISTS", lease=existing)
        branch = git_out(repo, "rev-parse", "--abbrev-ref", "HEAD")
        if not branch or branch in ("HEAD", "main", "master"):
            halt("PROTECTED_OR_DETACHED_BRANCH", branch=branch)
        if not runtime_gitignored(repo):
            halt("RUNTIME_NOT_GITIGNORED")
        task_dir = validate_task_dir(repo, args.task_dir)
        queue = list(dict.fromkeys(q for q in (validate_task_dir(repo, x) for x in (args.queue.split(",") if args.queue else []) if x.strip()) if q != task_dir))
        authorized_dirs = [task_dir] + queue
        check_clean_except(repo, authorized_dirs, int(json.loads(Path(args.config).read_text(encoding="utf-8")).get("schema_version") or 3) >= 4)

        cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
        orch_fam = args.orchestrator_family
        imp_spec = args.implementer or cfg.get("default_implementer_mode", "self")
        if imp_spec == "self":
            imp_mode, imp_fam = "self", orch_fam
        elif imp_spec.startswith("delegate:"):
            imp_mode, imp_fam = "delegate", imp_spec.split(":", 1)[1].strip()
        else:
            halt("INVALID_IMPLEMENTER_SPEC", spec=imp_spec)

        rev_fams = [x.strip() for x in args.reviewers.split(",") if x.strip()] if args.reviewers else list(cfg["review_order_by_author_family"].get(imp_fam, []))
        if len(rev_fams) < 2:
            halt("NEED_TWO_HETEROGENEOUS_REVIEWERS", reviewers=rev_fams)

        risk = args.risk or "normal"
        roles = {
            "orchestrator": make_slot(orch_fam, cfg, "orchestrator"),
            "implementer": make_slot(imp_fam, cfg, "implementer", use_high=(risk == "high")),
        }
        rev_names = [f"reviewer_{i}" for i in range(1, len(rev_fams) + 1)]
        for sname, rfam in zip(rev_names, rev_fams):
            roles[sname] = make_slot(rfam, cfg, sname, use_high=(risk == "high"))
        apply_overrides(roles, args.override_target or [], args.override_source or [], cfg)

        code_authors = [roles["implementer"]["family"]]
        plan_authors = [args.planner_family] if args.planner_family else list(dict.fromkeys([orch_fam, roles["orchestrator"]["family"]]))
        if errs := check_heterogeneity(code_authors, {s: roles[s] for s in rev_names}):
            halt("HETEROGENEITY_VIOLATION", errors=errs)

        ts = now_utc().strftime("%Y%m%dT%H%M%SZ")
        run_id = f"dl-{ts}-{hashlib.sha1(f'{ts}:{task_dir}:{os.getpid()}'.encode()).hexdigest()[:6]}"
        wall_s = int(cfg["budget"].get("max_wall_time_seconds", 28800))
        rpol = {**cfg["review_policy"], "max_code_review_rounds": min(MAX_ROUNDS_HARD_CAP, max(1, int(cfg["review_policy"].get("max_code_review_rounds", MAX_ROUNDS_HARD_CAP))))}
        rpol.setdefault("max_dispute_rechecks", 2)
        schema = 4 if int(cfg.get("schema_version") or 3) >= 4 else 3  # v3 configs keep v3 policy end to end
        state = {
            "schema_version": schema, "run_id": run_id, "status": "active", "owner_thread_id": args.owner_thread,
            "branch": branch, "head_sha": git_out(repo, "rev-parse", "HEAD"), "created_at": iso_now(), "updated_at": iso_now(),
            "deadline_at": (now_utc() + dt.timedelta(seconds=wall_s)).astimezone().isoformat(timespec="seconds"),
            "implementer_mode": imp_mode, "plan_author_families": plan_authors, "code_author_families": code_authors,
            "reviewer_names": rev_names, "roles": roles, "quota_policy": cfg["quota_policy"],
            "review_policy": rpol, "sensitive_globs": cfg["sensitive_globs"],
            "budget": {"max_tasks_per_run": args.max_tasks if args.max_tasks is not None else int(cfg["budget"].get("max_tasks_per_run", 1)), "max_wall_time_seconds": wall_s},
            "authorized_task_dirs": authorized_dirs, "queue": queue, "task_seq": 1, "tasks_completed": 0, "completed_tasks": [],
            "pause": {"active": False, "generation": 0, "last_slot_resets": {}},
            "stats": {"slots": {}, "task_rounds": [], "quota_sleeps": 0, "sleep_total_s": 0.0}, "stats_written": False,
            "task": init_task_state(repo, "t1", task_dir, risk, {"review_policy": rpol}, plan_authors, rev_names, roles, schema >= 4, args.sensitive_scope),
        }
        if args.sensitive_scope and schema < 4:
            halt("SENSITIVE_SCOPE_REQUIRES_V4_CONFIG")
        log_event(repo, state, "task_start", task_dir=task_dir, schema_version=schema)
        save_state(repo, state)
        atomic_json(rt_dir(repo) / "active-run.json", {"run_id": run_id, "owner_thread_id": args.owner_thread, "acquired_at": iso_now()})
        emit(*route(repo, state))

def cmd_next(args: argparse.Namespace) -> None:
    repo = git_root()
    if args.peek:
        emit(*route(repo, load_state(repo, args.run), peek=True))
    with RepoLock(repo):
        assert_lease(repo, args.run)
        emit(*route(repo, load_state(repo, args.run)))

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
        hook_recovery = task["finish"]["stage"] == "hook_modified_tree"
        if hook_recovery:
            if git_out(repo, "rev-parse", "HEAD") != task["base_sha"]:
                halt("HOOK_MODIFIED_TREE_NOT_RESET", base_sha=task["base_sha"], recovery=f"Run `git reset --mixed {task['base_sha']}` before re-snapshotting.")
            task["finish"] = {"stage": None, "title": None, "summary": None, "branch": None, "work_sha": None, "idempotency_key": None}
        elif task["finish"]["stage"] is not None:
            halt("FINISH_ALREADY_IN_PROGRESS")
        if task.get("terminal_state"):
            halt("TASK_TERMINAL", terminal_state=task["terminal_state"])
        if is_v4(state) and not task["needs_p2"] and (repo / task["task_dir"] / "design.md").is_file():
            halt("DESIGN_ADDED_REQUIRES_P2", recovery=(
                "design.md was added after start. Before the first snapshot: run `loop.py next` to run the P2 risk gate. "
                "After it: remove design.md, or `finish-run --abort` and restart so the plan is risk-gated."))
        if not task["candidate_tree"] and task.get("schema_halted"):
            halt("TIER2_SCHEMA_HALT", schema_halted=task["schema_halted"])
        if not task["candidate_tree"] and task["needs_p2"]:
            if (
                any(int(task["slots"][s]["p2_round"]) < 1 for s in task["p2_slots"])
                or any(j["mode"] in ("plan", "council") and j["status"] == "pending" for j in task["jobs"].values())
                or any(f["mode"] == "plan" and f["status"] in (LIVE_P2 if is_v4(state) else ("open", "disputed", "recheck_failed")) for f in task["findings"])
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
        gated = ("disputed", "recheck_failed", "council_pending", "ledger_reopened") if is_v4(state) else ("disputed", "recheck_failed")
        if blocking_disp := [f["id"] for f in task["findings"] if f["status"] in gated]:
            halt("UNRESOLVED_DISPUTE_OR_TIER2_DECISION", findings=blocking_disp)
        if pend := [j["job_id"] for j in task["jobs"].values() if j["mode"] == "council" and j["status"] == "pending"]:
            halt("UNRESOLVED_DISPUTE_OR_TIER2_DECISION", pending_council_jobs=pend)
        if git_out(repo, "rev-parse", "--abbrev-ref", "HEAD") != state["branch"]:
            halt("BRANCH_CHANGED")

        new_authors = list(dict.fromkeys(state["code_author_families"] + [args.actor_family]))
        if errs := check_heterogeneity(new_authors, {s: state["roles"][s] for s in state["reviewer_names"]}):
            halt("HETEROGENEITY_VIOLATION", errors=errs)

        tree_before, err = compute_snapshot_tree(repo, task["base_sha"], is_v4(state))
        if err or not tree_before:
            halt("SNAPSHOT_FAILED", EXIT_TAMPERED, detail=err)
        base_tree = git_out(repo, "rev-parse", f"{task['base_sha']}^{{tree}}")
        if tree_before == base_tree:
            halt("EMPTY_SNAPSHOT")

        all_changed, derr = diff_files(repo, base_tree, tree_before)
        if all_changed is None:
            halt("DIFF_FAILED", detail=derr)
        auth_dirs = state.get("authorized_task_dirs") or [task["task_dir"]]
        unauth_tasks = [p for p in all_changed if p.startswith(".trellis/tasks/") and not is_under_any(p, auth_dirs)]
        if unauth_tasks:
            halt("UNAUTHORIZED_TASK_DIR_MODIFIED", files=unauth_tasks, authorized=auth_dirs)

        prev_cand = task["candidate_tree"]
        advances = prev_cand is not None and tree_before != prev_cand and prev_cand in task["code_reviewed_trees"]
        max_r = max_rounds_for(state)
        if advances and task["round"] >= max_r and not hook_recovery:
            halt("MAX_ROUNDS_EXCEEDED", round=task["round"], max_rounds=max_r)

        checks = list(dict.fromkeys(task["registered_checks"] + (args.check or [])))
        attests = list(args.attest or [])
        if not checks and not attests and not args.no_checks_reason:
            emit({"status": "OK", "action": "FIX_CHECKS", "reason": "MISSING_VERIFICATION_EVIDENCE", "message": "Pass --check, --attest, or --no-checks-reason."})

        results, chunks, failed = [], [], False
        log_p = rt_dir(repo) / state["run_id"] / task["task_uid"] / f"checks-r{task['round'] + (1 if advances or prev_cand is None else 0)}.log"
        for cmd in checks:
            t0 = time.monotonic()
            try:
                r = run_cmd(["sh", "-c", cmd], cwd=repo, timeout=600)
                rc, out, er = r.returncode, r.stdout, r.stderr
            except subprocess.TimeoutExpired:
                rc, out, er = 124, "", "Timed out after 600s"
            dur = round(time.monotonic() - t0, 2)
            results.append({"cmd": cmd, "exit_code": rc, "duration_s": dur})
            chunks.append(f"$ {cmd} (rc={rc}, {dur}s)\n{out}\n{er}\n")
            if rc != 0:
                failed = True
                continue
            if git_out(repo, "rev-parse", "--abbrev-ref", "HEAD") != state["branch"]:
                atomic_write(log_p, "\n---\n".join(chunks))
                emit({"status": "OK", "action": "FIX_CHECKS", "reason": "CHECK_MUTATED_WORKTREE", "cmd": cmd, "detail": "Branch changed during check", "log_path": str(log_p)})
            tree_mid, err_mid = compute_snapshot_tree(repo, task["base_sha"], is_v4(state))
            if err_mid or tree_mid != tree_before:
                atomic_write(log_p, "\n---\n".join(chunks))
                mutated = (diff_files(repo, tree_before, tree_mid)[0] or ["<diff unavailable>"]) if tree_mid else []
                emit({"status": "OK", "action": "FIX_CHECKS", "reason": "CHECK_MUTATED_WORKTREE", "cmd": cmd, "mutated_files": mutated, "detail": err_mid, "log_path": str(log_p)})

        if chunks:
            atomic_write(log_p, "\n---\n".join(chunks))
        if failed:
            emit({"status": "OK", "action": "FIX_CHECKS", "checks": results, "log_path": str(log_p)})

        state["code_author_families"] = new_authors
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
        pin_tree_ref(repo, state["run_id"], task["task_uid"], tree_before)
        changed = [p for p in all_changed if not is_under_any(p, auth_dirs)]
        task["sensitive_hits"] = match_globs(changed, state["sensitive_globs"])
        task["rule_or_test_hits"] = match_globs(changed, RULE_TEST_GLOBS)
        if is_v4(state):
            task["product_diff"] = sorted(changed)
            log_event(repo, state, "snapshot", candidate_tree=tree_before, round=task["round"], files=len(changed))
        task["verification"] = {
            "tree": tree_before, "checks": results, "attestations": attests,
            "no_checks_reason": args.no_checks_reason, "log_path": str(log_p) if chunks else None,
        }
        save_state(repo, state)
        emit(*route(repo, state))

def verify_tamper(repo: Path, state: dict[str, Any], job: dict[str, Any]) -> str | None:
    task = state["task"]
    if git_out(repo, "rev-parse", "--abbrev-ref", "HEAD") != state["branch"]:
        return "Branch changed during review"
    if git_out(repo, "rev-parse", "HEAD") != task["base_sha"]:
        return "HEAD moved during review"
    if job["mode"] == "plan" or (job["mode"] == "council" and not task["candidate_tree"]):
        cur_fp = state_plan_fp(repo, state)
        if not matches_plan_fp(repo, task["task_dir"], job["fingerprint"], cur_fp):
            return "Plan files changed during P2 review"
        dirty = [p for p in list_dirty_paths(repo, is_v4(state)) if not is_under_any(p, state.get("authorized_task_dirs") or [task["task_dir"]])]
        return f"Unexpected changes during P2: {dirty}" if (dirty or has_staged_changes(repo, task["base_sha"])) else None
    tree, err = compute_snapshot_tree(repo, task["base_sha"], is_v4(state))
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
        targets: list[tuple[dict[str, Any], Path]] = []
        if args.job:
            job = task["jobs"].get(args.job)
            if not job or job["status"] != "pending":
                halt("STALE_OR_UNKNOWN_REVIEW_JOB", job_id=args.job)
            rp = Path(args.file) if args.file else Path(job["reply_path"])
            if not rp.is_file():
                halt("REPLY_FILE_MISSING", path=str(rp))
            targets.append((job, rp))
        else:
            pending = sorted((x for x in task["jobs"].values() if x["status"] == "pending"), key=lambda x: x["slot"])
            if not pending:
                halt("NO_PENDING_REVIEW_JOBS")
            for j in pending:
                rp = Path(j["reply_path"])
                if rp.is_file() and rp.read_text(encoding="utf-8").strip():
                    targets.append((j, rp))
            if not targets:
                emit(*route(repo, state, peek=True))

        for job, _ in targets:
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
        for job, rp in targets:
            res, err = parse_and_apply_reply(repo, state, job, rp.read_text(encoding="utf-8"), rp)
            log_event(repo, state, "ingest", job_id=job["job_id"], error=err, verdict=(res or {}).get("verdict"), added=(res or {}).get("added_findings"))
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
        save_state(repo, state)
        if rejected:
            if exceeded:
                emit({"status": "HALT", "action": "TIER2_SCHEMA_HALT", "ingested": ingested, "rejected": rejected}, EXIT_HALT)
            nxt, ncode = route(repo, state)
            emit({"status": "SCHEMA_ERROR", "ingested": ingested, "rejected": rejected, "next": nxt}, EXIT_SCHEMA_ERR if ncode == EXIT_OK else ncode)
        nxt, code = route(repo, state)
        nxt["ingested"] = ingested
        emit(nxt, code)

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
        f = next((x for x in task["findings"] if x["id"] == args.id), None)
        if not f or f["status"] != "open":
            halt("FINDING_NOT_OPEN", id=args.id)
        if int(f.get("dispute_count", 0)) >= int(state["review_policy"].get("max_dispute_rechecks", 2)):
            halt("DISPUTE_RECHECK_LIMIT_REACHED", id=args.id)
        if is_v4(state) and f["severity"] != "blocker" and not f.get("council_ran"):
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
        if not f or f["status"] not in ("recheck_failed", "ledger_reopened"):
            halt("FINDING_NOT_RECHECK_FAILED", id=fid)
        if f["mode"] == "plan" and f["status"] == "recheck_failed" and not task["candidate_tree"] and int(task["slots"][f["slot"]]["p2_round"]) >= 2:
            halt("PLAN_REWORK_LIMIT_REACHED", id=fid)  # only a P2-phase limit; deferred obligations are reworked in code
        if f["status"] == "ledger_reopened":
            kstep(repo, state, {"type": "ledger_reopen_accept", "id": fid})
        else:
            f["status"] = "open"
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
        cur_tree, err = compute_snapshot_tree(repo, task["base_sha"], is_v4(state))
        if err or cur_tree != cand:
            halt("TAMPERED_WORKTREE", EXIT_TAMPERED, detail=err or f"tree {cur_tree} != {cand}")
        task["round_extensions"] = 1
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
        if both := sorted(ids("dispute") & ids("rework")):
            halt("CONTRADICTORY_APPROVAL", detail=f"cannot both waive and rework {both}", targets=targets)
        pre = route(repo, state, peek=True)[0] if any(t.startswith("extend:") for t in targets) else None
        if pre is not None:
            open_ids = {f["id"] for f in task["findings"] if f["status"] == "open"}
            if open_ids and open_ids <= {t.split(":", 1)[1] for t in targets if t.startswith("dispute:")}:
                halt("CONTRADICTORY_APPROVAL", detail="extend:<tree> with every open finding waived leaves nothing to rework", targets=targets)
        # All-or-nothing: any invalid target halts before the state (or any event) is saved.
        for t in targets:
            apply_approval(repo, state, t, rec, pre)
        grace = now_utc() + dt.timedelta(hours=2)
        existing_grace = parse_iso(task.get("approve_grace_until"))
        task["approve_grace_until"] = max(existing_grace or grace, grace).isoformat()
        if is_v4(state):
            metric(task, "human_interrupts")
            log_event(repo, state, "approve", targets=targets, user_said=rec["user_said"])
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
        cur_tree, err = compute_snapshot_tree(repo, cur_hd, is_v4(state))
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

def inspect_journal_state(repo: Path, work_sha: str, auto_on: bool, v4: bool = False) -> dict[str, Any]:
    short_sha = work_sha[:7]
    ws = repo / ".trellis" / "workspace"
    journals = [p for p in (ws.rglob("journal-*.md") if ws.exists() else []) if short_sha in p.read_text(encoding="utf-8", errors="ignore")]
    all_indexes = list(ws.rglob("index.md")) if ws.exists() else []
    indexes = [p for p in all_indexes if short_sha in p.read_text(encoding="utf-8", errors="ignore")]
    in_journal = bool(journals)
    in_index = (not all_indexes) or bool(indexes)
    matched_rels = sorted({str(p.relative_to(repo)).replace("\\", "/") for p in (journals + indexes)})
    committed = bool(
        auto_on and in_journal and in_index and not list_dirty_paths(repo, v4)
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
        if git_out(repo, "rev-parse", "--abbrev-ref", "HEAD") != state["branch"]:
            halt("BRANCH_CHANGED")
        if fin["stage"] == "done":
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
            work_sha = fin.get("work_sha") or git_out(
                repo, "log", "--format=%H", "-n", "1", "--fixed-strings", "--all-match",
                f"--grep=Dev-Loop-Run: {state['run_id']}", f"--grep=Dev-Loop-Task: {task['task_dir']}", f"{task['base_sha']}..HEAD",
            )
            if not work_sha:
                reuse_index = False
                if git_out(repo, "rev-parse", "HEAD") == task["base_sha"] and has_staged_changes(repo, task["base_sha"]):
                    idx_tree = git_out(repo, "write-tree")
                    wt_matches_idx = run_cmd(["git", "diff", "--quiet", "--", ".", *ledger_spec(is_v4(state))], cwd=repo).returncode == 0
                    no_untracked = not git_out(repo, "ls-files", "--others", "--exclude-standard", "--", ".", *ledger_spec(is_v4(state)))
                    if idx_tree == task["candidate_tree"] and wt_matches_idx and no_untracked:
                        reuse_index = True
                    else:
                        halt("TAMPERED_WORKTREE", EXIT_TAMPERED, detail="Real git index has staged changes that do not match candidate_tree.")
                if not reuse_index:
                    cur_tree, err = compute_snapshot_tree(repo, task["base_sha"], is_v4(state))
                    if err or cur_tree != task["candidate_tree"]:
                        halt("TAMPERED_WORKTREE", EXIT_TAMPERED, detail=err or f"tree {cur_tree} != {task['candidate_tree']}")
                    if run_cmd(["git", "add", "-A", "--", ".", *ledger_spec(is_v4(state))], cwd=repo).returncode != 0:
                        halt("GIT_ADD_FAILED")
                    if git_out(repo, "write-tree") != task["candidate_tree"]:
                        run_cmd(["git", "reset", "-q", "--mixed", "HEAD"], cwd=repo)
                        halt("STAGED_TREE_MISMATCH", EXIT_TAMPERED)
                v = task.get("verification") or {}
                c_str = f"{len(v['checks'])}/{len(v['checks'])}" if v.get("checks") else f"none({v.get('no_checks_reason') or 'attest-only'})"
                revs = ",".join(state["roles"][s]["family"] for s in state["reviewer_names"])
                stamp = f"checks={c_str} attest={len(v.get('attestations') or [])} reviews={revs} rounds={task['round']}"
                if waived := [f["id"] for f in task["findings"] if f["status"] == "accepted_dispute"]:
                    stamp += " waived=" + ",".join(waived)
                msg = f"{fin['title']}\n\n{fin['summary']}\n\nDev-Loop-Run: {state['run_id']}\nDev-Loop-Task: {task['task_dir']}\nDev-Loop-Verified: {stamp}\n"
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
            task_key = f"{state['run_id']}:{task['task_uid']}:{task['task_dir']}"
            fin["idempotency_key"] = f"dl-{hashlib.sha1(task_key.encode()).hexdigest()[:16]}-{work_sha[:12]}"
            ctree = git_out(repo, "rev-parse", f"{work_sha}^{{tree}}")
            if ctree != task["candidate_tree"]:
                fin.update({"stage": "hook_modified_tree", "committed_tree": ctree})
                save_state(repo, state)
                emit({
                    "status": "HALT", "action": "TIER2_HOOK_MODIFIED_TREE", "reason": "HOOK_MODIFIED_TREE",
                    "work_sha": work_sha, "base_sha": task["base_sha"], "candidate_tree": task["candidate_tree"],
                    "committed_tree": ctree, "recovery": f"git reset --mixed {task['base_sha']} && re-run loop.py snapshot",
                }, EXIT_HALT)
            fin["stage"] = "archive"
            save_state(repo, state)

        work_sha, task_name, auto_on = fin["work_sha"], Path(task["task_dir"]).name, trellis_auto_commit_enabled(repo)
        if fin["stage"] == "archive":
            if (repo / task["task_dir"]).exists():
                ar = run_cmd([sys.executable, "./.trellis/scripts/task.py", "archive", task_name], cwd=repo,
                             env={"TRELLIS_CONTEXT_ID": state["owner_thread_id"]})
                if ar.returncode != 0:
                    halt("ARCHIVE_FAILED", stderr=ar.stderr.strip(), stdout=ar.stdout.strip())
            matches = list((repo / ".trellis" / "tasks" / "archive").glob(f"*/{task_name}"))
            if (repo / task["task_dir"]).exists() or not matches:
                halt("ARCHIVE_VERIFICATION_FAILED", task_dir=task["task_dir"])
            if run_cmd(["git", "merge-base", "--is-ancestor", work_sha, "HEAD"], cwd=repo).returncode != 0:
                halt("WORK_COMMIT_NOT_ANCESTOR")
            arch_rel = str(matches[0].relative_to(repo)).replace("\\", "/")
            child_files: list[str] = []
            tj_res = run_cmd(["git", "show", f"{work_sha}:{task['task_dir']}/task.json"], cwd=repo)
            if tj_res.returncode == 0:
                try:
                    tj = json.loads(tj_res.stdout)
                    for ch in (tj.get("children") or []) if isinstance(tj, dict) else []:
                        if isinstance(ch, str) and ch.strip():
                            child_files.append(f".trellis/tasks/{Path(ch.strip()).name}/task.json")
                except json.JSONDecodeError:
                    pass
            archive_scope = [task["task_dir"], arch_rel] + child_files
            fin["archive_paths"] = archive_scope
            if auto_on:
                dirty = list_dirty_paths(repo, is_v4(state))
                if dirty and all(is_under_any(p, [task["task_dir"], arch_rel]) or p in child_files for p in dirty):
                    run_cmd(["git", "add", "-A", "--", *archive_scope], cwd=repo)
                    cr = run_cmd(["git", "commit", "-m", f"chore(trellis): archive {task_name}"], cwd=repo)
                    if cr.returncode != 0:
                        halt("ARCHIVE_COMMIT_RECOVERY_FAILED", stderr=cr.stderr.strip())
                    dirty = list_dirty_paths(repo, is_v4(state))
                if dirty:
                    halt("ARCHIVE_LEFT_DIRTY_WORKTREE", files=dirty)
                if git_out(repo, "ls-tree", "-r", "--name-only", "HEAD", "--", task["task_dir"]) or not git_out(repo, "ls-tree", "-r", "--name-only", "HEAD", "--", arch_rel):
                    halt("ARCHIVE_NOT_IN_HEAD")
                fin["archive_sha"] = git_out(repo, "rev-parse", "HEAD")
            fin["stage"] = "journal"
            save_state(repo, state)

        if fin["stage"] == "journal":
            add_sess_py = repo / ".trellis" / "scripts" / "add_session.py"
            has_idem = add_sess_py.is_file() and "--idempotency-key" in add_sess_py.read_text(encoding="utf-8", errors="ignore")
            jst = inspect_journal_state(repo, work_sha, auto_on, is_v4(state))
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
                        dirty = list_dirty_paths(repo, is_v4(state))
                        matched = set(jst["matched_files"])
                        if dirty and matched and all(p in matched for p in dirty):
                            run_cmd(["git", "add", "--", *sorted(matched)], cwd=repo)
                            cr = run_cmd(["git", "commit", "-m", f"chore(trellis): session {fin['title']}"], cwd=repo)
                            if cr.returncode != 0:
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

            jst2 = inspect_journal_state(repo, work_sha, auto_on, is_v4(state))
            if not (jst2["committed"] if auto_on else (jst2["in_journal"] and jst2["in_index"])):
                halt("JOURNAL_VERIFICATION_FAILED", short_sha=work_sha[:7], state=jst2, dirty=list_dirty_paths(repo, is_v4(state)))
            if auto_on:
                fin["journal_sha"] = git_out(repo, "rev-parse", "HEAD")
            fin["stage"] = "done"

        cleanup_refs(repo, state["run_id"], task["task_uid"])
        state["head_sha"] = git_out(repo, "rev-parse", "HEAD")
        state["tasks_completed"] = int(state.get("tasks_completed", 0)) + 1
        state["stats"]["task_rounds"].append(task["round"])
        state["completed_tasks"].append({
            "task_uid": task["task_uid"], "task_dir": task["task_dir"], "work_sha": work_sha,
            "archive_sha": fin.get("archive_sha"), "journal_sha": fin.get("journal_sha"),
            "rounds": task["round"], "completed_at": iso_now(),
        })
        if is_v4(state):
            kstep(repo, state, {"type": "terminal", "state": "PASS", "reason": "finish_task"})
            append_stats(repo, [task_stats_row(state, "PASS")])
        save_state(repo, state)
        payload, code = route(repo, state)
        payload["finished_task"] = state["completed_tasks"][-1]
        emit(payload, code)

def cmd_finish_run(args: argparse.Namespace) -> None:
    repo = git_root()
    with RepoLock(repo):
        state = load_state(repo, args.run)
        if state["status"] == "active":
            assert_lease(repo, args.run)
            stopped = state["task"].get("terminal_state") == "STOPPED_WITH_EVIDENCE"
            if not args.abort and state["task"]["finish"]["stage"] != "done" and not stopped:
                halt("TASK_NOT_FINISHED_USE_ABORT")
            state["status"] = "aborted" if args.abort else "stopped_with_evidence" if stopped else "completed"
            state["finished_at"] = iso_now()
            if is_v4(state) and args.abort and state["task"]["finish"]["stage"] != "done" and not stopped:
                append_stats(repo, [task_stats_row(state, "ABORTED")])

        cleaned = cleanup_refs(repo, state["run_id"])
        rows: list[dict[str, Any]] = []
        if not state.get("stats_written"):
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
                    if (c := council.get(row.get("family"))) and c.get("votes"):
                        row["council_dismiss_rate"] = round(c["dismiss"] / c["votes"], 2)
            append_stats(repo, rows)
            state["stats_written"] = True

        save_state(repo, state)
        if (lease := read_lease(repo)) and lease.get("run_id") == state["run_id"]:
            try:
                (rt_dir(repo) / "active-run.json").unlink()
            except FileNotFoundError:
                pass
        out = {"status": "OK", "action": "DONE", "run_id": state["run_id"], "run_status": state["status"], "refs_cleaned": cleaned, "stats_rows": rows}
        if state["task"].get("evidence_ref"):  # also on --abort: the pinned evidence tree outlives the run
            out.update(preserved_evidence_ref=state["task"]["evidence_ref"], unprocessed_queue=state.get("queue") or [])
        emit(out)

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
        if not args.verify.strip():
            halt("EMPTY_VERIFY_BY")
        if not f or f["mode"] != "plan" or f["status"] != "open" or task["candidate_tree"]:
            halt("FINDING_NOT_DEFERRABLE", id=args.id, status=f and f["status"])
        if f.get("class") == "irreversible":
            halt("IRREVERSIBLE_NOT_DEFERRABLE", id=args.id)
        kstep(repo, state, {"type": "defer", "id": f["id"], "verify_by": args.verify.strip()})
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
        children = list(dict.fromkeys(validate_task_dir(repo, x) for x in (args.children or "").split(",") if x.strip()))
        if not 2 <= len(children) <= 3:
            halt("INVALID_SPLIT_CHILD_COUNT", children=children)
        done = {c["task_dir"] for c in state.get("completed_tasks") or []}
        for c in children:
            if is_under_any(c, [parent]) or is_under_any(parent, [c]) or c in done or c in state.get("queue", []):
                halt("SPLIT_CYCLE_OR_DUPLICATE", child=c)
            try:
                meta = json.loads((repo / c / "task.json").read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                halt("SPLIT_CHILD_TASK_JSON_INVALID", child=c)
            if not isinstance(meta, dict) or str(meta.get("parent") or "").strip().rstrip("/") not in (parent, Path(parent).name):
                halt("SPLIT_CHILD_PARENT_MISMATCH", child=c, parent=parent)
            if meta.get("children"):
                halt("SPLIT_DEPTH_EXCEEDED", child=c)
            if ((repo / c / "design.md").is_file() or task["risk"] == "high") and not (repo / c / "implement.md").is_file():
                halt("PLAN_INCOMPLETE", task_dir=c, missing=["implement.md"])
        total = int(state["tasks_completed"]) + len(children) + len(state.get("queue") or [])
        if total > MAX_RUN_TASKS:
            halt("SPLIT_TASK_CAP_EXCEEDED", total=total, cap=MAX_RUN_TASKS)
        auth = list(dict.fromkeys((state.get("authorized_task_dirs") or [parent]) + children))
        check_clean_except(repo, auth, True)
        scope = list((task.get("sensitive_scope") or {}).get("cli") or [])
        # Build the first child before touching state/stats/events so a failure leaves nothing behind.
        child = init_task_state(repo, f"t{int(state.get('task_seq', 1)) + 1}", children[0], task["risk"], state, state["plan_author_families"], state["reviewer_names"], state["roles"], True, scope)
        child["split_parent"] = parent
        for j in task["jobs"].values():
            if j["status"] == "pending":
                j["status"] = "stale"
        state["budget"]["max_tasks_per_run"] = min(MAX_RUN_TASKS, max(int(state["budget"]["max_tasks_per_run"]), total))
        state["authorized_task_dirs"] = auth
        state.setdefault("splits", []).append({"parent": parent, "task_uid": task["task_uid"], "children": children, "recommendation": task.get("split"), "at": iso_now()})
        for c in children[1:]:
            state.setdefault("queue_meta", {})[c] = {"split_parent": parent, "risk": task["risk"], "sensitive_cli": scope}
        append_stats(repo, [task_stats_row(state, "SPLIT")])
        log_event(repo, state, "split", parent=parent, children=children)
        state["queue"] = children[1:] + [q for q in state.get("queue") or [] if q not in children]
        state["task_seq"] = int(state.get("task_seq", 1)) + 1
        state["task"] = child
        log_event(repo, state, "task_start", task_dir=children[0], split_parent=parent)
        save_state(repo, state)
        emit(*route(repo, state))

def cmd_ledger(args: argparse.Namespace) -> None:
    repo = git_root()
    if args.action == "list":
        emit({"status": "OK", "path": ledger.LEDGER_REL, "entries": ledger.read(repo)})
    if not args.kind or not (args.text or "").strip():
        halt("LEDGER_ADD_NEEDS_KIND_AND_TEXT", kinds=list(ledger.KINDS))
    if args.kind == "waive_class" and not args.cls:
        halt("WAIVE_CLASS_NEEDS_CLASS")
    cls = policy.normalize_class(args.cls) if args.cls else None
    if args.cls and not cls:
        halt("UNKNOWN_FINDING_CLASS", cls=args.cls, allowed=sorted(policy.CLASSES))
    with RepoLock(repo):
        rec = ledger.append(repo, {
            "kind": args.kind, "match": {"globs": list(args.glob or []), "class": cls}, "text": args.text.strip(),
            "by": "user", "run_id": args.run, "created_at": iso_now(),
        })
    emit({"status": "OK", "entry": rec,
          "note": "dont/waive_class entries auto-settle findings only once committed: runs read them from the task's base_sha." if rec["kind"] in ledger.SETTLING_KINDS else None})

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

def replay_task(repo: Path, git_ok: bool, jobs: list[tuple[re.Match[str], Path]], sensitive_globs: list[str], threshold: int) -> dict[str, Any]:
    """Re-score one historical task's replies under v3 (as ingested) and v4 policy. Read-only."""
    v3_open: dict[str, dict[str, Any]] = {}
    v4_open: dict[str, dict[str, Any]] = {}
    nums: dict[str, int] = {}
    rows: list[dict[str, Any]] = []
    regress: list[dict[str, Any]] = []
    open_at_round: dict[int, list[str]] = {}
    res = {"jobs": 0, "unparsable": 0, "plan_r2_jobs": 0, "max_code_round": 0}
    has = lambda rev, p: git_ok and bool(rev) and git_has(repo, rev, p)  # noqa: E731
    for m, reply in jobs:
        _tuid, _seq, mode, rnd_s, slot, scope = m.groups()
        rnd = int(rnd_s)
        text = reply.read_text(encoding="utf-8", errors="replace")
        prompt_p = reply.with_name(reply.name.replace(".reply.md", ".prompt.md"))
        meta = replay_prompt_meta(prompt_p.read_text(encoding="utf-8", errors="replace") if prompt_p.is_file() else "")
        res["jobs"] += 1
        obj, _ = extract_last_json(text, mode) if text.strip() else (None, False)
        if obj is None:
            res["unparsable"] += 1
            continue
        if mode == "plan" and rnd >= 2:
            res["plan_r2_jobs"] += 1
        if mode == "code":
            res["max_code_round"] = max(res["max_code_round"], rnd)
            open_at_round.setdefault(rnd, [f["file"] for f in v4_open.values() if f["mode"] == "code"])
        disp = obj.get("dispositions") if isinstance(obj.get("dispositions"), dict) else {}
        for fid in meta["required"]:
            v = disp.get(fid)
            st = DISP_MAP.get(str((v.get("status") if isinstance(v, dict) else v) or "").strip().lower().replace("-", "_").replace(" ", "_"), "still_open")
            if st in ("fixed", "withdrawn"):
                v3_open.pop(fid, None)
                v4_open.pop(fid, None)
        task_dir = meta["task_dir"] or ""
        cand, base = meta["candidate"], meta["base_sha"]
        product: set[str] | None = None
        rework: set[str] | None = None
        if mode == "code" and git_ok and cand and base:
            files, _e = diff_files(repo, f"{base}^{{tree}}", cand)
            product = {p for p in files if not is_under_any(p, meta["task_dirs"] or [task_dir])} if files is not None else None
            rfiles, _e = diff_files(repo, meta["from_tree"] or f"{base}^{{tree}}", cand)
            rework = set(rfiles) if rfiles is not None else None
        found_blocking = False
        for it in obj.get("new") or []:
            if not isinstance(it, dict):
                continue
            raw_sev = str(it.get("severity") or "").strip().lower()
            v3_sev = SEV_MAP.get(raw_sev or "important") or "important"
            summary = str(it.get("summary") or it.get("title") or "").strip()
            fpath = str(it.get("file") or "").strip()
            if v3_sev not in BLOCKING_SEV or not (fpath or (mode == "plan" and summary)):
                continue
            prefix = f"{'P' if mode == 'plan' else 'F'}{rnd}-"
            nums[prefix] = nums.get(prefix, 0) + 1
            fid = f"{prefix}{nums[prefix]}"
            ftext = lambda *keys: next((it[k].strip() for k in keys if isinstance(it.get(k), str) and it[k].strip()), "")  # noqa: E731
            v4_sev_raw = ftext("severity").lower()
            v4_fpath = policy.resolve_plan_path(ftext("file"), task_dir) if mode == "plan" else policy.norm_path(ftext("file"))
            scenario = ftext("failure_scenario") if "failure_scenario" in it else ftext("scenario", "impact")
            rec = {"id": fid, "mode": mode, "round": rnd, "scope": scope, "slot": slot, "severity": SEV_MAP.get(v4_sev_raw),
                   "file": v4_fpath or (policy.resolve_plan_path(fpath, task_dir) if mode == "plan" else policy.norm_path(fpath)),
                   "summary": summary, "failure_scenario": scenario, "class": policy.normalize_class(it.get("class")),
                   "evidence_ref": it.get("evidence_ref") if isinstance(it.get("evidence_ref"), str) else None, "caller_of": policy.norm_path(ftext("caller_of")) or None, "line": it.get("line")}
            v3_open[fid] = rec
            found_blocking = True
            if not v4_sev_raw or rec["severity"] is None or not v4_fpath or not scenario:
                decision, reason = "unverified_dropped", "missing_severity" if not v4_sev_raw else "unknown_severity" if rec["severity"] is None else "missing_file" if not v4_fpath else "missing_failure_scenario"
            elif mode == "plan":
                # No historical plan snapshots: assume every contract doc changed in R2 (conservative = more blocking).
                changed = {f"{task_dir}/{n}": set() for n in policy.P2_CONTRACT_DOCS}
                decision, reason = policy.p2_decide(rec, task_dir=task_dir, rnd=rnd, base_has=lambda p: has(base, p), changed=changed)
                if reason == "class_not_blocking" and "class" not in it:
                    reason = "legacy_missing_class"  # v3 prompts never asked for `class`: counterfactual, not structural
            elif product is None:
                decision, reason = "blocking", "git_unavailable_fail_closed"
            else:
                decision, rec["severity"], reason = policy.p4_decide(
                    rec, rnd=rnd, scope=scope, product_diff=product, rework_changed=rework, task_dirs=meta["task_dirs"] or [task_dir],
                    registered_checks=meta["checks"], cand_has=lambda p: has(cand, p))
            rows.append({k: rec[k] for k in ("id", "mode", "round", "scope", "slot", "severity", "file", "summary")} | {"v4": decision, "reason": reason})
            if decision == "blocking":
                v4_open[fid] = rec
        if mode == "code" and scope == "regression_only":
            tdirs = meta["task_dirs"] or [task_dir]
            files, err = diff_files(repo, meta["from_tree"], cand) if git_ok else (None, "git unavailable")
            files = product_files(files, tdirs, meta["checks"])
            delta, err2 = diff_line_delta(repo, meta["from_tree"], cand, tdirs) if files is not None else (None, err)
            trig = policy.impact_triggers(files, delta, open_at_round.get(rnd, []), sensitive_globs, threshold, err or err2)
            regress.append({"job": m.group(0), "historical_blocking_findings": found_blocking, "v4_skip": not trig, "triggers": trig})
    plan_open_v3 = [f for f in v3_open.values() if f["mode"] == "plan"]
    plan_open_v4 = [f for f in v4_open.values() if f["mode"] == "plan"]
    code_open_v3 = [f for f in v3_open.values() if f["mode"] == "code"]
    code_open_v4 = [f for f in v4_open.values() if f["mode"] == "code"]
    p2_council = [f["id"] for f in plan_open_v4 if policy.p2_residual(f) == "council"]
    at_cap = res["max_code_round"] >= MAX_ROUNDS_HARD_CAP
    return {
        **res, "findings": rows, "regression_only": regress,
        "p2_halt_before": bool(res["plan_r2_jobs"] and plan_open_v3), "p2_open_before": [f["id"] for f in plan_open_v3],
        "p2_halt_after": bool(p2_council), "p2_council_after": p2_council,
        "p2_deferred_after": [f["id"] for f in plan_open_v4 if f["id"] not in p2_council],
        "p4_halt_before": bool(at_cap and code_open_v3), "p4_open_before": [f["id"] for f in code_open_v3],
        "p4_halt_after": bool(at_cap and any(f["severity"] == "blocker" for f in code_open_v4)),
        "p4_council_after": [f["id"] for f in code_open_v4] if at_cap and code_open_v4 and not any(f["severity"] == "blocker" for f in code_open_v4) else [],
    }

def cmd_replay(args: argparse.Namespace) -> None:
    """Read-only re-evaluation of historical replies under the v4 policy. Never writes to the scanned dirs."""
    cfg = json.loads(DEFAULT_CONFIG.read_text(encoding="utf-8"))
    threshold = int(cfg["review_policy"].get("regression_recheck_line_threshold", 120))
    tasks: list[dict[str, Any]] = []
    skipped: list[str] = []
    for rd in args.runtime_dir:
        rdir = Path(rd).expanduser().resolve()
        if not (rdir / "runs").is_dir():
            halt("REPLAY_RUNTIME_DIR_INVALID", runtime_dir=str(rdir))
        repo = rdir.parents[2]
        git_ok = run_cmd(["git", "rev-parse", "--git-dir"], cwd=repo).returncode == 0
        for state_p in sorted((rdir / "runs").glob("*.json")):
            if state_p.name.endswith(".events.jsonl"):
                continue
            state = json.loads(state_p.read_text(encoding="utf-8"))
            run_id = state.get("run_id") or state_p.stem
            # Replies the run state knows were never ingested (stale/rejected) never influenced a decision.
            dead = {j: x.get("status") for j, x in ((state.get("task") or {}).get("jobs") or {}).items() if x.get("status") != "ingested"}
            skipped += [f"{run_id}/{j} ({st})" for j, st in dead.items() if (rdir / run_id / (state.get("task") or {}).get("task_uid", "") / "jobs" / f"{j}.reply.md").is_file()]
            for tdir in sorted(p for p in (rdir / run_id).glob("t*") if (p / "jobs").is_dir()):
                jobs = sorted(((m, rp) for rp in (tdir / "jobs").glob("*.reply.md")
                               if (m := _JOB_RE.match(rp.name[:-len(".reply.md")])) and not (tdir.name == (state.get("task") or {}).get("task_uid") and m.group(0) in dead)),
                              key=lambda x: int(x[0].group(2)))
                if jobs:
                    t = replay_task(repo, git_ok, jobs, state.get("sensitive_globs") or cfg["sensitive_globs"], threshold)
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
        "p2_r2_halts": {"before": total("p2_halt_before"), "after": total("p2_halt_after"),
                        "deferred_to_p4_after": sum(len(t["p2_deferred_after"]) for t in tasks)},
        "p4_r3_halts": {"before": total("p4_halt_before"), "after": total("p4_halt_after"),
                        "council_instead_of_halt": sum(1 for t in tasks if t["p4_council_after"])},
        "regression_only": {"jobs": len(regress), "historically_clean": sum(not r["historical_blocking_findings"] for r in regress),
                            "v4_skipped": sum(r["v4_skip"] for r in regress),
                            "v4_skipped_but_historically_found_blocking": sum(r["v4_skip"] and r["historical_blocking_findings"] for r in regress)},
        "p4_r1_r2_audit": {"total": len(p4_early), "kept_blocking": sum(f["v4"] == "blocking" for f in p4_early),
                           "downgraded": [f for f in p4_early if f["v4"] != "blocking"]},
        "per_task": [{k: t[k] for k in ("run_id", "task_uid", "jobs", "p2_halt_before", "p2_halt_after", "p2_open_before",
                                         "p2_council_after", "p2_deferred_after", "p4_halt_before", "p4_halt_after", "p4_open_before", "p4_council_after")}
                     for t in tasks],
    }
    if not args.summary_only:
        report["findings"] = findings
        report["regression_only_detail"] = regress
    emit({"status": "OK", "action": "REPLAY", **report})

def main() -> None:
    p = argparse.ArgumentParser(prog="loop.py", description="dev-loop v4 deterministic control engine")
    sub = p.add_subparsers(dest="cmd", required=True)
    cli_specs: list[tuple[str, list[tuple[str, dict[str, Any]]]]] = [
        ("start", [
            ("--run", {}), ("--task-dir", {"required": True}), ("--queue", {}), ("--owner-thread", {}),
            ("--orchestrator-family", {}), ("--planner-family", {}), ("--implementer", {}), ("--reviewers", {}),
            ("--override-target", {"action": "append", "default": []}), ("--override-source", {"action": "append", "default": []}),
            ("--risk", {"choices": ["normal", "high"]}), ("--max-tasks", {"type": int}), ("--config", {"default": str(DEFAULT_CONFIG)}),
            ("--sensitive-scope", {"action": "append", "default": []}),
        ]),
        ("next", [("--run", {"required": True}), ("--peek", {"action": "store_true"})]),
        ("snapshot", [
            ("--run", {"required": True}), ("--actor-family", {"required": True}),
            ("--check", {"action": "append", "default": []}), ("--attest", {"action": "append", "default": []}),
            ("--no-checks-reason", {}),
        ]),
        ("ingest", [("--run", {"required": True}), ("--job", {}), ("--file", {})]),
        ("dispute", [("--run", {"required": True}), ("--id", {"required": True}), ("--evidence", {"required": True})]),
        ("approve", [("--run", {"required": True}), ("--target", {"required": True, "action": "append"}), ("--user-said", {"required": True})]),
        ("wake", [("--run", {"required": True}), ("--gen", {"type": int, "required": True}), ("--owner-thread", {"required": True})]),
        ("finish-task", [("--run", {"required": True}), ("--title", {}), ("--summary", {})]),
        ("finish-run", [("--run", {"required": True}), ("--abort", {"action": "store_true"})]),
        ("defer", [("--run", {"required": True}), ("--id", {"required": True}), ("--verify", {"required": True})]),
        ("split", [("--run", {"required": True}), ("--children", {}), ("--decline", {"action": "store_true"}), ("--reason", {})]),
        ("ledger", [("action", {"choices": ["list", "add"]}), ("--kind", {"choices": list(ledger.KINDS)}), ("--text", {}),
                    ("--glob", {"action": "append", "default": []}), ("--class", {"dest": "cls"}), ("--run", {})]),
        ("replay", [("--runtime-dir", {"action": "append", "required": True}), ("--policy", {"choices": ["v4"], "default": "v4"}),
                    ("--summary-only", {"action": "store_true"})]),
    ]
    for name, flags in cli_specs:
        sp = sub.add_parser(name)
        for flag, kw in flags:
            sp.add_argument(flag, **kw)
    args = p.parse_args()
    {
        "start": cmd_start, "next": cmd_next, "snapshot": cmd_snapshot, "ingest": cmd_ingest,
        "dispute": cmd_dispute, "approve": cmd_approve, "wake": cmd_wake,
        "finish-task": cmd_finish_task, "finish-run": cmd_finish_run,
        "defer": cmd_defer, "split": cmd_split, "ledger": cmd_ledger, "replay": cmd_replay,
    }[args.cmd](args)

if __name__ == "__main__":
    main()
