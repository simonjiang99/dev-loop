#!/usr/bin/env python3
"""Deterministic control engine for the dev-loop multi-agent workflow (v3)."""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, NoReturn

SKILL_DIR = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = SKILL_DIR / "roles.json"
PROMPTS_DIR = SKILL_DIR / "prompts"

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
RULE_TEST_GLOBS = [
    "REVIEW.md", ".trellis/spec/**", "**/tests/**", "**/__tests__/**",
    "**/test_*", "**/*_test.*", "**/*.test.*", "**/*.spec.*",
]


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
    return state

def save_state(repo: Path, state: dict[str, Any]) -> None:
    state["updated_at"] = iso_now()
    atomic_json(rt_dir(repo) / "runs" / f"{state['run_id']}.json", state)

def sanitize_seg(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", raw).strip("-.")
    if not cleaned or ".." in cleaned:
        raise ValueError(f"Invalid git ref segment: {raw!r}")
    return cleaned

def runtime_gitignored(repo: Path) -> bool:
    d = rt_dir(repo)
    d.mkdir(parents=True, exist_ok=True)
    return run_cmd(["git", "check-ignore", "-q", str((d / ".probe").relative_to(repo))], cwd=repo).returncode == 0

def list_dirty_paths(repo: Path) -> list[str]:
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
    return sorted(set(paths))

def is_under_any(rel_path: str, allowed_dirs: list[str]) -> bool:
    norm = rel_path.replace("\\", "/").strip("/")
    return any(norm == (dn := d.replace("\\", "/").strip("/")) or norm.startswith(dn + "/") for d in allowed_dirs)

def has_staged_changes(repo: Path, ref: str = "HEAD") -> bool:
    return run_cmd(["git", "diff", "--cached", "--quiet", ref, "--"], cwd=repo).returncode != 0

def compute_snapshot_tree(repo: Path, expected_head: str) -> tuple[str | None, str | None]:
    head = git_out(repo, "rev-parse", "HEAD")
    if head != expected_head:
        return None, f"HEAD mismatch: expected {expected_head}, got {head}"
    if has_staged_changes(repo, expected_head):
        return None, "Real git index has staged changes relative to expected HEAD."
    if not runtime_gitignored(repo):
        return None, ".trellis/.runtime/ is NOT gitignored."
    with tempfile.TemporaryDirectory(prefix="dev-loop-idx-") as tmp:
        env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
        for cmd in (["git", "read-tree", expected_head], ["git", "add", "-A", "--", "."]):
            r = run_cmd(cmd, cwd=repo, env=env)
            if r.returncode != 0:
                return None, f"{' '.join(cmd)} failed: {r.stderr.strip()}"
        r3 = run_cmd(["git", "write-tree"], cwd=repo, env=env)
        return (r3.stdout.strip(), None) if r3.returncode == 0 else (None, r3.stderr.strip())

def plan_hasher(base: Path) -> Any:
    h = hashlib.sha256()
    for name in ("prd.md", "design.md", "implement.md", "implement.jsonl", "check.jsonl"):
        p = base / name
        if p.exists():
            h.update(name.encode() + b"\0" + p.read_bytes() + b"\0")
    return h

def compute_plan_fp(repo: Path, task_dir_rel: str) -> str:
    return "plan-" + plan_hasher(repo / task_dir_rel).hexdigest()[:32]

def matches_plan_fp(repo: Path, task_dir: str, fingerprint: str | None, current: str) -> bool:
    if fingerprint == current:
        return True
    # In-flight v3 replies still echo the fingerprint that included task.json.
    base = repo / task_dir
    metadata = base / "task.json"
    if not fingerprint or not metadata.is_file():
        return False
    h = plan_hasher(base)
    h.update(b"task.json\0" + metadata.read_bytes() + b"\0")
    return fingerprint == "plan-" + h.hexdigest()[:32]

def diff_files(repo: Path, from_tree: str, to_tree: str) -> list[str]:
    r = run_cmd(["git", "diff", "--name-only", "--no-renames", "-z", "--no-ext-diff", "--no-textconv", from_tree, to_tree, "--"], cwd=repo)
    return [p for p in r.stdout.split("\0") if p] if r.returncode == 0 else []

_GLOB_TOK = re.compile(r"\*\*/|/\*\*|\*\*|\*|\?|[^*?]+")
_GLOB_MAP = {"**/": "(?:^|.*/)", "/**": "(?:/.*)?", "**": ".*", "*": "[^/]*", "?": "[^/]"}

def match_globs(files: list[str], globs: list[str]) -> list[str]:
    rxs = [
        re.compile("^" + _GLOB_TOK.sub(lambda m: _GLOB_MAP.get(m.group(0), re.escape(m.group(0))), g.replace("\\", "/")) + "$")
        for g in globs
    ]
    return sorted({f.replace("\\", "/") for f in files if any(rx.match(f.replace("\\", "/")) for rx in rxs)})

def pin_tree_ref(repo: Path, run_id: str, task_uid: str, tree: str) -> str:
    ref = f"refs/dev-loop/{sanitize_seg(run_id)}/{sanitize_seg(task_uid)}/{tree[:12]}"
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

def render_job_prompt(repo: Path, state: dict[str, Any], job: dict[str, Any]) -> str:
    task, fam = state["task"], state["roles"][job["slot"]]["family"]
    tmpl = (PROMPTS_DIR / ("plan-review.md" if job["mode"] == "plan" else "review.md")).read_text(encoding="utf-8")
    taste = (PROMPTS_DIR / "taste.md").read_text(encoding="utf-8") if fam == "gpt" and (PROMPTS_DIR / "taste.md").exists() else ""
    rev_md = run_cmd(["git", "show", f"{task['base_sha']}:REVIEW.md"], cwd=repo)
    base_review = f"\n## Project REVIEW.md (frozen from base {task['base_sha'][:12]})\n{rev_md.stdout.strip()}\n" if rev_md.returncode == 0 and rev_md.stdout.strip() else ""

    by_id = {f["id"]: f for f in task["findings"]}
    req_lines = []
    for fid in job["required_ids"]:
        if f := by_id.get(fid):
            loc = f"{f['file']}:{f['line']}" if f.get("line") else f.get("file", "")
            line = f"- **{fid}** (`{f['mode']}`, `{f['severity']}`, `{loc}`): {f['summary']}\n  - Scenario: {f['failure_scenario']}"
            if f.get("close_evidence"):
                line += f"\n  - Last still_open note: {f['close_evidence']}"
            if f.get("dispute_evidence"):
                line += f"\n  - **Implementer Dispute Evidence**: {f['dispute_evidence']}"
            req_lines.append(line)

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
    if job["mode"] == "code":
        excl = " ".join(f"':(exclude){d}'" for d in state.get("authorized_task_dirs") or [task["task_dir"]])
        diff_cmd = (
            f"git show {job['fingerprint']}:<path> (recheck disputed IDs only)" if job["scope"] == "recheck"
            else f"git diff --no-renames --no-ext-diff --no-textconv {job['from_tree'] or task['base_sha'] + '^{tree}'} {job['fingerprint']} -- . {excl}"
        )

    for k, val in {
        "{{review_job_id}}": job["job_id"], "{{slot}}": job["slot"], "{{round}}": str(job["round"]),
        "{{review_scope}}": job["scope"], "{{task_dir}}": task["task_dir"], "{{base_sha}}": task["base_sha"],
        "{{max_rounds}}": str(max_rounds_for(state)),
        "{{candidate_tree}}": job["fingerprint"], "{{diff_command}}": diff_cmd,
        "{{verification_summary}}": " | ".join(p for p in vparts if p) or "none",
        "{{contract_drift_notice}}": drift, "{{base_review_md_block}}": base_review,
        "{{required_findings_block}}": "\n".join(req_lines) or "None.", "{{taste_block}}": taste,
    }.items():
        tmpl = tmpl.replace(k, val)
    return tmpl

def is_review_payload(obj: Any) -> bool:
    if not isinstance(obj, dict) or ("new" not in obj and "dispositions" not in obj):
        return False
    if "new" in obj and not isinstance(obj["new"], list):
        return False
    if "dispositions" in obj and not isinstance(obj["dispositions"], (dict, list)):
        return False
    return True

def extract_last_json(raw: str) -> tuple[dict[str, Any] | None, bool]:
    for m in reversed(list(re.finditer(r"```(?:jsonc?)?\s*\n(.*?)```", raw, re.I | re.S))):
        try:
            obj = json.loads(m.group(1).strip())
            if is_review_payload(obj):
                return obj, bool(raw[m.end():].strip())
        except json.JSONDecodeError:
            continue
    dec = json.JSONDecoder()
    for pos in reversed([m.start() for m in re.finditer(r"\{", raw)][-120:]):
        try:
            obj, _ = dec.raw_decode(raw, pos)
            if is_review_payload(obj):
                return obj, True
        except json.JSONDecodeError:
            continue
    return None, False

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
    return s[slot]

def parse_and_apply_reply(state: dict[str, Any], job: dict[str, Any], raw: str, reply_path: Path) -> tuple[dict[str, Any] | None, str | None]:
    obj, repaired = extract_last_json(raw)
    if obj is None:
        return None, "NO_JSON_FOUND: no valid review JSON object with 'new' or 'dispositions' found in reply"
    for field, expected in (("review_job_id", job["job_id"]), ("slot", job["slot"]), ("candidate_tree", job["fingerprint"])):
        if obj.get(field) and str(obj[field]).strip() != expected:
            return None, f"ECHO_MISMATCH: {field} {obj[field]!r} != {expected!r}"

    task, sstat = state["task"], slot_stat(state, job["slot"])
    repairs, warnings, unverified = int(repaired), [], []

    raw_disp, disp_map = obj.get("dispositions"), {}
    if isinstance(raw_disp, dict):
        for k, v in raw_disp.items():
            if isinstance(v, dict):
                disp_map[str(k)] = (str(v.get("status") or ""), str(v.get("evidence") or ""))
            else:
                disp_map[str(k)] = (str(v), "")
                repairs += 1
    elif isinstance(raw_disp, list):
        repairs += 1
        for it in raw_disp:
            if isinstance(it, dict) and it.get("id"):
                disp_map[str(it["id"])] = (str(it.get("status") or ""), str(it.get("evidence") or ""))

    by_id = {f["id"]: f for f in task["findings"]}
    if extra := sorted(set(disp_map) - set(job["required_ids"])):
        repairs += 1
        warnings.append(f"Ignored extra disposition IDs: {extra}")

    still_open: list[str] = []
    for fid in job["required_ids"]:
        f = by_id.get(fid)
        if not f or f["status"] == "accepted_dispute":
            continue
        if fid not in disp_map:
            norm_st, ev, repairs = "still_open", "missing disposition (treated as still_open)", repairs + 1
            warnings.append(f"Missing disposition for {fid}; treated as still_open")
        else:
            raw_st, ev = disp_map[fid]
            norm_st = DISP_MAP.get(raw_st.strip().lower().replace("-", "_").replace(" ", "_"), "still_open")
            repairs += int(raw_st.strip().lower() != norm_st)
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

    raw_new = obj.get("new") or []
    added, prefix = [], f"{'P' if job['mode'] == 'plan' else 'F'}{job['round']}-"
    used = [int(f["id"][len(prefix):]) for f in task["findings"] if f["id"].startswith(prefix) and f["id"][len(prefix):].isdigit()]
    next_num = (max(used) + 1) if used else 1

    for it in raw_new:
        if not isinstance(it, dict):
            repairs += 1
            continue
        sev = SEV_MAP.get(str(it.get("severity") or "important").strip().lower())
        if sev is None:
            sev, repairs = "important", repairs + 1
        if sev not in BLOCKING_SEV:
            continue
        fpath = str(it.get("file") or "").strip()
        summary = str(it.get("summary") or it.get("title") or it.get("message") or "").strip()
        scenario = str(it.get("failure_scenario") or it.get("scenario") or it.get("impact") or "").strip()
        if not fpath:
            if job["mode"] == "plan" and summary:
                fpath, repairs = task["task_dir"], repairs + 1
            else:
                sstat["unverified_dropped"] += 1
                unverified.append({"severity": sev, "summary": summary or "(empty)"})
                continue
        if not scenario:
            scenario, repairs = summary or f"Defect at {fpath}", repairs + 1
        if not summary:
            summary, repairs = scenario[:80], repairs + 1
        fid = f"{prefix}{next_num}"
        next_num += 1
        task["findings"].append({
            "id": fid, "mode": job["mode"], "slot": job["slot"], "round": job["round"], "severity": sev,
            "file": fpath, "line": str(it.get("line") if it.get("line") is not None else "").strip(),
            "summary": summary, "failure_scenario": scenario,
            "fix": str(it.get("fix") or it.get("recommendation") or "").strip(),
            "reviewed_fp": job["fingerprint"],
            "status": "open", "dispute_evidence": None, "dispute_count": 0, "close_evidence": None,
            "created_at": iso_now(), "closed_at": None,
        })
        added.append(fid)
        sstat["raised_important"] += 1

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
    sstat["jobs"] += 1
    sstat["scopes"][job["scope"]] = sstat["scopes"].get(job["scope"], 0) + 1
    sstat["ingest_repairs"] += repairs

    job.update({"status": "ingested", "ingested_at": iso_now(), "computed_verdict": verdict})
    slot_st = task["slots"][job["slot"]]
    slot_st["active_job_id"] = None
    if job["mode"] == "plan":
        slot_st["p2_done"] = True
        slot_st["p2_round"] = max(int(slot_st.get("p2_round", 0)), int(job["round"]))
        slot_st["p2_fp"] = job["fingerprint"]
        task["p2_reviewed_fp"] = job["fingerprint"]
    else:
        slot_st["covered"] = job["fingerprint"]
        if job["fingerprint"] not in task["code_reviewed_trees"]:
            task["code_reviewed_trees"].append(job["fingerprint"])

    return {
        "job_id": job["job_id"], "slot": job["slot"], "mode": job["mode"], "scope": job["scope"],
        "verdict": verdict, "added_findings": added, "still_open": still_open,
        "warnings": warnings, "unverified_warnings": unverified,
    }, None


# ---------------------------------------------------------------------------
# Router (single source of truth; auto-gates, renders prompts, auto-pauses)
# ---------------------------------------------------------------------------

def max_rounds_for(state: dict[str, Any]) -> int:
    base = min(MAX_ROUNDS_HARD_CAP, max(1, int(state["review_policy"].get("max_code_review_rounds", MAX_ROUNDS_HARD_CAP))))
    return base + min(1, int(state["task"].get("round_extensions", 0)))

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
        tree, err = compute_snapshot_tree(repo, head)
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
        "target": state["roles"][j["slot"]]["target"], "prompt_path": j["prompt_path"],
        "reply_path": j["reply_path"], "required_ids": j["required_ids"],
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
        atomic_write(pp, render_job_prompt(repo, state, job))
        task["jobs"][jid] = job
        task["slots"][sp["slot"]]["active_job_id"] = jid
        minted.append(pending_job_summary(state, job))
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
    stop, code, warns = gate_or_sleep(repo, state, [x["slot"] for x in specs] + ["orchestrator"], f"Quota floor before {mode} review")
    if stop:
        return stop, code or EXIT_HALT
    return {"status": "OK", "action": "REVIEW", "run_id": state["run_id"], "mode": mode, "jobs": mint_jobs(repo, state, specs), "quota_warnings": warns, **extra}, EXIT_OK

def route(repo: Path, state: dict[str, Any], peek: bool = False) -> tuple[dict[str, Any], int]:
    run_id, task = state["run_id"], state["task"]
    if state.get("status") != "active":
        return {"status": "OK", "action": "DONE", "run_id": run_id, "run_status": state.get("status")}, EXIT_OK
    if state["pause"].get("active"):
        return {"status": "OK", "action": "PAUSED", "run_id": run_id, "pause": state["pause"]}, EXIT_OK
    if task.get("schema_halted"):
        return {"status": "HALT", "action": "TIER2_SCHEMA_HALT", "run_id": run_id, "schema_halted": task["schema_halted"]}, EXIT_HALT

    fin = task["finish"]
    if fin["stage"] == "done":
        if state.get("queue") and state["tasks_completed"] < state["budget"]["max_tasks_per_run"]:
            if (deadline := run_deadline(state)) and now_utc() > deadline:
                return {"status": "OK", "action": "FINISH_RUN", "run_id": run_id, "tasks_completed": state["tasks_completed"], "wall_time_exceeded": True}, EXIT_OK
            if dirty := list_dirty_paths(repo):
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

    # P2 Plan review
    if task["needs_p2"] and not task["candidate_tree"]:
        slots = task["slots"]
        if plan_fail := [f for f in task["findings"] if f["mode"] == "plan" and f["status"] == "recheck_failed"]:
            return {
                "status": "HALT", "action": "TIER2_DISPUTE", "run_id": run_id, "mode": "plan", "findings": plan_fail,
                "approval_targets": [f"dispute:{f['id']}" for f in plan_fail],
                "rework_targets": [f"rework:{f['id']}" for f in plan_fail if int(slots[f["slot"]]["p2_round"]) < 2],
            }, EXIT_HALT
        if pend_p2 := [j for j in task["jobs"].values() if j["mode"] == "plan" and j["status"] == "pending"]:
            return {"status": "OK", "action": "AWAIT_REPLIES", "run_id": run_id, "mode": "plan", "pending_jobs": [pending_job_summary(state, j) for j in pend_p2]}, EXIT_OK
        cur_fp = compute_plan_fp(repo, task["task_dir"])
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

        if open_plan := [f for f in task["findings"] if f["mode"] == "plan" and f["status"] == "open"]:
            revisit = [s for s in p2_slots if int(slots[s]["p2_round"]) < 2 and any(f["slot"] == s for f in open_plan)]
            if any(matches_plan_fp(repo, task["task_dir"], slots[s]["p2_fp"], cur_fp) for s in revisit):
                if stop := work_deadline_halt(state):
                    return stop
                return {"status": "OK", "action": "REVISE_PLAN", "run_id": run_id, "task_dir": task["task_dir"], "open_findings": open_plan}, EXIT_OK
            if revisit:
                delta = [
                    {"mode": "plan", "scope": "delta", "slot": s, "round": 2, "fingerprint": cur_fp,
                     "required_ids": [f["id"] for f in open_plan if f["slot"] == s]}
                    for s in revisit
                ]
                return dispatch_review_specs(repo, state, "plan", delta, peek, {})
            return {
                "status": "HALT", "action": "TIER2_PLAN_UNRESOLVED", "run_id": run_id, "mode": "plan",
                "open_findings": open_plan, "approval_targets": [f"dispute:{f['id']}" for f in open_plan],
            }, EXIT_HALT

    # P3 Implement
    if not task["candidate_tree"]:
        if stop := work_deadline_halt(state):
            return stop
        if state["implementer_mode"] == "delegate" and not peek:
            stop, code, _ = gate_or_sleep(repo, state, ["implementer", "orchestrator"], "Quota floor before delegated P3 implementation")
            if stop:
                return stop, code or EXIT_HALT
            save_state(repo, state)
        return {"status": "OK", "action": "IMPLEMENT", "run_id": run_id, "task_dir": task["task_dir"], "implementer": state["roles"]["implementer"], "implementer_mode": state["implementer_mode"], "plan_findings_to_address": []}, EXIT_OK

    # P4 Code review
    cand = task["candidate_tree"]
    if pend_code := [j for j in task["jobs"].values() if j["mode"] == "code" and j["status"] == "pending"]:
        return {"status": "OK", "action": "AWAIT_REPLIES", "run_id": run_id, "mode": "code", "candidate_tree": cand, "round": task["round"], "pending_jobs": [pending_job_summary(state, j) for j in pend_code]}, EXIT_OK

    base_tree, code_specs = git_out(repo, "rev-parse", f"{task['base_sha']}^{{tree}}"), []
    for s in state["reviewer_names"]:
        cov = task["slots"][s]["covered"]
        req_all = [f["id"] for f in task["findings"] if f["slot"] == s and f["status"] in ("open", "disputed", "recheck_failed")]
        disp = [f["id"] for f in task["findings"] if f["slot"] == s and f["status"] == "disputed"]
        if cov is None:
            code_specs.append({"mode": "code", "scope": "full", "slot": s, "round": task["round"], "fingerprint": cand, "from_tree": base_tree, "required_ids": req_all})
        elif cov != cand:
            code_specs.append({"mode": "code", "scope": "delta" if req_all else "regression_only", "slot": s, "round": task["round"], "fingerprint": cand, "from_tree": cov, "required_ids": req_all})
        elif disp:
            code_specs.append({"mode": "code", "scope": "recheck", "slot": s, "round": task["round"], "fingerprint": cand, "from_tree": None, "required_ids": disp})
    if code_specs:
        return dispatch_review_specs(repo, state, "code", code_specs, peek, {"round": task["round"], "candidate_tree": cand})

    # Convergence + Sensitive gate
    if rc_failed := [f for f in task["findings"] if f["status"] == "recheck_failed"]:
        return {
            "status": "HALT", "action": "TIER2_DISPUTE", "run_id": run_id, "round": task["round"], "findings": rc_failed,
            "approval_targets": [f"dispute:{f['id']}" for f in rc_failed],
            "rework_targets": [f"rework:{f['id']}" for f in rc_failed],
        }, EXIT_HALT
    if open_f := [f for f in task["findings"] if f["status"] == "open"]:
        max_r = max_rounds_for(state)
        if task["round"] >= max_r:
            return {
                "status": "HALT", "action": "TIER2_MAX_ROUNDS_EXCEEDED", "run_id": run_id, "round": task["round"],
                "max_rounds": max_r, "open_findings": open_f, "waive_targets": [f"dispute:{f['id']}" for f in open_f],
                "extend_target": f"extend:{cand}" if int(task["round_extensions"]) < 1 else None,
            }, EXIT_HALT
        if stop := work_deadline_halt(state):
            return stop
        if state["implementer_mode"] == "delegate" and not peek:
            stop, code, _ = gate_or_sleep(repo, state, ["implementer", "orchestrator"], f"Quota floor before R{task['round'] + 1} rework")
            if stop:
                return stop, code or EXIT_HALT
            save_state(repo, state)
        return {"status": "OK", "action": "REWORK", "run_id": run_id, "round": task["round"], "open_findings": open_f, "implementer": state["roles"]["implementer"]}, EXIT_OK

    if task["sensitive_hits"] and f"sensitive:{cand}" not in task["approvals"]:
        return {"status": "HALT", "action": "TIER2_SENSITIVE", "run_id": run_id, "candidate_tree": cand, "sensitive_hits": task["sensitive_hits"], "verification": task.get("verification"), "approval_target": f"sensitive:{cand}"}, EXIT_HALT
    return {"status": "OK", "action": "FINISH_TASK", "run_id": run_id, "candidate_tree": cand, "round": task["round"], "task_dir": task["task_dir"]}, EXIT_OK


# ---------------------------------------------------------------------------
# Subcommands
# ---------------------------------------------------------------------------

def validate_task_dir(repo: Path, raw_dir: str) -> str:
    rel = raw_dir.replace("\\", "/").strip().rstrip("/")
    while rel.startswith("./"):
        rel = rel[2:]
    if not rel.startswith(".trellis/tasks/") or rel.startswith(".trellis/tasks/archive"):
        halt("INVALID_TASK_DIR", task_dir=raw_dir)
    if not (repo / rel / "prd.md").is_file():
        halt("TASK_DIR_OR_PRD_MISSING", task_dir=rel)
    return rel

def init_task_state(repo: Path, task_uid: str, task_dir: str, risk: str, state_or_cfg: dict[str, Any], plan_authors: list[str], rev_names: list[str], roles: dict[str, Any]) -> dict[str, Any]:
    needs_p2 = (repo / task_dir / "design.md").is_file() or risk == "high"
    if needs_p2 and not (repo / task_dir / "implement.md").is_file():
        halt("PLAN_INCOMPLETE", task_dir=task_dir, missing=["implement.md"])
    rpol = state_or_cfg["review_policy"]
    p2_need = int(rpol["p2_high_risk_reviewers"] if risk == "high" else rpol["p2_default_reviewers"])
    p2_slots = select_p2_slots(plan_authors, rev_names, roles, p2_need, risk) if needs_p2 else []
    return {
        "task_uid": task_uid, "task_dir": task_dir, "risk": risk, "base_sha": git_out(repo, "rev-parse", "HEAD"),
        "needs_p2": needs_p2, "p2_slots": p2_slots, "p2_reviewed_fp": None, "schema_halted": None,
        "round": 0, "round_extensions": 0, "candidate_tree": None, "code_reviewed_trees": [],
        "registered_checks": [], "verification": None, "sensitive_hits": [], "rule_or_test_hits": [],
        "slots": {s: {"covered": None, "p2_done": False, "p2_round": 0, "p2_fp": None, "active_job_id": None} for s in rev_names},
        "jobs": {}, "job_seq": 0, "findings": [], "approvals": {}, "hard_rejects": {},
        "finish": {"stage": None, "title": None, "summary": None, "branch": None, "work_sha": None, "idempotency_key": None},
    }

def check_clean_except(repo: Path, allowed_dirs: list[str]) -> None:
    if has_staged_changes(repo):
        halt("STAGED_CHANGES_PRESENT")
    if dirty := [p for p in list_dirty_paths(repo) if not is_under_any(p, allowed_dirs)]:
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
            check_clean_except(repo, state["queue"])
            state["queue"].remove(next_dir)
            state["task_seq"] = int(state.get("task_seq", 1)) + 1
            state["code_author_families"] = [state["roles"]["implementer"]["family"]]
            state["task"] = init_task_state(repo, f"t{state['task_seq']}", next_dir, args.risk or "normal", state, state["plan_author_families"], state["reviewer_names"], state["roles"])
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
        check_clean_except(repo, authorized_dirs)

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
        state = {
            "schema_version": 3, "run_id": run_id, "status": "active", "owner_thread_id": args.owner_thread,
            "branch": branch, "head_sha": git_out(repo, "rev-parse", "HEAD"), "created_at": iso_now(), "updated_at": iso_now(),
            "deadline_at": (now_utc() + dt.timedelta(seconds=wall_s)).astimezone().isoformat(timespec="seconds"),
            "implementer_mode": imp_mode, "plan_author_families": plan_authors, "code_author_families": code_authors,
            "reviewer_names": rev_names, "roles": roles, "quota_policy": cfg["quota_policy"],
            "review_policy": rpol, "sensitive_globs": cfg["sensitive_globs"],
            "budget": {"max_tasks_per_run": args.max_tasks if args.max_tasks is not None else int(cfg["budget"].get("max_tasks_per_run", 1)), "max_wall_time_seconds": wall_s},
            "authorized_task_dirs": authorized_dirs, "queue": queue, "task_seq": 1, "tasks_completed": 0, "completed_tasks": [],
            "pause": {"active": False, "generation": 0, "last_slot_resets": {}},
            "stats": {"slots": {}, "task_rounds": [], "quota_sleeps": 0, "sleep_total_s": 0.0}, "stats_written": False,
            "task": init_task_state(repo, "t1", task_dir, risk, {"review_policy": rpol}, plan_authors, rev_names, roles),
        }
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
        if not task["candidate_tree"] and task.get("schema_halted"):
            halt("TIER2_SCHEMA_HALT", schema_halted=task["schema_halted"])
        if not task["candidate_tree"] and task["needs_p2"]:
            if (
                any(int(task["slots"][s]["p2_round"]) < 1 for s in task["p2_slots"])
                or any(j["mode"] == "plan" and j["status"] == "pending" for j in task["jobs"].values())
                or any(f["mode"] == "plan" and f["status"] in ("open", "disputed", "recheck_failed") for f in task["findings"])
            ):
                halt("P2_PLAN_REVIEW_INCOMPLETE")
        if blocking_disp := [f["id"] for f in task["findings"] if f["status"] in ("disputed", "recheck_failed")]:
            halt("UNRESOLVED_DISPUTE_OR_TIER2_DECISION", findings=blocking_disp)
        if git_out(repo, "rev-parse", "--abbrev-ref", "HEAD") != state["branch"]:
            halt("BRANCH_CHANGED")

        new_authors = list(dict.fromkeys(state["code_author_families"] + [args.actor_family]))
        if errs := check_heterogeneity(new_authors, {s: state["roles"][s] for s in state["reviewer_names"]}):
            halt("HETEROGENEITY_VIOLATION", errors=errs)

        tree_before, err = compute_snapshot_tree(repo, task["base_sha"])
        if err or not tree_before:
            halt("SNAPSHOT_FAILED", EXIT_TAMPERED, detail=err)
        base_tree = git_out(repo, "rev-parse", f"{task['base_sha']}^{{tree}}")
        if tree_before == base_tree:
            halt("EMPTY_SNAPSHOT")

        all_changed = diff_files(repo, base_tree, tree_before)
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
            tree_mid, err_mid = compute_snapshot_tree(repo, task["base_sha"])
            if err_mid or tree_mid != tree_before:
                atomic_write(log_p, "\n---\n".join(chunks))
                mutated = diff_files(repo, tree_before, tree_mid) if tree_mid else []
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
    if job["mode"] == "plan":
        cur_fp = compute_plan_fp(repo, task["task_dir"])
        if not matches_plan_fp(repo, task["task_dir"], job["fingerprint"], cur_fp):
            return "Plan files changed during P2 review"
        dirty = [p for p in list_dirty_paths(repo) if not is_under_any(p, state.get("authorized_task_dirs") or [task["task_dir"]])]
        return f"Unexpected changes during P2: {dirty}" if (dirty or has_staged_changes(repo, task["base_sha"])) else None
    tree, err = compute_snapshot_tree(repo, task["base_sha"])
    return err or (None if tree == task["candidate_tree"] == job["fingerprint"] else f"Tree {tree} != {task['candidate_tree']}")

def cmd_ingest(args: argparse.Namespace) -> None:
    repo = git_root()
    with RepoLock(repo):
        assert_lease(repo, args.run)
        state = load_state(repo, args.run)
        if state["pause"].get("active"):
            halt("RUN_IS_PAUSED")
        task = state["task"]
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
            res, err = parse_and_apply_reply(state, job, rp.read_text(encoding="utf-8"), rp)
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
        f = next((x for x in task["findings"] if x["id"] == args.id), None)
        if not f or f["status"] != "open":
            halt("FINDING_NOT_OPEN", id=args.id)
        if int(f.get("dispute_count", 0)) >= int(state["review_policy"].get("max_dispute_rechecks", 1)):
            halt("DISPUTE_RECHECK_LIMIT_REACHED", id=args.id)
        if f["mode"] == "plan" and not task["candidate_tree"]:
            exp_fp = f.get("reviewed_fp") or task.get("p2_reviewed_fp")
            if exp_fp and not matches_plan_fp(repo, task["task_dir"], exp_fp, compute_plan_fp(repo, task["task_dir"])):
                halt("PLAN_CHANGED_SINCE_P2_REVIEW", id=args.id)
        if stop := work_deadline_halt(state):
            emit(*stop)
        f.update({"status": "disputed", "dispute_evidence": args.evidence.strip(), "dispute_count": int(f.get("dispute_count", 0)) + 1})
        save_state(repo, state)
        emit(*route(repo, state))

def cmd_approve(args: argparse.Namespace) -> None:
    repo = git_root()
    with RepoLock(repo):
        assert_lease(repo, args.run)
        state = load_state(repo, args.run)
        task = state["task"]
        if not args.user_said.strip():
            halt("EMPTY_USER_SAID")
        t, rec = args.target.strip(), {"user_said": args.user_said.strip(), "approved_at": iso_now()}
        if t.startswith("sensitive:"):
            if t.split(":", 1)[1] != task.get("candidate_tree") or not task.get("sensitive_hits"):
                halt("APPROVAL_TREE_MISMATCH", target=t, candidate_tree=task.get("candidate_tree"))
        elif t.startswith("dispute:"):
            fid = t.split(":", 1)[1]
            f = next((x for x in task["findings"] if x["id"] == fid), None)
            if not f or f["status"] not in ("recheck_failed", "disputed", "open"):
                halt("FINDING_NOT_APPROVABLE", id=fid)
            f.update({"status": "accepted_dispute", "close_evidence": f"Human approved: {rec['user_said']}", "closed_at": iso_now()})
            slot_stat(state, f["slot"])["human_waived"] += 1
            by_id = {x["id"]: x for x in task["findings"]}
            for j in task["jobs"].values():
                if j["status"] == "pending" and j["scope"] == "recheck" and j["slot"] == f["slot"]:
                    if all(by_id.get(rid, {}).get("status") in ("closed", "withdrawn", "accepted_dispute") for rid in j["required_ids"]):
                        j["status"] = "stale"
                        if task["slots"][f["slot"]].get("active_job_id") == j["job_id"]:
                            task["slots"][f["slot"]]["active_job_id"] = None
        elif t.startswith("rework:"):
            fid = t.split(":", 1)[1]
            f = next((x for x in task["findings"] if x["id"] == fid), None)
            if not f or f["status"] != "recheck_failed":
                halt("FINDING_NOT_RECHECK_FAILED", id=fid)
            if f["mode"] == "plan" and int(task["slots"][f["slot"]]["p2_round"]) >= 2:
                halt("PLAN_REWORK_LIMIT_REACHED", id=fid)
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
            outcome, _ = route(repo, state, peek=True)
            if outcome["action"] != "TIER2_MAX_ROUNDS_EXCEEDED":
                halt("EXTEND_NOT_ELIGIBLE", action=outcome["action"], candidate_tree=cand)
            cur_tree, err = compute_snapshot_tree(repo, task["base_sha"])
            if err or cur_tree != cand:
                halt("TAMPERED_WORKTREE", EXIT_TAMPERED, detail=err or f"tree {cur_tree} != {cand}")
            task["round_extensions"] = 1
        else:
            halt("UNKNOWN_APPROVAL_TARGET", target=t)
        task["approvals"][t] = rec
        grace = now_utc() + dt.timedelta(hours=2)
        existing_grace = parse_iso(task.get("approve_grace_until"))
        task["approve_grace_until"] = max(existing_grace or grace, grace).isoformat()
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
        cur_tree, err = compute_snapshot_tree(repo, cur_hd)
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

def inspect_journal_state(repo: Path, work_sha: str, auto_on: bool) -> dict[str, Any]:
    short_sha = work_sha[:7]
    ws = repo / ".trellis" / "workspace"
    journals = [p for p in (ws.rglob("journal-*.md") if ws.exists() else []) if short_sha in p.read_text(encoding="utf-8", errors="ignore")]
    all_indexes = list(ws.rglob("index.md")) if ws.exists() else []
    indexes = [p for p in all_indexes if short_sha in p.read_text(encoding="utf-8", errors="ignore")]
    in_journal = bool(journals)
    in_index = (not all_indexes) or bool(indexes)
    matched_rels = sorted({str(p.relative_to(repo)).replace("\\", "/") for p in (journals + indexes)})
    committed = bool(
        auto_on and in_journal and in_index and not list_dirty_paths(repo)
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
                    wt_matches_idx = run_cmd(["git", "diff", "--quiet"], cwd=repo).returncode == 0
                    no_untracked = not git_out(repo, "ls-files", "--others", "--exclude-standard")
                    if idx_tree == task["candidate_tree"] and wt_matches_idx and no_untracked:
                        reuse_index = True
                    else:
                        halt("TAMPERED_WORKTREE", EXIT_TAMPERED, detail="Real git index has staged changes that do not match candidate_tree.")
                if not reuse_index:
                    cur_tree, err = compute_snapshot_tree(repo, task["base_sha"])
                    if err or cur_tree != task["candidate_tree"]:
                        halt("TAMPERED_WORKTREE", EXIT_TAMPERED, detail=err or f"tree {cur_tree} != {task['candidate_tree']}")
                    if run_cmd(["git", "add", "-A", "--", "."], cwd=repo).returncode != 0:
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
                dirty = list_dirty_paths(repo)
                if dirty and all(is_under_any(p, [task["task_dir"], arch_rel]) or p in child_files for p in dirty):
                    run_cmd(["git", "add", "-A", "--", *archive_scope], cwd=repo)
                    cr = run_cmd(["git", "commit", "-m", f"chore(trellis): archive {task_name}"], cwd=repo)
                    if cr.returncode != 0:
                        halt("ARCHIVE_COMMIT_RECOVERY_FAILED", stderr=cr.stderr.strip())
                    dirty = list_dirty_paths(repo)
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
            jst = inspect_journal_state(repo, work_sha, auto_on)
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
                        dirty = list_dirty_paths(repo)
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

            jst2 = inspect_journal_state(repo, work_sha, auto_on)
            if not (jst2["committed"] if auto_on else (jst2["in_journal"] and jst2["in_index"])):
                halt("JOURNAL_VERIFICATION_FAILED", short_sha=work_sha[:7], state=jst2, dirty=list_dirty_paths(repo))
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
            if not args.abort and state["task"]["finish"]["stage"] != "done":
                halt("TASK_NOT_FINISHED_USE_ABORT")
            state["status"] = "aborted" if args.abort else "completed"
            state["finished_at"] = iso_now()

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
            sp = rt_dir(repo) / "stats.jsonl"
            sp.parent.mkdir(parents=True, exist_ok=True)
            existing_keys: set[tuple[Any, Any]] = set()
            if sp.is_file():
                for line in sp.read_text(encoding="utf-8", errors="ignore").splitlines():
                    try:
                        rec = json.loads(line)
                        if isinstance(rec, dict):
                            existing_keys.add((rec.get("run_id"), rec.get("slot")))
                    except json.JSONDecodeError:
                        pass
            to_write = [r for r in rows if (r.get("run_id"), r.get("slot")) not in existing_keys]
            if to_write:
                with open(sp, "a", encoding="utf-8") as fh:
                    for row in to_write:
                        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            state["stats_written"] = True

        save_state(repo, state)
        if (lease := read_lease(repo)) and lease.get("run_id") == state["run_id"]:
            try:
                (rt_dir(repo) / "active-run.json").unlink()
            except FileNotFoundError:
                pass
        emit({"status": "OK", "action": "DONE", "run_id": state["run_id"], "run_status": state["status"], "refs_cleaned": cleaned, "stats_rows": rows})

def main() -> None:
    p = argparse.ArgumentParser(prog="loop.py", description="dev-loop v3.1 deterministic control engine")
    sub = p.add_subparsers(dest="cmd", required=True)
    cli_specs: list[tuple[str, list[tuple[str, dict[str, Any]]]]] = [
        ("start", [
            ("--run", {}), ("--task-dir", {"required": True}), ("--queue", {}), ("--owner-thread", {}),
            ("--orchestrator-family", {}), ("--planner-family", {}), ("--implementer", {}), ("--reviewers", {}),
            ("--override-target", {"action": "append", "default": []}), ("--override-source", {"action": "append", "default": []}),
            ("--risk", {"choices": ["normal", "high"]}), ("--max-tasks", {"type": int}), ("--config", {"default": str(DEFAULT_CONFIG)}),
        ]),
        ("next", [("--run", {"required": True}), ("--peek", {"action": "store_true"})]),
        ("snapshot", [
            ("--run", {"required": True}), ("--actor-family", {"required": True}),
            ("--check", {"action": "append", "default": []}), ("--attest", {"action": "append", "default": []}),
            ("--no-checks-reason", {}),
        ]),
        ("ingest", [("--run", {"required": True}), ("--job", {}), ("--file", {})]),
        ("dispute", [("--run", {"required": True}), ("--id", {"required": True}), ("--evidence", {"required": True})]),
        ("approve", [("--run", {"required": True}), ("--target", {"required": True}), ("--user-said", {"required": True})]),
        ("wake", [("--run", {"required": True}), ("--gen", {"type": int, "required": True}), ("--owner-thread", {"required": True})]),
        ("finish-task", [("--run", {"required": True}), ("--title", {}), ("--summary", {})]),
        ("finish-run", [("--run", {"required": True}), ("--abort", {"action": "store_true"})]),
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
    }[args.cmd](args)

if __name__ == "__main__":
    main()
