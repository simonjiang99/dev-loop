"""IO layer for v5.1 detached snapshot-worktree review runner.

Implements single-verb start-or-attach with bounded wait (`--wait`), detached supervisor
processes (`start_new_session=True`, file-redirected stdout/stderr, `os.killpg` timeout cleanup),
read-only snapshot worktrees (`git commit-tree` + `worktree add --detach`), 429 retry-once,
401/402 circuit breaking + cross-family fallback, quota floor checking, and `--mode external`.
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

from devloop import quota as quota_mod

from . import policy, review, state as st, store

DEFAULT_JOB_TIMEOUT_S = 900
DEFAULT_RETRY_BACKOFF_S = 5.0

_AUTH_ERR_RX = re.compile(
    r"\b(?:401|402|unauthorized|payment required|authentication required|not logged in|invalid api key|token expired|oauth)\b",
    re.I,
)
_RATE_LIMIT_RX = re.compile(
    r"\b(?:429|rate[ _-]?limit|too many requests|quota exceeded|overloaded)\b",
    re.I,
)


def build_child_env() -> dict[str, str]:
    """Strip nested-host env vars that block child CLIs (tested in S0)."""
    env = dict(os.environ)
    for key in list(env):
        if key.startswith(("ANTIGRAVITY_", "AGY_ACP_")) or key in (
            "CLAUDECODE",
            "CLAUDE_CODE_ENTRYPOINT",
            "CLAUDE_CODE_SSE_PORT",
        ):
            env.pop(key, None)
    env["BROWSER"] = "true"
    env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
    return env


def _pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _kill_process_group(pid: int) -> None:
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
        if not _pid_alive(pid):
            return
        time.sleep(0.1)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except OSError:
        return


def _run_one_attempt(
    argv: list[str],
    cwd: Path,
    out_path: Path,
    err_path: Path,
    timeout_s: int,
) -> tuple[int, bool, float]:
    t0 = time.monotonic()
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
    timed_out = False
    try:
        rc = proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_process_group(proc.pid)
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        rc = -9
    return rc, timed_out, round(time.monotonic() - t0, 3)


def supervise_slot(meta_path: Path) -> int:
    """Detached supervisor entry point: runs one reviewer CLI, handles 429 retry & 401 circuit break."""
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
        rc, timed_out, elapsed = _run_one_attempt(argv, cwd, out_path, err_path, timeout_s)
        total_elapsed = round(total_elapsed + elapsed, 3)
        err_txt = err_path.read_text(encoding="utf-8", errors="replace") if err_path.is_file() else ""
        out_txt = out_path.read_text(encoding="utf-8", errors="replace") if out_path.is_file() else ""
        diag = (err_txt + "\n" + out_txt)[-2000:]

        if timed_out:
            status = "TIMEOUT"
            err_note = f"timed out after {timeout_s}s"
            break
        if rc == 0:
            if output_mode == "stdout":
                store.atomic_write(reply_path, out_txt)
            elif not reply_path.is_file() and out_txt.strip():
                store.atomic_write(reply_path, out_txt)
            status = "DONE"
            err_note = ""
            break
        if _AUTH_ERR_RX.search(diag):
            status = "AUTH_ERROR"
            circuit_break = True
            err_note = diag.strip()[-300:] or f"auth/billing failure (rc={rc})"
            break
        if attempts == 1 and _RATE_LIMIT_RX.search(diag):
            time.sleep(max(0.0, backoff_s))
            continue
        status = "FAILED"
        err_note = diag.strip()[-300:] or f"cli exited rc={rc}"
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
    # Support both v5 `cli` schema and v4 `t3_*_target` schema during S2 staging.
    cli_cfg = family_cfg.get("cli")
    if isinstance(cli_cfg, dict):
        model = str(cli_cfg.get("strict_model" if strict else "model") or cli_cfg.get("model") or "").strip()
        effort = str(cli_cfg.get("strict_effort" if strict else "effort") or cli_cfg.get("effort") or ("high" if strict else "medium")).strip()
        return model, effort
    key_order = (
        ("t3_reviewer_high_target", "t3_high_target", "t3_reviewer_target", "t3_target")
        if strict
        else ("t3_reviewer_target", "t3_target")
    )
    tgt: dict[str, Any] = {}
    for k in key_order:
        if isinstance(family_cfg.get(k), dict):
            tgt = family_cfg[k]
            break
    model = str(tgt.get("model") or "").strip()
    opts = tgt.get("options") or {}
    effort = str(opts.get("effort") or opts.get("reasoningEffort") or opts.get("thought_level") or ("high" if strict else "medium")).strip()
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
    """Build (argv, output_mode, model, effort) strictly from roles.json or env test hook."""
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
        argv = [tok.format(**subs) for tok in shlex.split(override)]
        out_mode = os.environ.get("DEV_LOOP_REVIEWER_OUTPUT_MODE", "stdout").strip() or "stdout"
        return argv, out_mode, model or family_name, effort

    cli_cfg = family_cfg.get("cli")
    if isinstance(cli_cfg, dict) and isinstance(cli_cfg.get("cmd"), list) and cli_cfg["cmd"]:
        argv = [str(tok).format(**subs) for tok in cli_cfg["cmd"]]
        out_mode = str(cli_cfg.get("output_mode") or "stdout")
        return argv, out_mode, model, effort

    # Derive S0-verified CLI argv from provider metadata in roles.json (zero hardcoded models).
    qprovs = {str(s.get("provider") or "").lower() for s in (family_cfg.get("quota_sources") or []) if isinstance(s, dict)}
    if "codex" in qprovs or family_name == "gpt":
        argv = [
            "codex", "exec", "--ephemeral", "-s", "read-only",
            "-C", str(snap_dir),
            *(["-m", model] if model else []),
            "-c", f"model_reasoning_effort={effort}",
            "-o", str(reply_path),
            prompt_ptr,
        ]
        return argv, "file", model, effort
    if "claude" in qprovs or family_name == "claude":
        argv = [
            "claude", "-p",
            "--permission-mode", "plan",
            "--permission-prompts", "none",
            "--tools", "Read,Glob,Grep",
            "--no-session-persistence",
            "--disable-slash-commands",
            "--add-dir", str(job_dir),
            *(["--model", model] if model else []),
            "--effort", effort,
            "--output-format", "text",
            prompt_ptr,
        ]
        return argv, "stdout", model, effort
    argv = [
        "agy", "--mode", "plan",
        "--add-dir", str(job_dir),
        *(["--model", model] if model else []),
        "--effort", effort,
        "--output-format", "text",
        "-p", prompt_ptr,
    ]
    return argv, "stdout", model, effort


def fetch_quota_entries(roles: dict[str, Any]) -> list[Any]:
    """Fetch quota entries from DEV_LOOP_QUOTA_FILE (if set) or local CLIs (magpie / agy)."""
    qfile = os.environ.get("DEV_LOOP_QUOTA_FILE", "").strip()
    if qfile:
        p = Path(qfile)
        if not p.is_file():
            return []
        raw = p.read_text(encoding="utf-8")
        ad = quota_mod.get_parser_adapter("magpie_json")
        if ad is not None:
            entries, err = ad.parse(raw, quota_mod.QuotaParseContext())
            if entries is not None and err is None:
                return entries
        try:
            obj = json.loads(raw)
            return obj if isinstance(obj, list) else []
        except json.JSONDecodeError:
            return []

    entries_out: list[Any] = []
    if shutil.which("magpie"):
        proc = subprocess.run(["magpie", "quota", "--json"], text=True, capture_output=True, timeout=25)
        if proc.returncode == 0 and proc.stdout.strip():
            ad = quota_mod.get_parser_adapter("magpie_json")
            if ad is not None:
                parsed, _ = ad.parse(proc.stdout, quota_mod.QuotaParseContext())
                if parsed:
                    entries_out.extend(parsed)
    if shutil.which("agy"):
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
    return entries_out


def select_eligible_families(
    roles: dict[str, Any],
    *,
    author_family: str,
    needed: int,
    circuit_broken: set[str],
    quota_entries: list[Any],
    already_selected: set[str] | None = None,
) -> tuple[list[str], dict[str, str]]:
    """Select up to `needed` cross-family reviewers respecting roles.json order and quota floors."""
    families = roles.get("families") or {}
    order_map = roles.get("review_order_by_author_family") or {}
    candidates = list(order_map.get(author_family) or [f for f in families if f != author_family])
    qpol = roles.get("quota_policy") or {}
    skip_set = set(circuit_broken) | set(already_selected or ())
    chosen: list[str] = []
    skipped: dict[str, str] = {}

    for fam in candidates:
        if fam == author_family or fam not in families:
            continue
        if fam in skip_set:
            skipped[fam] = "circuit_broken_or_used"
            continue
        ok, why = policy.eval_family_quota_ok(
            families[fam],
            quota_entries,
            qpol,
            parse_balance_fn=quota_mod.parse_balance,
        )
        if not ok:
            skipped[fam] = why
            continue
        chosen.append(fam)
        if len(chosen) >= needed:
            break
    return chosen, skipped


def _load_prompt_template(repo: Path, phase: str) -> str:
    fname = "plan-review.md" if phase == "plan" else "review.md"
    for base in (repo, Path(__file__).resolve().parent.parent.parent):
        cand = base / "prompts" / fname
        if cand.is_file():
            txt = cand.read_text(encoding="utf-8")
            # Only use repo template if it uses v5 placeholders (avoids v4 templates during S2 staging).
            if "{{non_goals_block}}" in txt and "{{max_findings}}" in txt:
                return txt
    return review.DEFAULT_PLAN_REVIEW_TEMPLATE if phase == "plan" else review.DEFAULT_CODE_REVIEW_TEMPLATE


def _spawn_supervisor(meta_path: Path, snap_dir: Path) -> int:
    scripts_dir = str(Path(__file__).resolve().parent.parent)
    env = dict(os.environ)
    prev_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{scripts_dir}:{prev_pp}" if prev_pp else scripts_dir
    proc = subprocess.Popen(
        [sys.executable, "-m", "devloop5.runner", "--supervise", str(meta_path)],
        cwd=str(snap_dir),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    return proc.pid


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


def _allow_strict_delta(
    repo: Path,
    slice_state: dict[str, Any],
    current_tree: str,
    roles: dict[str, Any],
) -> bool:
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
) -> dict[str, Any]:
    """Single-verb start-or-attach review runner. Releases WorktreeLock while waiting."""
    # Phase 1 (locked): inspect state, validate preconditions, launch or identify running slots.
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
            return {"status": "PAUSED_FOR_DECISION", "reason": "BRANCH_BUDGET_EXCEEDED", "error": b_err}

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

        rev = slice_state.setdefault("review", {})
        is_delta = False
        if rev.get("status") == "COMPLETED" and rev.get("phase") == phase:
            if phase == "code" and _allow_strict_delta(repo, slice_state, candidate_tree, roles):
                is_delta = True
            elif not force:
                return {
                    "status": "OK",
                    "review_status": "COMPLETED",
                    "cached": True,
                    "findings": rev.get("findings") or [],
                    "truncated_count": rev.get("truncated_count", 0),
                    "reviewers": rev.get("reviewers") or {},
                    "next": st.next_step(slice_state),
                }

        same_round = (
            rev.get("status") in ("RUNNING", "EXTERNAL_PENDING")
            and rev.get("phase") == phase
            and rev.get("tree_sha") == candidate_tree
            and rev.get("mode") == mode
        )

        if not same_round:
            round_tag = f"{phase}-delta" if is_delta else phase
            job_dir = store.slice_artifacts_dir(repo, str(slice_state["slice_id"])) / "jobs" / f"{round_tag}-{candidate_tree[:10]}"
            job_dir.mkdir(parents=True, exist_ok=True)
            snap_dir = job_dir / "snap"
            if snap_dir.exists():
                store.remove_snapshot_worktree(repo, snap_dir)
            store.create_snapshot_worktree(repo, candidate_tree, snap_dir, label=f"devloop5-review-{round_tag}")

            review_md = store.read_git_blob(repo, str(slice_state["base_sha"]), "REVIEW.md") or ""
            template = _load_prompt_template(repo, phase)
            prompt_text = review.build_review_prompt(
                template,
                slice_state,
                phase=phase,
                changed_files=changed_files,
                review_md=review_md,
            )
            prompt_path = job_dir / "prompt.md"
            store.atomic_write(prompt_path, prompt_text)

            author_family = str((slice_state.get("contract") or {}).get("author_family") or "gemini")
            circuit_broken = set(rev.get("circuit_broken") or [])
            quota_entries = fetch_quota_entries(roles)
            chosen, skipped_fams = select_eligible_families(
                roles,
                author_family=author_family,
                needed=needed,
                circuit_broken=circuit_broken,
                quota_entries=quota_entries,
            )
            if not chosen:
                store.remove_snapshot_worktree(repo, snap_dir)
                why = "; ".join(f"{k}: {v}" for k, v in sorted(skipped_fams.items())) or "no cross-family reviewers configured"
                if profile == "strict":
                    rev["status"] = "PAUSED_QUOTA"
                    rev["skipped_reason"] = why
                    slice_state["phase"] = "PAUSED_FOR_DECISION"
                    slice_state["pause_reason"] = "NO_ELIGIBLE_REVIEWER_FAMILY"
                    slice_state["pause_detail"] = {"skipped_families": skipped_fams, "error": why}
                    store.save_slice_state(repo, slice_state)
                    return {
                        "status": "PAUSED_FOR_DECISION",
                        "reason": "NO_ELIGIBLE_REVIEWER_FAMILY",
                        "skipped_families": skipped_fams,
                        "error": why,
                    }
                rev["status"] = "SKIPPED_QUOTA"
                rev["phase"] = phase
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
                    "next": st.next_step(slice_state),
                }

            slots: dict[str, dict[str, Any]] = {}
            families_cfg = roles.get("families") or {}
            timeout_s = int(os.environ.get("DEV_LOOP_REVIEW_TIMEOUT_S", str(DEFAULT_JOB_TIMEOUT_S)))
            retry_backoff_s = float(os.environ.get("DEV_LOOP_RETRY_BACKOFF_S", str(DEFAULT_RETRY_BACKOFF_S)))
            for idx, fam in enumerate(chosen, 1):
                slot_name = f"reviewer_{idx}"
                slot_dir = job_dir / slot_name
                slot_dir.mkdir(parents=True, exist_ok=True)
                reply_path = slot_dir / "reply.txt"
                out_path = slot_dir / "slot.out"
                err_path = slot_dir / "slot.err"
                status_path = slot_dir / "slot_status.json"
                meta_path = slot_dir / "meta.json"
                argv, out_mode, model, effort = build_cli_command(
                    fam,
                    families_cfg[fam],
                    strict=(profile == "strict"),
                    snap_dir=snap_dir,
                    job_dir=job_dir,
                    prompt_path=prompt_path,
                    reply_path=reply_path,
                )
                meta = {
                    "slot": slot_name,
                    "family": fam,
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
                }
                store.atomic_json(meta_path, meta)
                pid = _spawn_supervisor(meta_path, snap_dir) if mode == "cli" else None
                slots[slot_name] = {
                    "family": fam,
                    "model": model,
                    "effort": effort,
                    "status": "RUNNING" if mode == "cli" else "EXTERNAL_PENDING",
                    "pid": pid,
                    "meta_path": str(meta_path),
                    "prompt_path": str(prompt_path),
                    "reply_path": str(reply_path),
                    "status_path": str(status_path),
                    "elapsed_s": 0.0,
                    "error": "",
                }

            rev.update({
                "status": "RUNNING" if mode == "cli" else "EXTERNAL_PENDING",
                "phase": phase,
                "mode": mode,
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
            store.save_slice_state(repo, slice_state)

        # Snapshot descriptors needed outside the lock during bounded wait.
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
                        "snap_dir": snap_dir_str,
                        "prompt_path": info["prompt_path"],
                        "reply_path": info["reply_path"],
                    }
                    for s, info in sorted(watch_slots.items())
                ],
                "command": f"python3 scripts/loop5.py review --phase {phase} --mode external",
            }
    else:
        deadline = time.monotonic() + max(0, int(wait_s))
        while True:
            pending: list[str] = []
            for s, info in watch_slots.items():
                if info.get("status") not in ("RUNNING",):
                    continue
                sp = Path(info["status_path"])
                if sp.is_file():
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
                    "command": f"python3 scripts/loop5.py review --phase {phase}",
                }
            time.sleep(0.2)

    # Phase 3 (locked): collect finished slot statuses, handle 401/402 fallback, parse replies, cleanup snap.
    with store.WorktreeLock(repo):
        slice_state = store.load_slice_state(repo)
        if slice_state is None:
            raise store.StoreError("NO_ACTIVE_SLICE", "Active slice disappeared during review.")
        rev = slice_state["review"]
        slots = rev["reviewers"]
        circuit_broken = set(rev.get("circuit_broken") or [])
        author_family = str((slice_state.get("contract") or {}).get("author_family") or "gemini")
        profile = str(slice_state.get("effective_profile") or "standard")
        families_cfg = roles.get("families") or {}
        used_families = {info["family"] for info in slots.values()}
        fallback_spawned = False

        for slot_name, info in list(slots.items()):
            if info.get("status") in ("OK", "PARSE_ERROR", "TIMEOUT", "AUTH_ERROR", "FAILED"):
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
                # On AUTH_ERROR (401/402), try automatic fallback to next healthy family!
                if info["status"] == "AUTH_ERROR":
                    quota_entries = fetch_quota_entries(roles)
                    repl, _ = select_eligible_families(
                        roles,
                        author_family=author_family,
                        needed=1,
                        circuit_broken=circuit_broken,
                        quota_entries=quota_entries,
                        already_selected=used_families,
                    )
                    if repl:
                        new_fam = repl[0]
                        used_families.add(new_fam)
                        fb_slot = f"{slot_name}_fb"
                        fb_dir = Path(job_dir_str) / fb_slot
                        fb_dir.mkdir(parents=True, exist_ok=True)
                        fb_reply = fb_dir / "reply.txt"
                        fb_meta_path = fb_dir / "meta.json"
                        fb_status_path = fb_dir / "slot_status.json"
                        argv, out_mode, model, effort = build_cli_command(
                            new_fam,
                            families_cfg[new_fam],
                            strict=(profile == "strict"),
                            snap_dir=Path(snap_dir_str),
                            job_dir=Path(job_dir_str),
                            prompt_path=Path(prompt_path_str),
                            reply_path=fb_reply,
                        )
                        store.atomic_json(
                            fb_meta_path,
                            {
                                "slot": fb_slot,
                                "family": new_fam,
                                "model": model,
                                "effort": effort,
                                "argv": argv,
                                "output_mode": out_mode,
                                "snap_dir": snap_dir_str,
                                "job_dir": job_dir_str,
                                "prompt_path": prompt_path_str,
                                "reply_path": str(fb_reply),
                                "out_path": str(fb_dir / "slot.out"),
                                "err_path": str(fb_dir / "slot.err"),
                                "status_path": str(fb_status_path),
                                "timeout_s": int(os.environ.get("DEV_LOOP_REVIEW_TIMEOUT_S", str(DEFAULT_JOB_TIMEOUT_S))),
                                "retry_backoff_s": float(os.environ.get("DEV_LOOP_RETRY_BACKOFF_S", str(DEFAULT_RETRY_BACKOFF_S))),
                            },
                        )
                        pid = _spawn_supervisor(fb_meta_path, Path(snap_dir_str))
                        slots[fb_slot] = {
                            "family": new_fam,
                            "model": model,
                            "effort": effort,
                            "status": "RUNNING",
                            "pid": pid,
                            "meta_path": str(fb_meta_path),
                            "prompt_path": prompt_path_str,
                            "reply_path": str(fb_reply),
                            "status_path": str(fb_status_path),
                            "elapsed_s": 0.0,
                            "error": "",
                        }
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
            # All slots terminal: cleanup read-only snapshot worktree.
            if snap_dir_str:
                store.remove_snapshot_worktree(repo, Path(snap_dir_str))

            ok_slots = [s for s, info in slots.items() if info.get("status") == "OK"]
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

            if not ok_slots:
                if profile == "strict":
                    rev["status"] = "FAILED"
                    slice_state["phase"] = "PAUSED_FOR_DECISION"
                    slice_state["pause_reason"] = "ALL_REVIEWERS_FAILED"
                    slice_state["pause_detail"] = {s: info.get("error") for s, info in slots.items()}
                    store.save_slice_state(repo, slice_state)
                    return {
                        "status": "PAUSED_FOR_DECISION",
                        "reason": "ALL_REVIEWERS_FAILED",
                        "reviewers": slots,
                    }
                rev["status"] = "SKIPPED_QUOTA"
                rev["skipped_reason"] = "all reviewer slots failed or returned unparseable output"
                rev["findings"] = []
                slice_state["phase"] = "READY"
                store.save_slice_state(repo, slice_state)
                return {
                    "status": "OK",
                    "review_status": "SKIPPED_QUOTA",
                    "warning": "No reviewer produced a valid parsed reply; surfaced in Unverified Surface.",
                    "reviewers": {s: {"family": i["family"], "status": i["status"], "error": i["error"]} for s, i in slots.items()},
                    "next": st.next_step(slice_state),
                }

            findings, trunc = review.aggregate_review_findings(slots, profile)
            rev["status"] = "COMPLETED"
            rev["findings"] = findings
            rev["truncated_count"] = trunc
            slice_state["phase"] = "READY"
            store.save_slice_state(repo, slice_state)
            return {
                "status": "OK",
                "review_status": "COMPLETED",
                "phase": phase,
                "profile": profile,
                "findings": findings,
                "truncated_count": trunc,
                "reviewers": {
                    s: {
                        "family": i["family"],
                        "model": i["model"],
                        "status": i["status"],
                        "elapsed_s": i.get("elapsed_s", 0.0),
                        "error": i.get("error", ""),
                    }
                    for s, i in slots.items()
                },
                "next": st.next_step(slice_state),
            }

    # Lock released: attach immediately to the spawned fallback slot.
    return run_review(repo, roles, phase=phase, mode=mode, wait_s=wait_s, force=force)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--supervise":
        raise SystemExit(supervise_slot(Path(sys.argv[2])))
    raise SystemExit(2)
