#!/usr/bin/env python3
"""Dev-Loop v6 minimal deterministic CLI entrypoint.

Subcommands:
  Core loop:   start | status | verify | review | ship | decide | approve | finish
  v6 modules:  probe | boundary | dag | worktree | lessons
Runs under Python 3.9+ with stdlib only.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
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
_DELEGATED_MODULES = {
    "probe": "devloop.probe",
    "boundary": "devloop.boundary",
    "dag": "devloop.dag",
    "worktree": "devloop.worktree",
}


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


def _degrade_strict_on_secondary(roles: dict[str, Any]) -> bool:
    return bool((roles.get("review_policy") or {}).get("degrade_strict_on_secondary_failure", False))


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
    degrade = _degrade_strict_on_secondary(roles)
    cli = _cli_cmd()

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

    target_repo = repo
    wt_info: dict[str, Any] | None = None
    wt_mod: Any = None
    if getattr(args, "isolate", False):
        wt_mod = importlib.import_module("devloop.worktree")
        slug = (getattr(args, "slug", "") or "").strip() or contract["goal"][:40]
        wt_root_arg = getattr(args, "worktree_root", None)
        wt_info = wt_mod.provision_worktree(
            repo,
            slug,
            base_ref="HEAD",
            worktree_root=Path(wt_root_arg) if wt_root_arg else None,
        )
        target_repo = Path(wt_info["path"])

    def _rollback_isolated() -> None:
        if wt_info is not None and wt_mod is not None:
            wt_mod.cleanup_worktree(repo, target_repo, delete_branch=True, force=True)

    halt_payload: dict[str, Any] | None = None
    rollback_needed = False
    try:
        with store.WorktreeLock(target_repo):
            existing = store.load_slice_state(target_repo)
            if existing and existing.get("phase") not in ("DONE", "ABORTED"):
                return _emit(
                    {
                        "status": "HALT",
                        "reason": "SLICE_ALREADY_ACTIVE",
                        "slice_id": existing.get("slice_id"),
                        "phase": existing.get("phase"),
                        "hint": "Finish or abort the active slice via `finish` or `finish --abort` before starting a new one (or pass `--isolate`).",
                    },
                    rc=20,
                )
            branch = store.current_branch(target_repo)
            if branch in ("main", "master") and os.environ.get("DEV_LOOP_ALLOW_MAIN") != "1":
                return _emit(
                    {
                        "status": "HALT",
                        "reason": "MAIN_BRANCH_FORBIDDEN",
                        "branch": branch,
                        "hint": "Switch to a feature branch, or pass `--isolate` to provision an APFS CoW worktree.",
                    },
                    rc=20,
                )

            base_sha = store.git_out(target_repo, "rev-parse", "HEAD")
            base_manifest, _ = store.read_base_manifest(target_repo, base_sha)

            probe_state = {"effective_profile": eff_profile, "contract": {"acceptance": acc_items}}
            if acc_floor_err := st.check_acceptance_floor(probe_state, has_base_gates=bool(base_manifest.get("gate"))):
                rollback_needed = True
                halt_payload = {"status": "HALT", "reason": "ACCEPTANCE_REQUIRED_FOR_PROFILE", "error": acc_floor_err}
            else:
                ts = store.utc_now_iso()
                slice_id = _make_slice_id(branch, contract["goal"], ts)

                red_items = [a for a in acc_items if a["kind"] == "red"]
                red_baseline: list[dict[str, Any]] = []
                red_fp = ""
                if red_items:
                    _, cand_tree = store.compute_candidate_tree(target_repo)
                    entries = store.diff_name_status(target_repo, base_sha, cand_tree)
                    test_files, _ = verify_mod.compute_red_test_overlay(target_repo, cand_tree, entries)
                    if test_files:
                        red_ok, red_results, red_fp = verify_mod.run_red_baseline_check(target_repo, base_sha, red_items, cand_tree)
                        if not red_ok:
                            rollback_needed = True
                            halt_payload = {
                                "status": "HALT",
                                "reason": "ACCEPTANCE_NOT_RED_AT_BASE",
                                "red_baseline": red_results,
                            }
                        else:
                            red_baseline = red_results

                if halt_payload is None:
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
                    store.save_slice_state(target_repo, slice_state)
                    budget = store.update_branch_budget(target_repo, branch, slices_started=1)
                    v4_leftovers = store.detect_v4_state(target_repo)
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
                        "next": st.next_step(
                            slice_state,
                            cli_cmd=cli,
                            allow_primary_only_on_secondary_failure=degrade,
                        ),
                    }
                    if wt_info is not None:
                        out["worktree"] = str(target_repo)
                        out["isolated_worktree"] = wt_info
                    if v4_leftovers:
                        out["v4_state_notice"] = (
                            "Legacy v4 state detected (ignored by v5/v6). Archive or remove after migration: "
                            + ", ".join(v4_leftovers)
                        )
                    if not roles.get("families"):
                        out["roles_notice"] = "roles.json not found or empty; review commands will require roles.json."
                    return _emit(out, rc=0)
    except Exception:
        _rollback_isolated()
        raise

    if rollback_needed:
        _rollback_isolated()
    return _emit(halt_payload or {"status": "HALT", "reason": "START_FAILED"}, rc=20)


def cmd_status(repo: Path, args: argparse.Namespace) -> int:
    # Read-only, lock-free by design.
    roles = _load_roles()
    degrade = _degrade_strict_on_secondary(roles)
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
        delta_req = runner.check_strict_delta_required(repo, slice_state, str(verify_rec["tree_sha"]), roles)
    payload = review.render_status_handoff(
        slice_state,
        budget,
        cli_cmd=cli,
        strict_delta_required=delta_req,
        allow_primary_only_on_secondary_failure=degrade,
    )
    payload["status"] = "OK"
    return _emit(payload, rc=0)


def cmd_verify(repo: Path, args: argparse.Namespace) -> int:
    roles = _load_roles()
    degrade = _degrade_strict_on_secondary(roles)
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
        res["next"] = st.next_step(
            slice_state,
            cli_cmd=cli,
            strict_delta_required=delta_req,
            allow_primary_only_on_secondary_failure=degrade,
        )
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


def cmd_ship(repo: Path, args: argparse.Namespace) -> int:
    """Unified fast-path: 50ms static precheck -> detached speculative review || verify DAG -> collect on green."""
    roles = _load_roles()
    degrade = _degrade_strict_on_secondary(roles)
    cli = _cli_cmd()

    # Step 1 (locked, ~50ms): static precheck before spawning speculative review or Stage B commands.
    with store.WorktreeLock(repo):
        slice_state = store.load_slice_state(repo)
        if slice_state is None:
            return _emit({"status": "HALT", "reason": "NO_ACTIVE_SLICE"}, rc=20)
        pre = verify_mod.run_static_precheck(
            repo,
            slice_state,
            sensitive_globs=roles.get("sensitive_globs") or [],
        )
        store.save_slice_state(repo, slice_state)
        if pre["status"] != "OK":
            out = {k: v for k, v in pre.items() if k != "ok"}
            out["stage"] = "static_precheck"
            out["next"] = st.next_step(
                slice_state,
                cli_cmd=cli,
                allow_primary_only_on_secondary_failure=degrade,
            )
            return _emit(out, rc=20)
        pre_tree = str(pre.get("tree_sha") or "")

    # Step 2 (unlocked): immediately launch detached speculative review (wait_s=0) in parallel with Stage B verify.
    spec_rev_res = runner.run_review(
        repo,
        roles,
        phase="code",
        mode=args.mode,
        wait_s=0,
        force=bool(args.force),
        allow_speculative=True,
        cli_cmd=cli,
    )
    if spec_rev_res.get("status") == "PAUSED_FOR_DECISION":
        return _emit(
            {
                "status": "PAUSED_FOR_DECISION",
                "reason": spec_rev_res.get("reason"),
                "stage": "speculative_review",
                "review": spec_rev_res,
                "next": spec_rev_res.get("next"),
            },
            rc=20,
        )

    # Step 3 (locked): run Stage B parallel verify DAG while detached reviewer(s) inspect the snapshot.
    tree_changed = False
    with store.WorktreeLock(repo):
        slice_state = store.load_slice_state(repo)
        if slice_state is None:
            return _emit({"status": "HALT", "reason": "NO_ACTIVE_SLICE"}, rc=20)
        verify_res = verify_mod.run_verify(
            repo,
            slice_state,
            sensitive_globs=roles.get("sensitive_globs") or [],
            force=bool(args.force),
        )
        if not verify_res.get("cached"):
            store.update_branch_budget(repo, str(slice_state["branch"]), verify_runs=1)
        if verify_res.get("status") != "OK":
            cancelled = runner.cancel_review_if_stale(repo, slice_state, "")
            if cancelled and isinstance(slice_state.get("review"), dict):
                fail_tag = verify_res.get("reason") or verify_res.get("failed_stage") or "verify_failed"
                slice_state["review"]["skipped_reason"] = f"cancelled speculative review after verify failed ({fail_tag})"
            store.save_slice_state(repo, slice_state)
            return _emit(
                {
                    "status": verify_res["status"],
                    "reason": verify_res.get("reason"),
                    "failed_stage": verify_res.get("failed_stage"),
                    "stage": "verify",
                    "review_cancelled": cancelled,
                    "verify": verify_res,
                    "next": st.next_step(
                        slice_state,
                        cli_cmd=cli,
                        allow_primary_only_on_secondary_failure=degrade,
                    ),
                },
                rc=20,
            )
        verified_tree = str(verify_res.get("tree_sha") or "")
        if pre_tree and verified_tree and verified_tree != pre_tree:
            tree_changed = True
            runner.cancel_review_if_stale(repo, slice_state, verified_tree)
        store.save_slice_state(repo, slice_state)

    # Step 4 (unlocked): attach & collect speculative review findings on green (or launch on updated tree).
    if spec_rev_res.get("status") == "RUNNING" or tree_changed:
        final_rev_res = runner.run_review(
            repo,
            roles,
            phase="code",
            mode=args.mode,
            wait_s=int(args.wait),
            force=tree_changed,
            allow_speculative=False,
            cli_cmd=cli,
        )
    else:
        final_rev_res = spec_rev_res

    final_state = store.load_slice_state(repo)
    delta_req = False
    nxt = final_rev_res.get("next")
    if final_state is not None:
        if final_state.get("effective_profile") == "strict" and verified_tree:
            delta_req = runner.check_strict_delta_required(repo, final_state, verified_tree, roles)
        nxt = st.next_step(
            final_state,
            cli_cmd=cli,
            strict_delta_required=delta_req,
            allow_primary_only_on_secondary_failure=degrade,
        )
    overall_status = str(final_rev_res.get("status") or "OK")
    rc = 0 if overall_status in ("OK", "RUNNING", "EXTERNAL_PENDING") else 20
    return _emit(
        {
            "status": overall_status,
            "tree_sha": verified_tree,
            "effective_profile": verify_res.get("effective_profile"),
            "speculative": bool(
                spec_rev_res.get("speculative")
                or (final_rev_res.get("speculative") if isinstance(final_rev_res, dict) else False)
            ),
            "verify": verify_res,
            "review": final_rev_res,
            "next": nxt,
        },
        rc=rc,
    )


def cmd_decide(repo: Path, args: argparse.Namespace) -> int:
    roles = _load_roles()
    degrade = _degrade_strict_on_secondary(roles)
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
            return _emit(
                {
                    "status": "OK",
                    "recorded": rec,
                    "next": st.next_step(
                        slice_state,
                        cli_cmd=cli,
                        allow_primary_only_on_secondary_failure=degrade,
                    ),
                },
                rc=0,
            )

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
        return _emit(
            {
                "status": "OK",
                "recorded": rec,
                "next": st.next_step(
                    slice_state,
                    cli_cmd=cli,
                    allow_primary_only_on_secondary_failure=degrade,
                ),
            },
            rc=0,
        )


def cmd_approve(repo: Path, args: argparse.Namespace) -> int:
    roles = _load_roles()
    degrade = _degrade_strict_on_secondary(roles)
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
        return _emit(
            {
                "status": "OK",
                "approved": rec,
                "next": st.next_step(
                    slice_state,
                    cli_cmd=cli,
                    allow_primary_only_on_secondary_failure=degrade,
                ),
            },
            rc=0,
        )


def cmd_finish(repo: Path, args: argparse.Namespace) -> int:
    roles = _load_roles()
    degrade = _degrade_strict_on_secondary(roles)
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
            allow_primary_only_on_secondary_failure=degrade,
        )
        if not ok:
            return _emit(
                {
                    "status": "HALT",
                    "reason": reason,
                    **detail,
                    "next": st.next_step(
                        slice_state,
                        cli_cmd=cli,
                        strict_delta_required=delta_req,
                        allow_primary_only_on_secondary_failure=degrade,
                    ),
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


def cmd_lessons(repo: Path, args: argparse.Namespace) -> int:
    lessons_hook = importlib.import_module("lessons_hook")
    target_repo = Path(args.repo).expanduser().resolve() if args.repo else repo
    out_target = args.out
    if out_target == "auto":
        out_target = lessons_hook.default_runbook_path(target_repo)
    digest = lessons_hook.digest_lessons(
        args.inbox,
        target_repo,
        stats_path=args.stats,
        min_occurrences=int(args.min_count),
        out_path=out_target,
    )
    return _emit(digest, rc=0)


def _hoist_repo_flag(rest: list[str]) -> list[str]:
    """Allow `--repo <path>` after subcommand for modules whose parent parser owns `--repo`."""
    hoisted: list[str] = []
    kept: list[str] = []
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok == "--repo" and i + 1 < len(rest):
            hoisted.extend([tok, rest[i + 1]])
            i += 2
            continue
        if tok.startswith("--repo="):
            hoisted.append(tok)
            i += 1
            continue
        kept.append(tok)
        i += 1
    return hoisted + kept


def _dispatch_delegated(cmd_name: str, rest: list[str]) -> int:
    mod = importlib.import_module(_DELEGATED_MODULES[cmd_name])
    forwarded = _hoist_repo_flag(rest) if cmd_name in ("dag", "worktree") else list(rest)
    try:
        return int(mod.main(forwarded))
    except store.StoreError as exc:
        return _emit({"status": "HALT", "reason": exc.code, "error": exc.message, **exc.detail}, rc=20)
    except ValueError as exc:
        return _emit({"status": "HALT", "reason": "INVALID_ARGUMENT", "error": str(exc)}, rc=20)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="loop.py",
        description="Dev-Loop v6 deterministic multi-agent dev-loop engine.",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_start = sub.add_parser("start", help="Start a new slice contract in the current or isolated APFS CoW worktree.")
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
        help="Requested verification profile: spike|smoke|standard|strict (or plan|L0|L1|L2). Agents cannot self-select strict.",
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
    p_start.add_argument(
        "--isolate",
        action="store_true",
        help="Provision an isolated APFS CoW git worktree + feature branch before starting the slice.",
    )
    p_start.add_argument(
        "--slug",
        default="",
        help="Optional short slug for `--isolate` worktree/branch naming.",
    )
    p_start.add_argument(
        "--worktree-root",
        default=None,
        help="Optional root directory for `--isolate` worktree placement.",
    )

    sub.add_parser("status", help="Lock-free read-only slice status, branch budget, and handoff summary.")

    p_verify = sub.add_parser("verify", help="Run 50ms static pre-check, parallel verify DAG, Merkle covers cache, and acceptance.")
    p_verify.add_argument("--force", action="store_true", help="Re-run checks bypassing tree and Merkle subtree caches.")

    p_review = sub.add_parser("review", help="Launch or attach to 1-round detached blind review on read-only snapshot worktree.")
    p_review.add_argument("--phase", choices=("plan", "code"), default="code", help="Review phase.")
    p_review.add_argument("--mode", choices=("cli", "external"), default="cli", help="Execution mode.")
    p_review.add_argument("--wait", type=int, default=300, help="Bounded wait seconds before returning RUNNING.")
    p_review.add_argument("--force", action="store_true", help="Force optional review on smoke (L0) or re-run.")

    p_ship = sub.add_parser("ship", help="Fast-path: 50ms precheck -> speculative detached review in parallel with verify DAG.")
    p_ship.add_argument("--mode", choices=("cli", "external"), default="cli", help="Review execution mode.")
    p_ship.add_argument("--wait", type=int, default=300, help="Bounded wait seconds when collecting review findings.")
    p_ship.add_argument("--force", action="store_true", help="Force verify/review re-run bypassing caches.")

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

    p_probe = sub.add_parser("probe", help="Executable Tier B journey probe runner, warm pool, and L1/L2 visual oracle.")
    p_probe.add_argument("args", nargs=argparse.REMAINDER, help="Forwarded to `devloop.probe` (run|validate|diff|pool-status).")

    p_boundary = sub.add_parser("boundary", help="Tier 3 live boundary contract probes and VCR golden schema validator.")
    p_boundary.add_argument("args", nargs=argparse.REMAINDER, help="Forwarded to `devloop.boundary` (probe|check-mock|extract|diff).")

    p_dag = sub.add_parser("dag", help="Multi-slice DAG validator, wave planner, status tracker, and /swarm brief emitter.")
    p_dag.add_argument("args", nargs=argparse.REMAINDER, help="Forwarded to `devloop.dag` (validate|plan|briefs|init|status|update).")

    p_wt = sub.add_parser("worktree", help="Autonomous APFS CoW worktree pool (provision|cleanup|prune|preflight|list).")
    p_wt.add_argument("args", nargs=argparse.REMAINDER, help="Forwarded to `devloop.worktree`.")

    p_lessons = sub.add_parser("lessons", help="Closed-loop lessons inbox + stats.jsonl digest and Promotion Proposals.")
    p_lessons.add_argument("--inbox", default=None, help="Path to lessons.inbox.jsonl.")
    p_lessons.add_argument("--repo", default=None, help="Repository root override.")
    p_lessons.add_argument("--stats", default=None, help="Optional path to stats.jsonl.")
    p_lessons.add_argument("--out", default=None, help="Write compact runbook JSON (`auto` for off-tree path).")
    p_lessons.add_argument("--min-count", type=int, default=2, help="Min occurrences per Promotion Proposal (default: 2).")

    return ap


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] in _DELEGATED_MODULES:
        return _dispatch_delegated(raw_argv[0], raw_argv[1:])

    parser = build_parser()
    args = parser.parse_args(raw_argv)
    try:
        repo = store.resolve_repo_root(Path.cwd())
        dispatch = {
            "start": cmd_start,
            "status": cmd_status,
            "verify": cmd_verify,
            "review": cmd_review,
            "ship": cmd_ship,
            "decide": cmd_decide,
            "approve": cmd_approve,
            "finish": cmd_finish,
            "lessons": cmd_lessons,
        }
        return dispatch[args.cmd](repo, args)
    except store.StoreError as exc:
        return _emit({"status": "HALT", "reason": exc.code, "error": exc.message, **exc.detail}, rc=20)


if __name__ == "__main__":
    raise SystemExit(main())
