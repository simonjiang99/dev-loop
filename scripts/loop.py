#!/usr/bin/env python3
"""Dev-Loop v5.1 minimal CLI entrypoint.

7 subcommands: start | status | verify | review | decide | approve | finish.
Runs under Python 3.9+ with stdlib only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shlex
import sys
from pathlib import Path
from typing import Any

_SCRIPTS_DIR = Path(__file__).resolve().parent
_REPO_DEFAULT = _SCRIPTS_DIR.parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from devloop import policy, review, runner, state as st, store, verify as verify_mod

REVIEW_PLACEHOLDERS = review.REVIEW_PLACEHOLDERS
_KNOWN_AUTHOR_FAMILIES = frozenset({"gemini", "claude", "gpt", "other"})


def _cli_cmd() -> str:
    return f"python3 {shlex.quote(str(Path(__file__).resolve()))}"


def _load_roles() -> dict[str, Any]:
    """Load roles.json strictly from DEV_LOOP_ROLES_FILE or the engine install directory (never target repo)."""
    override = os.environ.get("DEV_LOOP_ROLES_FILE", "").strip()
    candidates = [Path(override)] if override else [_REPO_DEFAULT / "roles.json"]
    for p in candidates:
        if p.is_file():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except (OSError, json.JSONDecodeError):
                continue
    return {"families": {}, "review_order_by_author_family": {}, "sensitive_globs": []}


def _detect_author_family(explicit: str, roles: dict[str, Any]) -> tuple[str | None, str | None]:
    """Resolve author family from explicit flag, env override, or host env vars (never silently default)."""
    allowed = set(roles.get("families") or {}) | set(_KNOWN_AUTHOR_FAMILIES)
    raw = (explicit or os.environ.get("DEV_LOOP_AUTHOR_FAMILY") or "").strip().lower()
    if not raw:
        env = os.environ
        if env.get("CLAUDECODE") or env.get("CLAUDE_CODE_ENTRYPOINT"):
            raw = "claude"
        elif env.get("CODEX_THREAD_ID") or env.get("CODEX_SANDBOX"):
            raw = "gpt"
        elif any(k.startswith(("ANTIGRAVITY_", "AGY_")) for k in env):
            raw = "gemini"
    if not raw:
        return None, f"Cannot infer author family from host environment; pass --author-family ({'|'.join(sorted(allowed))})."
    if raw not in allowed:
        return None, f"Unsupported --author-family {raw!r}; expected one of: {', '.join(sorted(allowed))}."
    return raw, None


def _emit(payload: dict[str, Any], rc: int = 0) -> int:
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    return rc


def _make_slice_id(branch: str, goal: str, ts: str) -> str:
    raw = f"{branch}|{goal}|{ts}|{os.getpid()}".encode("utf-8")
    return f"sl-{ts.replace(':', '').replace('-', '')[:15]}-{hashlib.sha256(raw).hexdigest()[:6]}"


def _collect_all_reviewer_stats(slice_state: dict[str, Any], branch: str) -> list[dict[str, Any]]:
    """Build per-reviewer stats rows across all archived and active rounds."""
    disps = slice_state.get("dispositions") or {}
    rounds: list[dict[str, Any]] = list(slice_state.get("review_history") or [])
    for key in ("plan_review", "review"):
        cur = slice_state.get(key)
        if isinstance(cur, dict) and cur.get("reviewers"):
            rounds.append(cur)
    rows: list[dict[str, Any]] = []
    seen_round_slots: set[tuple[Any, str, str]] = set()
    for rec in rounds:
        rnum = rec.get("round", 0)
        rphase = str(rec.get("phase") or "code")
        rec_findings = list(rec.get("findings") or [])
        for slot, rinfo in sorted((rec.get("reviewers") or {}).items()):
            key_sig = (rnum, rphase, slot)
            if key_sig in seen_round_slots:
                continue
            seen_round_slots.add(key_sig)
            slot_f = [f for f in rec_findings if f.get("reviewer") == slot]
            adopted_n = sum(1 for f in slot_f if (disps.get(str(f.get("id"))) or {}).get("action") == "adopt")
            rows.append({
                "ts": store.utc_now_iso(),
                "schema_version": 5,
                "row": "reviewer",
                "slice_id": slice_state["slice_id"],
                "branch": branch,
                "round": rnum,
                "phase": rphase,
                "slot": slot,
                "family": rinfo.get("family"),
                "model": rinfo.get("model"),
                "same_family_blind": bool(rinfo.get("same_family_blind")),
                "status": rinfo.get("status"),
                "jobs": 1,
                "raised": len(slot_f),
                "fixed": adopted_n,
                "deferred_or_rejected": len(slot_f) - adopted_n,
                "elapsed_s": float(rinfo.get("elapsed_s", 0.0)),
            })
    return rows


def cmd_start(repo: Path, args: argparse.Namespace) -> int:
    roles = _load_roles()
    cli = _cli_cmd()
    with store.WorktreeLock(repo):
        existing = store.load_slice_state(repo)
        if existing and existing.get("phase") not in ("DONE", "ABORTED"):
            return _emit(
                {
                    "status": "HALT",
                    "reason": "SLICE_ALREADY_ACTIVE",
                    "slice_id": existing.get("slice_id"),
                    "phase": existing.get("phase"),
                    "hint": "Finish or abort the active slice via `finish` or `finish --abort` before starting a new one.",
                },
                rc=20,
            )
        branch = store.current_branch(repo)
        if branch in ("main", "master") and os.environ.get("DEV_LOOP_ALLOW_MAIN") != "1":
            return _emit(
                {
                    "status": "HALT",
                    "reason": "MAIN_BRANCH_FORBIDDEN",
                    "branch": branch,
                    "hint": "Switch to a feature branch or worktree before running `start` (never develop directly on main/master).",
                },
                rc=20,
            )

        author_family, af_err = _detect_author_family(args.author_family or "", roles)
        if af_err or not author_family:
            return _emit({"status": "HALT", "reason": "AUTHOR_FAMILY_REQUIRED", "error": af_err}, rc=20)

        contract = policy.parse_contract_goal(args.goal, args.non_goal or [], args.mechanism or "")
        acc_items, acc_errs = policy.parse_acceptance_specs(args.accept or [])
        if acc_errs:
            return _emit({"status": "HALT", "reason": "INVALID_ACCEPTANCE", "errors": acc_errs}, rc=20)
        try:
            eff_profile, prof_notes = st.initial_profile(
                args.profile,
                user_requested_strict=bool(args.user_requested_strict),
            )
            req_profile = st.normalize_profile(args.profile)
        except ValueError as exc:
            return _emit({"status": "HALT", "reason": "INVALID_PROFILE", "error": str(exc)}, rc=20)

        base_sha = store.git_out(repo, "rev-parse", "HEAD")
        base_manifest, _ = store.read_base_manifest(repo, base_sha)

        probe_state = {"effective_profile": eff_profile, "contract": {"acceptance": acc_items}}
        if acc_floor_err := st.check_acceptance_floor(probe_state, has_base_gates=bool(base_manifest.get("gate"))):
            return _emit({"status": "HALT", "reason": "ACCEPTANCE_REQUIRED_FOR_PROFILE", "error": acc_floor_err}, rc=20)

        ts = store.utc_now_iso()
        slice_id = _make_slice_id(branch, contract["goal"], ts)

        red_items = [a for a in acc_items if a["kind"] == "red"]
        red_baseline: list[dict[str, Any]] = []
        red_fp = ""
        if red_items:
            _, cand_tree = store.compute_candidate_tree(repo)
            entries = store.diff_name_status(repo, base_sha, cand_tree)
            test_files, _ = verify_mod.compute_red_test_overlay(repo, cand_tree, entries)
            if test_files:
                red_ok, red_results, red_fp = verify_mod.run_red_baseline_check(repo, base_sha, red_items, cand_tree)
                if not red_ok:
                    return _emit(
                        {
                            "status": "HALT",
                            "reason": "ACCEPTANCE_NOT_RED_AT_BASE",
                            "red_baseline": red_results,
                        },
                        rc=20,
                    )
                red_baseline = red_results

        slice_state = st.new_slice_state(
            slice_id=slice_id,
            branch=branch,
            base_sha=base_sha,
            goal=contract["goal"],
            mechanism=contract["mechanism"],
            non_goals=contract["non_goals"],
            acceptance=acc_items,
            requested_profile=req_profile,
            effective_profile=eff_profile,
            user_requested_strict=bool(args.user_requested_strict),
            author_family=author_family,
            created_at=ts,
            profile_notes=prof_notes,
            red_baseline=red_baseline,
            red_baseline_fingerprint=red_fp,
        )
        store.save_slice_state(repo, slice_state)
        budget = store.update_branch_budget(repo, branch, slices_started=1)
        v4_leftovers = store.detect_v4_state(repo)
        out: dict[str, Any] = {
            "status": "OK",
            "slice_id": slice_id,
            "branch": branch,
            "base_sha": base_sha,
            "author_family": author_family,
            "effective_profile": eff_profile,
            "profile_notes": prof_notes,
            "contract": slice_state["contract"],
            "branch_budget": budget,
            "next": st.next_step(slice_state, cli_cmd=cli),
        }
        if v4_leftovers:
            out["v4_state_notice"] = (
                "Legacy v4 state detected (ignored by v5). Archive or remove after migration: "
                + ", ".join(v4_leftovers)
            )
        if not roles.get("families"):
            out["roles_notice"] = "roles.json not found or empty; review commands will require roles.json."
        return _emit(out, rc=0)


def cmd_status(repo: Path, args: argparse.Namespace) -> int:
    # Read-only, lock-free by design.
    cli = _cli_cmd()
    slice_state = store.load_slice_state(repo)
    branch = store.current_branch(repo)
    budget = store.load_branch_budget(repo, branch)
    if slice_state is None:
        out: dict[str, Any] = {
            "status": "IDLE",
            "branch": branch,
            "branch_budget": budget,
            "next": {
                "action": "START",
                "command": f'{cli} start --goal "Goal: ..."',
                "summary": "No active slice in this worktree.",
            },
        }
        if v4 := store.detect_v4_state(repo):
            out["v4_state_notice"] = "Legacy v4 state detected: " + ", ".join(v4)
        return _emit(out, rc=0)
    delta_req = False
    verify_rec = slice_state.get("verify") or {}
    if slice_state.get("effective_profile") == "strict" and verify_rec.get("passed") and verify_rec.get("tree_sha"):
        roles = _load_roles()
        delta_req = runner.check_strict_delta_required(repo, slice_state, str(verify_rec["tree_sha"]), roles)
    payload = review.render_status_handoff(slice_state, budget, cli_cmd=cli, strict_delta_required=delta_req)
    payload["status"] = "OK"
    return _emit(payload, rc=0)


def cmd_verify(repo: Path, args: argparse.Namespace) -> int:
    roles = _load_roles()
    cli = _cli_cmd()
    with store.WorktreeLock(repo):
        slice_state = store.load_slice_state(repo)
        if slice_state is None:
            return _emit({"status": "HALT", "reason": "NO_ACTIVE_SLICE"}, rc=20)
        res = verify_mod.run_verify(
            repo,
            slice_state,
            sensitive_globs=roles.get("sensitive_globs") or [],
            force=bool(args.force),
        )
        store.save_slice_state(repo, slice_state)
        if not res.get("cached"):
            store.update_branch_budget(repo, str(slice_state["branch"]), verify_runs=1)
        delta_req = False
        if res.get("status") == "OK" and slice_state.get("effective_profile") == "strict":
            delta_req = runner.check_strict_delta_required(repo, slice_state, str(res.get("tree_sha") or ""), roles)
        res["next"] = st.next_step(slice_state, cli_cmd=cli, strict_delta_required=delta_req)
        rc = 0 if res["status"] == "OK" else 20
        return _emit(res, rc=rc)


def cmd_review(repo: Path, args: argparse.Namespace) -> int:
    roles = _load_roles()
    cli = _cli_cmd()
    res = runner.run_review(
        repo,
        roles,
        phase=args.phase,
        mode=args.mode,
        wait_s=int(args.wait),
        force=bool(args.force),
        cli_cmd=cli,
    )
    rc = 0 if res.get("status") in ("OK", "RUNNING", "EXTERNAL_PENDING") else 20
    return _emit(res, rc=rc)


def cmd_decide(repo: Path, args: argparse.Namespace) -> int:
    cli = _cli_cmd()
    with store.WorktreeLock(repo):
        slice_state = store.load_slice_state(repo)
        if slice_state is None:
            return _emit({"status": "HALT", "reason": "NO_ACTIVE_SLICE"}, rc=20)
        if args.deleted_test:
            target = policy.norm_path(args.deleted_test)
            note = str(args.note or "").strip()
            if not note:
                return _emit({"status": "HALT", "reason": "NOTE_REQUIRED", "hint": "Pass --note explaining why the existing test was deleted."}, rc=20)
            valid_deleted = list(((slice_state.get("verify") or {}).get("examiner_changes") or {}).get("deleted_tests") or [])
            if valid_deleted and target not in valid_deleted:
                return _emit(
                    {
                        "status": "HALT",
                        "reason": "UNKNOWN_DELETED_TEST",
                        "target": target,
                        "valid_paths": valid_deleted,
                    },
                    rc=20,
                )
            slice_state.setdefault("deleted_test_reasons", {})[target] = note
            rec = {
                "ts": store.utc_now_iso(),
                "slice_id": slice_state["slice_id"],
                "kind": "deleted_test",
                "target": target,
                "note": note,
            }
            store.append_decision_record(repo, str(slice_state["slice_id"]), rec)
            store.save_slice_state(repo, slice_state)
            return _emit({"status": "OK", "recorded": rec, "next": st.next_step(slice_state, cli_cmd=cli)}, rc=0)

        if not args.finding:
            return _emit({"status": "HALT", "reason": "MISSING_TARGET", "hint": "Specify --finding <id> or --deleted-test <path>."}, rc=20)
        err = policy.validate_disposition(args.action or "", args.reason, args.note)
        if err:
            return _emit({"status": "HALT", "reason": "INVALID_DISPOSITION", "error": err}, rc=20)
        fid = str(args.finding).strip()
        known_ids = [str(f.get("id") or "") for f in st.all_findings(slice_state)]
        if fid not in known_ids:
            return _emit(
                {
                    "status": "HALT",
                    "reason": "UNKNOWN_FINDING",
                    "finding": fid,
                    "valid_ids": known_ids,
                },
                rc=20,
            )
        rec = {
            "ts": store.utc_now_iso(),
            "slice_id": slice_state["slice_id"],
            "kind": "finding",
            "finding_id": fid,
            "action": args.action,
            "reason": args.reason,
            "note": str(args.note or "").strip(),
        }
        slice_state.setdefault("dispositions", {})[fid] = rec
        store.append_decision_record(repo, str(slice_state["slice_id"]), rec)
        store.save_slice_state(repo, slice_state)
        return _emit({"status": "OK", "recorded": rec, "next": st.next_step(slice_state, cli_cmd=cli)}, rc=0)


def cmd_approve(repo: Path, args: argparse.Namespace) -> int:
    cli = _cli_cmd()
    with store.WorktreeLock(repo):
        slice_state = store.load_slice_state(repo)
        if slice_state is None:
            return _emit({"status": "HALT", "reason": "NO_ACTIVE_SLICE"}, rc=20)
        user_said = str(args.user_said or "").strip()
        if not user_said:
            return _emit({"status": "HALT", "reason": "USER_SAID_REQUIRED", "hint": "Pass --user-said quoting the human approval."}, rc=20)
        target = policy.norm_path(args.target) if args.kind == "protect" else str(args.target or "").strip()
        rec = {
            "ts": store.utc_now_iso(),
            "slice_id": slice_state["slice_id"],
            "kind": args.kind,
            "target": target,
            "user_said": user_said,
        }
        slice_state.setdefault("approvals", []).append(rec)
        if args.kind == "review":
            rev = slice_state.get("review") or {}
            if rev.get("status") in ("PAUSED_QUOTA", "FAILED", "INSUFFICIENT"):
                if not st.ok_reviewer_families(rev):
                    rev["status"] = "SKIPPED_QUOTA"
                    rev["skipped_reason"] = f"human waived strict review ({target}): {user_said}"
        if slice_state.get("phase") == "PAUSED_FOR_DECISION":
            verify_ok = bool((slice_state.get("verify") or {}).get("passed"))
            slice_state["phase"] = "VERIFIED" if verify_ok else "INIT"
            slice_state["pause_reason"] = None
            slice_state["pause_detail"] = None
        store.append_decision_record(repo, str(slice_state["slice_id"]), rec)
        store.save_slice_state(repo, slice_state)
        return _emit({"status": "OK", "approved": rec, "next": st.next_step(slice_state, cli_cmd=cli)}, rc=0)


def cmd_finish(repo: Path, args: argparse.Namespace) -> int:
    roles = _load_roles()
    cli = _cli_cmd()
    with store.WorktreeLock(repo):
        slice_state = store.load_slice_state(repo)
        if slice_state is None:
            return _emit({"status": "HALT", "reason": "NO_ACTIVE_SLICE"}, rc=20)
        branch = str(slice_state["branch"])
        if args.abort:
            runner.cleanup_active_review(repo, slice_state)
            slice_state["phase"] = "ABORTED"
            arch = store.archive_slice_state(repo, slice_state)
            abort_rows: list[dict[str, Any]] = [{
                "ts": store.utc_now_iso(),
                "schema_version": 5,
                "row": "slice",
                "slice_id": slice_state["slice_id"],
                "branch": branch,
                "profile": slice_state.get("effective_profile"),
                "terminal_state": "ABORTED",
                "verify_runs": int((slice_state.get("cost") or {}).get("verify_runs", 0)),
                "review_jobs": int((slice_state.get("cost") or {}).get("review_jobs", 0)),
                "reviewer_seconds": float((slice_state.get("cost") or {}).get("reviewer_seconds", 0.0)),
            }]
            abort_rows.extend(_collect_all_reviewer_stats(slice_state, branch))
            store.append_stats_rows(repo, abort_rows)
            return _emit({"status": "OK", "phase": "ABORTED", "archived": str(arch)}, rc=0)

        cur_branch = store.current_branch(repo)
        _, current_tree = store.compute_candidate_tree(repo)
        base_manifest, manifest_hash = store.read_base_manifest(repo, str(slice_state["base_sha"]))
        delta_req = runner.check_strict_delta_required(repo, slice_state, current_tree, roles)
        ok, reason, detail = st.can_finish(
            slice_state,
            current_tree=current_tree,
            manifest_hash=manifest_hash,
            current_branch=cur_branch,
            has_base_gates=bool(base_manifest.get("gate")),
            strict_delta_required=delta_req,
            require_review=True,
        )
        if not ok:
            return _emit(
                {
                    "status": "HALT",
                    "reason": reason,
                    **detail,
                    "next": st.next_step(slice_state, cli_cmd=cli, strict_delta_required=delta_req),
                },
                rc=20,
            )

        commit_msg = (args.message or "").strip() or f"dev-loop: {str((slice_state.get('contract') or {}).get('goal') or slice_state['slice_id']).splitlines()[0][:72]}"
        commit_sha, adopted_existing = store.idempotent_commit(repo, current_tree, commit_msg)
        slice_state["commit_sha"] = commit_sha
        slice_state["phase"] = "DONE"
        if not slice_state.get("budget_counted_done"):
            budget = store.update_branch_budget(repo, branch, slices_completed=1)
            slice_state["budget_counted_done"] = True
            store.save_slice_state(repo, slice_state)
        else:
            budget = store.load_branch_budget(repo, branch)
        report_md = review.render_final_report(slice_state, budget, commit_sha=commit_sha, roles=roles)
        report_path = store.slice_artifacts_dir(repo, str(slice_state["slice_id"])) / "report.md"
        store.atomic_write(report_path, report_md)
        arch = store.archive_slice_state(repo, slice_state)
        stats_rows: list[dict[str, Any]] = [{
            "ts": store.utc_now_iso(),
            "schema_version": 5,
            "row": "slice",
            "slice_id": slice_state["slice_id"],
            "branch": branch,
            "profile": slice_state.get("effective_profile"),
            "terminal_state": "DONE",
            "commit_sha": commit_sha,
            "verify_runs": int((slice_state.get("cost") or {}).get("verify_runs", 0)),
            "review_jobs": int((slice_state.get("cost") or {}).get("review_jobs", 0)),
            "reviewer_seconds": float((slice_state.get("cost") or {}).get("reviewer_seconds", 0.0)),
            "findings_total": len(st.all_findings(slice_state, phase="code")),
        }]
        stats_rows.extend(_collect_all_reviewer_stats(slice_state, branch))
        store.append_stats_rows(repo, stats_rows)
        return _emit(
            {
                "status": "OK",
                "phase": "DONE",
                "slice_id": slice_state["slice_id"],
                "commit_sha": commit_sha,
                "adopted_existing_commit": adopted_existing,
                "report_path": str(report_path),
                "archived": str(arch),
                "report": report_md,
            },
            rc=0,
        )


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="loop.py",
        description="Dev-Loop v5.1 minimal deterministic dev-loop engine.",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_start = sub.add_parser("start", help="Start a new slice contract in the current worktree.")
    p_start.add_argument(
        "--goal",
        required=True,
        help="Slice contract text (supports `Goal:`, `Mechanism:`, `Non-goal:` clauses).",
    )
    p_start.add_argument("--mechanism", default="", help="Chosen technical mechanism for the slice.")
    p_start.add_argument("--non-goal", action="append", default=[], help="Explicit Non-goal bound (repeatable).")
    p_start.add_argument(
        "--accept",
        action="append",
        default=[],
        help="Acceptance command (`pass: <cmd>`, `red: <cmd>`, or `show: <cmd>`; repeatable).",
    )
    p_start.add_argument(
        "--profile",
        default="standard",
        help="Requested verification profile: smoke|standard|strict (or L0|L1|L2). Agents cannot self-select strict.",
    )
    p_start.add_argument(
        "--user-requested-strict",
        action="store_true",
        help="Set only when the human explicitly requested strict (L2) review.",
    )
    p_start.add_argument(
        "--author-family",
        default="",
        help="Author model family (auto-detected from host env when available; pass explicitly if needed).",
    )

    sub.add_parser("status", help="Lock-free read-only slice status, branch budget, and handoff summary.")

    p_verify = sub.add_parser("verify", help="Run 50ms static pre-check, base manifest gates, and acceptance checks.")
    p_verify.add_argument("--force", action="store_true", help="Re-run checks even if candidate tree matches cached credential.")

    p_review = sub.add_parser("review", help="Launch or attach to 1-round detached blind review on read-only snapshot worktree.")
    p_review.add_argument("--phase", choices=("plan", "code"), default="code", help="Review phase.")
    p_review.add_argument("--mode", choices=("cli", "external"), default="cli", help="Execution mode.")
    p_review.add_argument("--wait", type=int, default=300, help="Bounded wait seconds before returning RUNNING.")
    p_review.add_argument("--force", action="store_true", help="Force optional review on smoke (L0) or re-run.")

    p_decide = sub.add_parser("decide", help="Record structured disposition for a review finding or deleted test.")
    p_decide.add_argument("--finding", default="", help="Finding ID (e.g. F1).")
    p_decide.add_argument("--action", choices=("adopt", "defer", "reject"), default="defer", help="Disposition action.")
    p_decide.add_argument(
        "--reason",
        choices=("false_positive", "out_of_scope", "disproportionate", "wont_fix"),
        default=None,
        help="Structured reject reason (required when --action reject).",
    )
    p_decide.add_argument("--note", default="", help="One-line explanation.")
    p_decide.add_argument("--deleted-test", default="", help="Repo-relative path of a deleted existing test file.")

    p_approve = sub.add_parser(
        "approve",
        help="Record explicit human approval for a Tier 2 gate (protect / strict_blocker / budget / review / suppression).",
    )
    p_approve.add_argument(
        "--kind",
        required=True,
        choices=("protect", "strict_blocker", "budget", "review", "suppression"),
        help="Approval category.",
    )
    p_approve.add_argument("--target", required=True, help="Protected path, finding ID, waiver tag, or file:token.")
    p_approve.add_argument("--user-said", required=True, help="Human's explicit approval quote.")

    p_finish = sub.add_parser("finish", help="Render final 6-section honest report and commit idempotently (or --abort).")
    p_finish.add_argument("--message", default="", help="Commit message override.")
    p_finish.add_argument("--abort", action="store_true", help="Abort and archive the active slice without committing.")

    return ap


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        repo = store.resolve_repo_root(Path.cwd())
        dispatch = {
            "start": cmd_start,
            "status": cmd_status,
            "verify": cmd_verify,
            "review": cmd_review,
            "decide": cmd_decide,
            "approve": cmd_approve,
            "finish": cmd_finish,
        }
        return dispatch[args.cmd](repo, args)
    except store.StoreError as exc:
        return _emit({"status": "HALT", "reason": exc.code, "error": exc.message, **exc.detail}, rc=20)


if __name__ == "__main__":
    raise SystemExit(main())
