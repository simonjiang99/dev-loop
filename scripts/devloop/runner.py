"""IO layer for v5.1 detached snapshot-worktree review runner.

Implements single-verb start-or-attach with bounded wait (`--wait`), detached supervisor
processes (`start_new_session=True`, isolated `cwd=job_dir`, file-redirected stdout/stderr,
`os.killpg` timeout cleanup), read-only snapshot worktrees, 429 retry-once, 401/402 & missing-CLI
circuit breaking + fallback, channel-aware quota checking, L2 quorum & 2-family dual review,
and `--mode external`.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from . import policy, quota as quota_mod, review, state as st, store

DEFAULT_JOB_TIMEOUT_S = 900
DEFAULT_RETRY_BACKOFF_S = 5.0

_RATE_LIMIT_RX = re.compile(
    r"\b(?:429|rate[ _-]?limit(?:ed|ing)?|too many requests|quota exceeded|overloaded)\b",
    re.I,
)
_AUTH_ERR_RX = re.compile(
    r"(?:\bhttp\s+40[12]\b|\bstatus(?:\s+code)?[:=]?\s*40[12]\b|\b401\s+unauthorized\b|\b402\s+payment\b"
    r"|\b(?:unauthorized|payment required|authentication required|not logged in|invalid api key|token expired|account suspended|billing)\b)",
    re.I,
)
_TOKEN_RE = re.compile(r"\{([a-z_]+)\}")


def _render_cmd_tokens(tokens: list[str], subs: dict[str, str]) -> list[str]:
    """Replace only known `{key}` placeholders without tripping on JSON braces."""
    return [_TOKEN_RE.sub(lambda m: subs.get(m.group(1), m.group(0)), str(tok)) for tok in tokens]


def build_child_env() -> dict[str, str]:
    """Strip nested-host env vars and internal supervisor PYTHONPATH before launching child CLIs."""
    env = dict(os.environ)
    for key in list(env):
        if key.startswith(("ANTIGRAVITY_", "AGY_ACP_")) or key in (
            "CLAUDECODE",
            "CLAUDE_CODE_ENTRYPOINT",
            "CLAUDE_CODE_SSE_PORT",
        ):
            env.pop(key, None)
    if "DEVLOOP_INJECTED_PYTHONPATH" in env:
        orig_pp = env.pop("DEVLOOP_ORIG_PYTHONPATH", "")
        env.pop("DEVLOOP_INJECTED_PYTHONPATH", None)
        if orig_pp:
            env["PYTHONPATH"] = orig_pp
        else:
            env.pop("PYTHONPATH", None)
    env["BROWSER"] = "true"
    env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
    return env


def _reap_if_child(pid: int) -> bool:
    try:
        wpid, _ = os.waitpid(pid, os.WNOHANG)
        return wpid == pid
    except ChildProcessError:
        return False


def _pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    if _reap_if_child(pid):
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _kill_process_group(pid: int, *, proc: subprocess.Popen[Any] | None = None) -> None:
    try:
        pgid = os.getpgid(pid)
    except OSError:
        return
    try:
        os.killpg(pgid, signal.SIGTERM)
    except OSError:
        return
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if proc is not None:
            if proc.poll() is not None:
                return
        elif not _pid_alive(pid):
            return
        time.sleep(0.1)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except OSError:
        return
    if proc is not None:
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
    else:
        _reap_if_child(pid)


def _run_one_attempt(
    argv: list[str],
    cwd: Path,
    out_path: Path,
    err_path: Path,
    timeout_s: int,
) -> tuple[int, bool, float, str]:
    t0 = time.monotonic()
    try:
        with out_path.open("wb") as fo, err_path.open("wb") as fe:
            proc = subprocess.Popen(
                argv,
                cwd=str(cwd),
                env=build_child_env(),
                stdin=subprocess.DEVNULL,
                stdout=fo,
                stderr=fe,
                start_new_session=True,
            )
    except OSError as exc:
        return -127, False, round(time.monotonic() - t0, 3), f"CLI binary unavailable ({argv[0] if argv else ''}): {exc}"
    timed_out = False
    try:
        rc = proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_process_group(proc.pid, proc=proc)
        rc = -9
    return rc, timed_out, round(time.monotonic() - t0, 3), ""


def supervise_slot(meta_path: Path) -> int:
    """Detached supervisor entry point: runs one reviewer CLI, handles 429 retry & 401/missing-CLI circuit break."""
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    argv = list(meta["argv"])
    cwd = Path(meta["snap_dir"])
    out_path = Path(meta["out_path"])
    err_path = Path(meta["err_path"])
    reply_path = Path(meta["reply_path"])
    status_path = Path(meta["status_path"])
    output_mode = str(meta.get("output_mode") or "stdout")
    timeout_s = int(meta.get("timeout_s") or DEFAULT_JOB_TIMEOUT_S)
    backoff_s = float(meta.get("retry_backoff_s", DEFAULT_RETRY_BACKOFF_S))

    total_elapsed = 0.0
    attempts = 0
    rc = 1
    timed_out = False
    status = "FAILED"
    err_note = ""
    circuit_break = False

    while attempts < 2:
        attempts += 1
        rc, timed_out, elapsed, launch_err = _run_one_attempt(argv, cwd, out_path, err_path, timeout_s)
        total_elapsed = round(total_elapsed + elapsed, 3)

        if rc == -127:
            status = "CLI_UNAVAILABLE"
            circuit_break = True
            err_note = launch_err
            break

        err_txt = err_path.read_text(encoding="utf-8", errors="replace") if err_path.is_file() else ""
        out_txt = out_path.read_text(encoding="utf-8", errors="replace") if out_path.is_file() else ""
        primary_diag = (err_txt if err_txt.strip() else out_txt)[-2000:]
        full_diag = (err_txt + "\n" + out_txt)[-2000:]

        if timed_out:
            status = "TIMEOUT"
            err_note = f"timed out after {timeout_s}s"
            break
        if rc == 0:
            if output_mode == "stdout":
                if not out_txt.strip() and err_txt.strip():
                    status = "FAILED"
                    err_note = err_txt.strip()[-300:]
                    break
                store.atomic_write(reply_path, out_txt)
            elif not reply_path.is_file() and out_txt.strip():
                store.atomic_write(reply_path, out_txt)
            status = "DONE"
            err_note = ""
            break
        if attempts == 1 and _RATE_LIMIT_RX.search(full_diag):
            time.sleep(max(0.0, backoff_s))
            continue
        if _AUTH_ERR_RX.search(primary_diag):
            status = "AUTH_ERROR"
            circuit_break = True
            err_note = primary_diag.strip()[-300:] or f"auth/billing failure (rc={rc})"
            break
        status = "FAILED"
        err_note = full_diag.strip()[-300:] or f"cli exited rc={rc}"
        break

    store.atomic_json(
        status_path,
        {
            "status": status,
            "rc": rc,
            "timed_out": timed_out,
            "attempts": attempts,
            "elapsed_s": total_elapsed,
            "circuit_break": circuit_break,
            "error": err_note,
            "finished_at": store.utc_now_iso(),
        },
    )
    return 0 if status == "DONE" else 1


def _resolve_model_and_effort(family_cfg: dict[str, Any], *, strict: bool) -> tuple[str, str]:
    cli_cfg = family_cfg.get("cli") or {}
    model = str(cli_cfg.get("strict_model" if strict else "model") or cli_cfg.get("model") or "").strip()
    effort = str(cli_cfg.get("strict_effort" if strict else "effort") or cli_cfg.get("effort") or ("high" if strict else "medium")).strip()
    return model, effort


def build_cli_command(
    family_name: str,
    family_cfg: dict[str, Any],
    *,
    strict: bool,
    snap_dir: Path,
    job_dir: Path,
    prompt_path: Path,
    reply_path: Path,
) -> tuple[list[str], str, str, str]:
    """Build (argv, output_mode, model, effort) strictly from roles.json `cli.cmd` or test env hook."""
    model, effort = _resolve_model_and_effort(family_cfg, strict=strict)
    prompt_ptr = f"Read {prompt_path} and follow it."
    subs = {
        "model": model,
        "effort": effort,
        "snap_dir": str(snap_dir),
        "job_dir": str(job_dir),
        "prompt_path": str(prompt_path),
        "reply_path": str(reply_path),
        "prompt_ptr": prompt_ptr,
        "family": family_name,
    }

    if override := os.environ.get("DEV_LOOP_REVIEWER_CMD", "").strip():
        argv = _render_cmd_tokens(shlex.split(override), subs)
        out_mode = os.environ.get("DEV_LOOP_REVIEWER_OUTPUT_MODE", "stdout").strip() or "stdout"
        return argv, out_mode, model or family_name, effort

    cli_cfg = family_cfg.get("cli")
    if not (isinstance(cli_cfg, dict) and isinstance(cli_cfg.get("cmd"), list) and cli_cfg["cmd"]):
        raise store.StoreError("INVALID_ROLES_CONFIG", f"Family `{family_name}` in roles.json missing cli.cmd.")
    argv = _render_cmd_tokens([str(tok) for tok in cli_cfg["cmd"]], subs)
    out_mode = str(cli_cfg.get("output_mode") or "stdout")
    return argv, out_mode, model, effort


def fetch_quota_entries(roles: dict[str, Any]) -> tuple[list[Any], set[str]]:
    """Fetch quota entries + metered channels from DEV_LOOP_QUOTA_FILE or local CLIs (timeout-safe)."""
    qfile = os.environ.get("DEV_LOOP_QUOTA_FILE", "").strip()
    if qfile:
        p = Path(qfile)
        if not p.is_file():
            return [], set()
        try:
            raw = p.read_text(encoding="utf-8")
        except OSError:
            return [], set()
        ad = quota_mod.get_parser_adapter("magpie_json")
        if ad is not None:
            entries, err = ad.parse(raw, quota_mod.QuotaParseContext())
            if entries is not None and err is None:
                return entries, {"magpie", "agy-cli"}
        try:
            obj = json.loads(raw)
            return (obj, {"magpie", "agy-cli"}) if isinstance(obj, list) else ([], set())
        except json.JSONDecodeError:
            return [], set()

    entries_out: list[Any] = []
    metered: set[str] = set()
    needed_provs = {
        str(src.get("provider") or "").strip()
        for fam in (roles.get("families") or {}).values()
        if isinstance(fam, dict)
        for src in (fam.get("quota_sources") or [])
        if isinstance(src, dict)
    }
    if any(p != "agy-cli" for p in needed_provs) and shutil.which("magpie"):
        try:
            proc = subprocess.run(["magpie", "quota", "--json"], text=True, capture_output=True, timeout=25)
            if proc.returncode == 0 and proc.stdout.strip():
                ad = quota_mod.get_parser_adapter("magpie_json")
                if ad is not None:
                    parsed, _ = ad.parse(proc.stdout, quota_mod.QuotaParseContext())
                    if parsed:
                        entries_out.extend(parsed)
                        metered.add("magpie")
        except (subprocess.TimeoutExpired, OSError):
            pass
    if "agy-cli" in needed_provs and shutil.which("agy"):
        try:
            proc = subprocess.run(
                ["agy", "--output-format", "json", "-p", "/usage"],
                env=build_child_env(),
                text=True,
                capture_output=True,
                timeout=25,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                ad = quota_mod.get_parser_adapter("agy_usage_json")
                if ad is not None:
                    parsed, _ = ad.parse(proc.stdout, quota_mod.QuotaParseContext(provider="agy-cli", kind="subscription"))
                    if parsed:
                        entries_out.extend(parsed)
                        metered.add("agy-cli")
        except (subprocess.TimeoutExpired, OSError):
            pass
    return entries_out, metered


def _cli_binary_available(family_cfg: dict[str, Any]) -> tuple[bool, str]:
    if os.environ.get("DEV_LOOP_REVIEWER_CMD", "").strip():
        return True, ""
    cmd = (family_cfg.get("cli") or {}).get("cmd") or []
    if not cmd:
        return False, "missing cli.cmd"
    exe = str(cmd[0])
    if shutil.which(exe) is None:
        return False, f"CLI binary `{exe}` not found on PATH"
    return True, ""


def select_eligible_families(
    roles: dict[str, Any],
    *,
    author_family: str,
    needed: int,
    circuit_broken: set[str],
    quota_entries: list[Any],
    metered_channels: set[str] | None = None,
    already_selected: set[str] | None = None,
    allow_same_family_second: bool = False,
    check_cli_binary: bool = True,
) -> tuple[list[tuple[str, bool]], dict[str, str]]:
    """Select up to `needed` reviewers as [(family, same_family_blind)].

    Slot 1 is ALWAYS cross-family. When `allow_same_family_second` is enabled (2-family pool on strict L2),
    Slot 2 may use a fresh-context blind reviewer from `author_family` if no 2nd cross-family is available.
    """
    families = roles.get("families") or {}
    order_map = roles.get("review_order_by_author_family") or {}
    default_order = list(roles.get("default_review_order") or [])
    raw_candidates = list(order_map.get(author_family) or default_order or [f for f in families if f != author_family])
    qpol = roles.get("quota_policy") or {}
    skip_set = set(circuit_broken) | set(already_selected or ())
    chosen: list[tuple[str, bool]] = []
    skipped: dict[str, str] = {}

    def _try_pick(fam: str, same_fam: bool) -> bool:
        if fam not in families:
            return False
        if fam in skip_set:
            skipped[fam] = "circuit_broken_or_used"
            return False
        if check_cli_binary:
            bin_ok, bin_why = _cli_binary_available(families[fam])
            if not bin_ok:
                skipped[fam] = bin_why
                return False
        ok, why = policy.eval_family_quota_ok(
            families[fam],
            quota_entries,
            qpol,
            parse_balance_fn=quota_mod.parse_balance,
            metered_channels=metered_channels,
        )
        if not ok:
            skipped[fam] = why
            return False
        chosen.append((fam, same_fam))
        skip_set.add(fam)
        return True

    # Pass 1: strictly cross-family candidates first.
    for fam in raw_candidates:
        if fam == author_family:
            continue
        _try_pick(fam, False)
        if len(chosen) >= needed:
            return chosen, skipped

    # Pass 2: L2 2nd seat in a 2-family pool (ONLY when at least 1 cross-family reviewer exists).
    has_cross_already = bool(chosen) or any(f != author_family for f in (already_selected or ()))
    if (
        allow_same_family_second
        and len(chosen) < needed
        and has_cross_already
        and author_family in families
    ):
        _try_pick(author_family, True)

    return chosen, skipped


def _load_prompt_template(phase: str) -> str:
    fname = "plan-review.md" if phase == "plan" else "review.md"
    engine_prompt = Path(__file__).resolve().parent.parent.parent / "prompts" / fname
    if not engine_prompt.is_file():
        raise store.StoreError("MISSING_PROMPT_TEMPLATE", f"Engine prompt template not found: {engine_prompt}")
    return engine_prompt.read_text(encoding="utf-8")


def _spawn_supervisor(meta_path: Path, job_dir: Path) -> int:
    """Spawn detached supervisor from `job_dir` (never `snap_dir`, preventing candidate sys.path[0] hijack)."""
    scripts_dir = str(Path(__file__).resolve().parent.parent)
    env = dict(os.environ)
    prev_pp = env.get("PYTHONPATH", "")
    env["DEVLOOP_ORIG_PYTHONPATH"] = prev_pp
    env["DEVLOOP_INJECTED_PYTHONPATH"] = scripts_dir
    env["PYTHONPATH"] = f"{scripts_dir}:{prev_pp}" if prev_pp else scripts_dir
    proc = subprocess.Popen(
        [sys.executable, "-m", "devloop.runner", "--supervise", str(meta_path)],
        cwd=str(job_dir),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    return proc.pid


def _spawn_slot(
    *,
    slot_name: str,
    family: str,
    same_family_blind: bool,
    family_cfg: dict[str, Any],
    strict: bool,
    mode: str,
    job_dir: Path,
    snap_dir: Path,
    prompt_path: Path,
    timeout_s: int,
    retry_backoff_s: float,
) -> dict[str, Any]:
    slot_dir = job_dir / slot_name
    slot_dir.mkdir(parents=True, exist_ok=True)
    reply_path = slot_dir / "reply.txt"
    out_path = slot_dir / "slot.out"
    err_path = slot_dir / "slot.err"
    status_path = slot_dir / "slot_status.json"
    meta_path = slot_dir / "meta.json"
    for stale in (reply_path, status_path, out_path, err_path):
        if stale.is_file():
            stale.unlink()
    argv, out_mode, model, effort = build_cli_command(
        family,
        family_cfg,
        strict=strict,
        snap_dir=snap_dir,
        job_dir=job_dir,
        prompt_path=prompt_path,
        reply_path=reply_path,
    )
    store.atomic_json(
        meta_path,
        {
            "slot": slot_name,
            "family": family,
            "model": model,
            "effort": effort,
            "argv": argv,
            "output_mode": out_mode,
            "snap_dir": str(snap_dir),
            "job_dir": str(job_dir),
            "prompt_path": str(prompt_path),
            "reply_path": str(reply_path),
            "out_path": str(out_path),
            "err_path": str(err_path),
            "status_path": str(status_path),
            "timeout_s": timeout_s,
            "retry_backoff_s": retry_backoff_s,
        },
    )
    pid = _spawn_supervisor(meta_path, job_dir) if mode == "cli" else None
    return {
        "family": family,
        "model": model,
        "effort": effort,
        "same_family_blind": bool(same_family_blind),
        "status": "RUNNING" if mode == "cli" else "EXTERNAL_PENDING",
        "pid": pid,
        "meta_path": str(meta_path),
        "prompt_path": str(prompt_path),
        "reply_path": str(reply_path),
        "status_path": str(status_path),
        "elapsed_s": 0.0,
        "error": "",
    }


def cleanup_active_review(repo: Path, slice_state: dict[str, Any], *, phase: str | None = None) -> None:
    """Kill any still-running detached supervisors and remove leftover snapshot worktrees."""
    keys = ["plan_review"] if phase == "plan" else (["review"] if phase == "code" else ["plan_review", "review"])
    for key in keys:
        rev = slice_state.get(key)
        if not isinstance(rev, dict):
            continue
        for info in (rev.get("reviewers") or {}).values():
            if isinstance(info, dict) and info.get("status") == "RUNNING" and _pid_alive(info.get("pid")):
                _kill_process_group(int(info["pid"]))
                info["status"] = "ABORTED"
        snap = str(rev.get("snap_dir") or "")
        if snap:
            store.remove_snapshot_worktree(repo, Path(snap))
            rev["snap_dir"] = ""


def _archive_round(slice_state: dict[str, Any], rev: dict[str, Any]) -> None:
    if rev.get("status") not in ("COMPLETED", "SKIPPED_QUOTA", "FAILED", "INSUFFICIENT", "PAUSED_QUOTA"):
        return
    if not rev.get("round") and not rev.get("reviewers") and not rev.get("findings"):
        return
    history = slice_state.setdefault("review_history", [])
    history.append({
        "round": rev.get("round", 0),
        "phase": rev.get("phase", "code"),
        "profile": rev.get("profile"),
        "mode": rev.get("mode"),
        "tree_sha": rev.get("tree_sha"),
        "status": rev.get("status"),
        "reviewers": {
            s: {
                "family": i.get("family"),
                "model": i.get("model"),
                "same_family_blind": bool(i.get("same_family_blind")),
                "status": i.get("status"),
                "elapsed_s": float(i.get("elapsed_s", 0.0)),
                "error": i.get("error", ""),
            }
            for s, i in (rev.get("reviewers") or {}).items()
            if isinstance(i, dict)
        },
        "findings": list(rev.get("findings") or []),
        "truncated_count": int(rev.get("truncated_count") or 0),
        "skipped_reason": rev.get("skipped_reason"),
    })


def _check_branch_budget_exceeded(roles: dict[str, Any], branch_budget: dict[str, Any], slice_state: dict[str, Any]) -> str | None:
    if st.has_approval(slice_state, "budget"):
        return None
    bcfg = roles.get("budget") or {}
    max_wall = float(bcfg.get("max_wall_time_seconds") or 0)
    if max_wall > 0 and float(branch_budget.get("reviewer_seconds", 0.0)) >= max_wall:
        return f"branch reviewer_seconds ({branch_budget.get('reviewer_seconds')}) >= limit ({max_wall}s)"
    max_jobs = int(bcfg.get("max_review_jobs_per_branch") or 0)
    if max_jobs > 0 and int(branch_budget.get("review_jobs", 0)) >= max_jobs:
        return f"branch review_jobs ({branch_budget.get('review_jobs')}) >= limit ({max_jobs})"
    return None


def check_strict_delta_required(
    repo: Path,
    slice_state: dict[str, Any],
    current_tree: str,
    roles: dict[str, Any],
) -> bool:
    """True when strict (L2) had post-review edits hitting sensitive/protected paths or churn threshold."""
    if slice_state.get("effective_profile") != "strict":
        return False
    rev = slice_state.get("review") or {}
    if rev.get("status") != "COMPLETED" or rev.get("delta_used"):
        return False
    prev_tree = rev.get("tree_sha")
    if not prev_tree or prev_tree == current_tree:
        return False
    entries = store.diff_name_status(repo, prev_tree, current_tree)
    changed = [p for _, p in entries]
    if policy.match_globs(changed, roles.get("sensitive_globs") or []):
        return True
    base_manifest, _ = store.read_base_manifest(repo, str(slice_state["base_sha"]))
    if policy.check_protect_hits(changed, base_manifest.get("protect") or []):
        return True
    hunks = store.diff_hunks(repo, prev_tree, current_tree)
    churn = sum(len(rem) + len(add) for rem, add in hunks.values())
    threshold = int((roles.get("review_policy") or {}).get("regression_recheck_line_threshold") or 120)
    return churn >= threshold


def run_review(
    repo: Path,
    roles: dict[str, Any],
    *,
    phase: str = "code",
    mode: str = "cli",
    wait_s: int = 300,
    force: bool = False,
    cli_cmd: str = "python3 scripts/loop.py",
) -> dict[str, Any]:
    """Single-verb start-or-attach review runner. Releases WorktreeLock while waiting."""
    rev_key = "plan_review" if phase == "plan" else "review"
    allow_sf = bool((roles.get("review_policy") or {}).get("allow_same_family_second_reviewer_in_strict", False))

    # Phase 1 (locked): inspect state, validate preconditions, select families BEFORE creating snapshot, launch.
    with store.WorktreeLock(repo):
        slice_state = store.load_slice_state(repo)
        if slice_state is None:
            raise store.StoreError("NO_ACTIVE_SLICE", "No active slice in this worktree.")
        branch = str(slice_state["branch"])
        budget = store.load_branch_budget(repo, branch)
        if b_err := _check_branch_budget_exceeded(roles, budget, slice_state):
            slice_state["phase"] = "PAUSED_FOR_DECISION"
            slice_state["pause_reason"] = "BRANCH_BUDGET_EXCEEDED"
            slice_state["pause_detail"] = {"error": b_err}
            store.save_slice_state(repo, slice_state)
            return {
                "status": "PAUSED_FOR_DECISION",
                "reason": "BRANCH_BUDGET_EXCEEDED",
                "error": b_err,
                "next": st.next_step(slice_state, cli_cmd=cli_cmd),
            }

        profile = str(slice_state.get("effective_profile") or "standard")
        if phase == "plan":
            needed = st.PROFILE_PLAN_REVIEWERS.get(profile, 0)
            if needed == 0 and not force:
                return {"status": "OK", "review_status": "SKIPPED_PROFILE", "message": f"Profile `{profile}` skips plan review."}
            needed = max(needed, 1 if force else 0)
            _, candidate_tree = store.compute_candidate_tree(repo)
            changed_files = [p for _, p in store.diff_name_status(repo, str(slice_state["base_sha"]), candidate_tree)]
        else:
            verify_rec = slice_state.get("verify")
            _, candidate_tree = store.compute_candidate_tree(repo)
            _, manifest_hash = store.read_base_manifest(repo, str(slice_state["base_sha"]))
            if not verify_rec or not verify_rec.get("passed"):
                raise store.StoreError("VERIFY_REQUIRED", "Run `verify` and pass deterministic checks before `review`.")
            if verify_rec.get("tree_sha") != candidate_tree or verify_rec.get("manifest_hash") != manifest_hash:
                raise store.StoreError("VERIFY_STALE", "Working tree changed since last verify; re-run `verify` before `review`.")
            needed = st.PROFILE_REVIEWERS.get(profile, 1)
            if needed == 0 and not force:
                return {"status": "OK", "review_status": "SKIPPED_SMOKE", "message": "Profile `smoke` (L0) skips code review."}
            needed = max(needed, 1 if force else 0)
            changed_files = list(verify_rec.get("changed_files") or [])

        rev = slice_state.get(rev_key)
        if not isinstance(rev, dict):
            rev = st.empty_review_slot(phase)
            slice_state[rev_key] = rev

        is_delta = False
        if rev.get("status") == "COMPLETED" and rev.get("phase") == phase:
            rev_prof = str(rev.get("profile") or "standard")
            prof_upgraded = st.PROFILE_RANK.get(rev_prof, 1) < st.PROFILE_RANK.get(profile, 1)
            if phase == "code" and prof_upgraded:
                is_delta = False
            elif phase == "code" and check_strict_delta_required(repo, slice_state, candidate_tree, roles):
                is_delta = True
            elif not force:
                return {
                    "status": "OK",
                    "review_status": "COMPLETED",
                    "cached": True,
                    "phase": phase,
                    "findings": rev.get("findings") or [],
                    "truncated_count": rev.get("truncated_count", 0),
                    "reviewers": rev.get("reviewers") or {},
                    "next": st.next_step(slice_state, cli_cmd=cli_cmd),
                }

        same_round = (
            rev.get("status") in ("RUNNING", "EXTERNAL_PENDING")
            and rev.get("phase") == phase
            and rev.get("tree_sha") == candidate_tree
            and rev.get("mode") == mode
            and not force
        )

        if not same_round:
            if rev.get("status") in ("RUNNING", "EXTERNAL_PENDING"):
                cleanup_active_review(repo, slice_state, phase=phase)
            _archive_round(slice_state, rev)

            author_family = str((slice_state.get("contract") or {}).get("author_family") or "gemini")
            circuit_broken = set(rev.get("circuit_broken") or [])
            quota_entries, metered_channels = ([], set()) if mode == "external" else fetch_quota_entries(roles)
            chosen, skipped_fams = select_eligible_families(
                roles,
                author_family=author_family,
                needed=needed,
                circuit_broken=circuit_broken,
                quota_entries=quota_entries,
                metered_channels=metered_channels if mode != "external" else None,
                allow_same_family_second=(allow_sf and profile == "strict" and phase == "code" and needed >= 2),
                check_cli_binary=(mode == "cli"),
            )
            waived = st.has_approval(slice_state, "review")
            shortfall = (len(chosen) < needed) and (profile == "strict") and (phase == "code") and not waived
            if not chosen or shortfall:
                why = "; ".join(f"{k}: {v}" for k, v in sorted(skipped_fams.items())) or "no eligible reviewer family"
                if profile == "strict" and not waived:
                    reason_code = "NO_ELIGIBLE_REVIEWER_FAMILY" if not chosen else "INSUFFICIENT_STRICT_REVIEWERS"
                    rev["status"] = "PAUSED_QUOTA" if not chosen else "INSUFFICIENT"
                    rev["phase"] = phase
                    rev["profile"] = profile
                    rev["tree_sha"] = candidate_tree
                    rev["skipped_reason"] = why
                    slice_state["phase"] = "PAUSED_FOR_DECISION"
                    slice_state["pause_reason"] = reason_code
                    slice_state["pause_detail"] = {"needed": needed, "eligible": [f for f, _ in chosen], "skipped_families": skipped_fams, "error": why}
                    store.save_slice_state(repo, slice_state)
                    return {
                        "status": "PAUSED_FOR_DECISION",
                        "reason": reason_code,
                        "needed": needed,
                        "eligible_families": [f for f, _ in chosen],
                        "skipped_families": skipped_fams,
                        "error": why,
                        "next": st.next_step(slice_state, cli_cmd=cli_cmd),
                    }
                if not chosen:
                    rev["status"] = "SKIPPED_QUOTA"
                    rev["phase"] = phase
                    rev["profile"] = profile
                    rev["tree_sha"] = candidate_tree
                    rev["skipped_reason"] = why
                    rev["reviewers"] = {}
                    rev["findings"] = []
                    store.save_slice_state(repo, slice_state)
                    return {
                        "status": "OK",
                        "review_status": "SKIPPED_QUOTA",
                        "skipped_reason": why,
                        "skipped_families": skipped_fams,
                        "next": st.next_step(slice_state, cli_cmd=cli_cmd),
                    }

            round_num = int(slice_state.get("review_round") or 0) + 1
            slice_state["review_round"] = round_num
            round_tag = f"{phase}-delta" if is_delta else phase
            job_dir = store.slice_artifacts_dir(repo, str(slice_state["slice_id"])) / "jobs" / f"r{round_num}-{round_tag}-{candidate_tree[:10]}"
            job_dir.mkdir(parents=True, exist_ok=True)
            snap_dir = job_dir / "snap"
            if snap_dir.exists():
                store.remove_snapshot_worktree(repo, snap_dir)
            store.create_snapshot_worktree(repo, candidate_tree, snap_dir, label=f"devloop5-review-r{round_num}-{round_tag}")

            diff_path_str = ""
            if phase == "code":
                diff_res = store.run_git(repo, "diff", "--no-color", str(slice_state["base_sha"]), candidate_tree)
                if diff_res.returncode == 0 and diff_res.stdout:
                    diff_file = job_dir / "diff.patch"
                    diff_txt = diff_res.stdout
                    if len(diff_txt) > 262144:
                        diff_txt = diff_txt[:262144] + "\n... [diff truncated to 256 KB; read individual files in snapshot]\n"
                    store.atomic_write(diff_file, diff_txt)
                    diff_path_str = str(diff_file)

            review_md = store.read_git_blob(repo, str(slice_state["base_sha"]), "REVIEW.md") or ""
            template = _load_prompt_template(phase)
            prompt_text = review.build_review_prompt(
                template,
                slice_state,
                phase=phase,
                changed_files=changed_files,
                review_md=review_md,
                roles=roles,
                candidate_tree=candidate_tree,
                diff_path=diff_path_str,
            )
            prompt_path = job_dir / "prompt.md"
            store.atomic_write(prompt_path, prompt_text)

            slots: dict[str, dict[str, Any]] = {}
            families_cfg = roles.get("families") or {}
            timeout_s = int(os.environ.get("DEV_LOOP_REVIEW_TIMEOUT_S", str(DEFAULT_JOB_TIMEOUT_S)))
            retry_backoff_s = float(os.environ.get("DEV_LOOP_RETRY_BACKOFF_S", str(DEFAULT_RETRY_BACKOFF_S)))
            for idx, (fam, same_fam) in enumerate(chosen, 1):
                slot_name = f"reviewer_{idx}"
                slots[slot_name] = _spawn_slot(
                    slot_name=slot_name,
                    family=fam,
                    same_family_blind=same_fam,
                    family_cfg=families_cfg[fam],
                    strict=(profile == "strict"),
                    mode=mode,
                    job_dir=job_dir,
                    snap_dir=snap_dir,
                    prompt_path=prompt_path,
                    timeout_s=timeout_s,
                    retry_backoff_s=retry_backoff_s,
                )

            rev.update({
                "status": "RUNNING" if mode == "cli" else "EXTERNAL_PENDING",
                "phase": phase,
                "profile": profile,
                "mode": mode,
                "round": round_num,
                "needed": needed,
                "tree_sha": candidate_tree,
                "job_dir": str(job_dir),
                "snap_dir": str(snap_dir),
                "prompt_path": str(prompt_path),
                "reviewers": slots,
                "findings": [],
                "truncated_count": 0,
                "skipped_reason": None,
                "skipped_families": skipped_fams,
                "circuit_broken": sorted(circuit_broken),
                "delta_used": bool(rev.get("delta_used")) or is_delta,
            })
            slice_state["phase"] = "REVIEWING"
            slice_state["pause_reason"] = None
            slice_state["pause_detail"] = None
            store.save_slice_state(repo, slice_state)

        watch_slots = {k: dict(v) for k, v in (rev.get("reviewers") or {}).items()}
        snap_dir_str = str(rev.get("snap_dir") or "")
        job_dir_str = str(rev.get("job_dir") or "")
        prompt_path_str = str(rev.get("prompt_path") or "")

    # Phase 2 (UNLOCKED): bounded wait for detached supervisors (or check external replies).
    if mode == "external":
        pending = [s for s, info in watch_slots.items() if not Path(info["reply_path"]).is_file()]
        if pending:
            return {
                "status": "EXTERNAL_PENDING",
                "phase": phase,
                "pending_slots": pending,
                "jobs": [
                    {
                        "slot": s,
                        "family": info["family"],
                        "model": info["model"],
                        "effort": info["effort"],
                        "same_family_blind": bool(info.get("same_family_blind")),
                        "snap_dir": snap_dir_str,
                        "prompt_path": info["prompt_path"],
                        "reply_path": info["reply_path"],
                    }
                    for s, info in sorted(watch_slots.items())
                ],
                "command": f"{cli_cmd} review --phase {phase} --mode external",
            }
    else:
        deadline = time.monotonic() + max(0, int(wait_s))
        while True:
            pending = []
            for s, info in watch_slots.items():
                if info.get("status") != "RUNNING":
                    continue
                if Path(info["status_path"]).is_file():
                    continue
                if _pid_alive(info.get("pid")):
                    pending.append(s)
            if not pending:
                break
            if time.monotonic() >= deadline:
                return {
                    "status": "RUNNING",
                    "phase": phase,
                    "pending_slots": sorted(pending),
                    "completed_slots": sorted(s for s in watch_slots if s not in pending),
                    "command": f"{cli_cmd} review --phase {phase}",
                }
            time.sleep(0.2)

    # Phase 3 (locked): collect finished slot statuses, handle fallback, parse replies, cleanup snap.
    with store.WorktreeLock(repo):
        slice_state = store.load_slice_state(repo)
        if slice_state is None:
            raise store.StoreError("NO_ACTIVE_SLICE", "Active slice disappeared during review.")
        rev = slice_state[rev_key]
        slots = rev["reviewers"]
        circuit_broken = set(rev.get("circuit_broken") or [])
        author_family = str((slice_state.get("contract") or {}).get("author_family") or "gemini")
        profile = str(slice_state.get("effective_profile") or "standard")
        needed = int(rev.get("needed") or (st.PROFILE_PLAN_REVIEWERS.get(profile, 0) if phase == "plan" else st.PROFILE_REVIEWERS.get(profile, 1)))
        families_cfg = roles.get("families") or {}
        used_families = {info["family"] for info in slots.values()}
        timeout_s = int(os.environ.get("DEV_LOOP_REVIEW_TIMEOUT_S", str(DEFAULT_JOB_TIMEOUT_S)))
        retry_backoff_s = float(os.environ.get("DEV_LOOP_RETRY_BACKOFF_S", str(DEFAULT_RETRY_BACKOFF_S)))
        fallback_spawned = False

        for slot_name, info in list(slots.items()):
            if info.get("status") in ("OK", "PARSE_ERROR", "TIMEOUT", "AUTH_ERROR", "CLI_UNAVAILABLE", "FAILED"):
                continue
            if mode == "external":
                rp = Path(info["reply_path"])
                raw_reply = rp.read_text(encoding="utf-8", errors="replace") if rp.is_file() else ""
                parsed, perr = review.parse_review_reply(raw_reply, reviewer_slot=slot_name, family=info["family"])
                if parsed is None:
                    info["status"] = "PARSE_ERROR"
                    info["error"] = perr or "parse failed"
                else:
                    info["status"] = "OK"
                    info["verdict"] = parsed["verdict"]
                    info["summary"] = parsed["summary"]
                    info["findings"] = parsed["findings"]
                    info["error"] = ""
                continue

            sp = Path(info["status_path"])
            if not sp.is_file():
                info["status"] = "FAILED"
                info["error"] = "supervisor exited without status file"
                continue
            sdata = json.loads(sp.read_text(encoding="utf-8"))
            info["elapsed_s"] = float(sdata.get("elapsed_s", 0.0))
            if sdata.get("circuit_break"):
                circuit_broken.add(info["family"])
            if sdata.get("status") != "DONE":
                info["status"] = str(sdata.get("status") or "FAILED")
                info["error"] = str(sdata.get("error") or "reviewer failed")
                if info["status"] in ("AUTH_ERROR", "CLI_UNAVAILABLE"):
                    quota_entries, metered_channels = fetch_quota_entries(roles)
                    repl, _ = select_eligible_families(
                        roles,
                        author_family=author_family,
                        needed=1,
                        circuit_broken=circuit_broken,
                        quota_entries=quota_entries,
                        metered_channels=metered_channels,
                        already_selected=used_families,
                        allow_same_family_second=(allow_sf and profile == "strict" and phase == "code"),
                        check_cli_binary=True,
                    )
                    if repl:
                        new_fam, same_fam = repl[0]
                        used_families.add(new_fam)
                        fb_slot = f"{slot_name}_fb"
                        slots[fb_slot] = _spawn_slot(
                            slot_name=fb_slot,
                            family=new_fam,
                            same_family_blind=same_fam,
                            family_cfg=families_cfg[new_fam],
                            strict=(profile == "strict"),
                            mode="cli",
                            job_dir=Path(job_dir_str),
                            snap_dir=Path(snap_dir_str),
                            prompt_path=Path(prompt_path_str),
                            timeout_s=timeout_s,
                            retry_backoff_s=retry_backoff_s,
                        )
                        fallback_spawned = True
                continue

            rp = Path(info["reply_path"])
            raw_reply = rp.read_text(encoding="utf-8", errors="replace") if rp.is_file() else ""
            parsed, perr = review.parse_review_reply(raw_reply, reviewer_slot=slot_name, family=info["family"])
            if parsed is None:
                info["status"] = "PARSE_ERROR"
                info["error"] = perr or "parse failed"
            else:
                info["status"] = "OK"
                info["verdict"] = parsed["verdict"]
                info["summary"] = parsed["summary"]
                info["findings"] = parsed["findings"]
                info["error"] = ""

        rev["circuit_broken"] = sorted(circuit_broken)
        if fallback_spawned:
            store.save_slice_state(repo, slice_state)
        else:
            if snap_dir_str:
                store.remove_snapshot_worktree(repo, Path(snap_dir_str))
                rev["snap_dir"] = ""

            ok_fams = st.ok_reviewer_families(rev)
            total_jobs = len(slots)
            total_secs = round(sum(float(info.get("elapsed_s", 0.0)) for info in slots.values()), 3)
            slice_state["cost"]["review_jobs"] = int(slice_state["cost"].get("review_jobs", 0)) + total_jobs
            slice_state["cost"]["reviewer_seconds"] = round(float(slice_state["cost"].get("reviewer_seconds", 0.0)) + total_secs, 3)
            store.update_branch_budget(
                repo,
                str(slice_state["branch"]),
                review_jobs=total_jobs,
                reviewer_seconds=total_secs,
            )

            waived = st.has_approval(slice_state, "review")
            strict_quorum_failed = (profile == "strict" and phase == "code" and len(ok_fams) < needed and not waived)
            if not ok_fams or strict_quorum_failed:
                if profile == "strict" and not waived:
                    reason_code = "ALL_REVIEWERS_FAILED" if not ok_fams else "INSUFFICIENT_STRICT_REVIEWERS"
                    rev["status"] = "FAILED" if not ok_fams else "INSUFFICIENT"
                    slice_state["phase"] = "PAUSED_FOR_DECISION"
                    slice_state["pause_reason"] = reason_code
                    slice_state["pause_detail"] = {
                        "needed": needed,
                        "completed_families": ok_fams,
                        "reviewers": {s: info.get("error") or info.get("status") for s, info in slots.items()},
                    }
                    store.save_slice_state(repo, slice_state)
                    return {
                        "status": "PAUSED_FOR_DECISION",
                        "reason": reason_code,
                        "needed": needed,
                        "completed_families": ok_fams,
                        "reviewers": slots,
                        "next": st.next_step(slice_state, cli_cmd=cli_cmd),
                    }
                if not ok_fams:
                    rev["status"] = "SKIPPED_QUOTA"
                    rev["skipped_reason"] = "all reviewer slots failed or returned unparseable output"
                    rev["findings"] = []
                    slice_state["phase"] = "READY" if phase == "code" else slice_state.get("phase", "INIT")
                    store.save_slice_state(repo, slice_state)
                    return {
                        "status": "OK",
                        "review_status": "SKIPPED_QUOTA",
                        "warning": "No reviewer produced a valid parsed reply; surfaced in Unverified Surface.",
                        "reviewers": {s: {"family": i["family"], "status": i["status"], "error": i["error"]} for s, i in slots.items()},
                        "next": st.next_step(slice_state, cli_cmd=cli_cmd),
                    }

            seq_key = "plan_finding_seq" if phase == "plan" else "finding_seq"
            id_prefix = "P" if phase == "plan" else "F"
            start_seq = int(slice_state.get(seq_key) or 0) + 1
            max_k = review.resolve_k_cap(profile, roles)
            findings, trunc, next_seq = review.aggregate_review_findings(
                slots,
                profile,
                start_seq=start_seq,
                id_prefix=id_prefix,
                max_k=max_k,
                tree_sha=str(rev.get("tree_sha") or ""),
                phase=phase,
                round_num=int(rev.get("round") or 1),
            )
            slice_state[seq_key] = next_seq - 1
            rev["status"] = "COMPLETED"
            rev["findings"] = findings
            rev["truncated_count"] = trunc
            if phase == "code":
                slice_state["phase"] = "READY"
            else:
                verify_ok = bool((slice_state.get("verify") or {}).get("passed"))
                slice_state["phase"] = "VERIFIED" if verify_ok else "INIT"
            store.save_slice_state(repo, slice_state)
            return {
                "status": "OK",
                "review_status": "COMPLETED",
                "phase": phase,
                "profile": profile,
                "round": rev.get("round", 1),
                "findings": findings,
                "truncated_count": trunc,
                "reviewers": {
                    s: {
                        "family": i["family"],
                        "model": i["model"],
                        "same_family_blind": bool(i.get("same_family_blind")),
                        "status": i["status"],
                        "elapsed_s": i.get("elapsed_s", 0.0),
                        "error": i.get("error", ""),
                    }
                    for s, i in slots.items()
                },
                "next": st.next_step(slice_state, cli_cmd=cli_cmd),
            }

    return run_review(repo, roles, phase=phase, mode=mode, wait_s=wait_s, force=False, cli_cmd=cli_cmd)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--supervise":
        raise SystemExit(supervise_slot(Path(sys.argv[2])))
    raise SystemExit(2)
