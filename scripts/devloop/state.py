"""Pure v6 slice state machine, profile boundaries, risk tiers, and invariants.

Deterministic and side-effect free: stdlib only, zero file/subprocess/clock I/O.
"""

from __future__ import annotations

from typing import Any, Iterable

from . import policy

SCHEMA_VERSION = 5

PROFILES = ("spike", "smoke", "standard", "strict")
PROFILE_RANK = {"spike": 0, "smoke": 0, "standard": 1, "strict": 2}
PROFILE_ALIASES = {
    "spike": "spike",
    "plan": "spike",
    "l0": "smoke",
    "smoke": "smoke",
    "l1": "standard",
    "standard": "standard",
    "normal": "standard",
    "l2": "strict",
    "strict": "strict",
    "high": "strict",
}
PROFILE_K = {"spike": 5, "smoke": 3, "standard": 5, "strict": 8}
PROFILE_REVIEWERS = {"spike": 1, "smoke": 0, "standard": 1, "strict": 2}
PROFILE_PLAN_REVIEWERS = {"spike": 1, "smoke": 0, "standard": 0, "strict": 1}

_SPIKE_DOC_EXTS = frozenset({
    ".md", ".mdx", ".txt", ".rst", ".adoc", ".org",
    ".mmd", ".mermaid", ".puml", ".dot",
    ".svg", ".png", ".jpg", ".jpeg", ".webp", ".pdf",
})
_IN_FLIGHT_REVIEWER_STATUSES = frozenset({"RUNNING", "EXTERNAL_PENDING"})

_GREEN_PAUSE_REASONS = frozenset({
    "MONOTONIC_MANIFEST_ENHANCEMENT",
    "MONOTONIC_MANIFEST_AUTO_APPROVED",
    "SECONDARY_REVIEWER_DEGRADED",
    "PARTIAL_QUORUM_DEGRADED",
    "BOUNDARY_ENV_UNAVAILABLE",
    "UNCONFIGURED_BOUNDARY_WARN",
    "SKIPPED_QUOTA",
    "SKIPPED_SMOKE",
    "SKIPPED_PROFILE",
    "VERIFY_REQUIRED",
    "VERIFY_STALE",
    "REVIEW_REQUIRED",
    "REVIEW_PROFILE_UPGRADED",
    "STRICT_DELTA_REVIEW_REQUIRED",
    "DELETED_TEST_REASON_REQUIRED",
    "CHECKS_FAILED",
    "VERIFY_MUTATED_TREE",
    "ACCEPTANCE_NOT_RED_AT_BASE",
    "ACCEPTANCE_REQUIRED_FOR_PROFILE",
})
_YELLOW_PAUSE_REASONS = frozenset({
    "BRANCH_BUDGET_EXCEEDED",
    "INSUFFICIENT_STRICT_REVIEWERS",
    "NO_ELIGIBLE_REVIEWER_FAMILY",
    "ALL_REVIEWERS_FAILED",
    "WORKTREE_LOCKED",
    "SLICE_ALREADY_ACTIVE",
    "BRANCH_MISMATCH",
    "SLICE_ALREADY_CLOSED",
    "NO_ACTIVE_SLICE",
    "AUTHOR_FAMILY_REQUIRED",
    "INVALID_ACCEPTANCE",
    "INVALID_PROFILE",
    "INVALID_DISPOSITION",
    "UNKNOWN_FINDING",
    "UNKNOWN_DELETED_TEST",
    "MISSING_TARGET",
    "NOTE_REQUIRED",
    "USER_SAID_REQUIRED",
    "BOUNDARY_DRIFT_WARN",
    "VLM_REVIEW_NEEDED",
})
_RED_PAUSE_REASONS = frozenset({
    "PROTECT_APPROVAL_REQUIRED",
    "STRICT_BLOCKER_DECISION_REQUIRED",
    "SUPPRESSION_APPROVAL_REQUIRED",
    "UNAUTHORIZED_SUPPRESSIONS",
    "MAIN_BRANCH_FORBIDDEN",
    "INVALID_BASE_MANIFEST",
    "MANIFEST_WEAKENED",
    "PROTECTED_PATH_MODIFIED",
    "DESTRUCTIVE_ACTION_REQUIRED",
    "SECRET_EXPOSURE_DETECTED",
})


def risk_tier_for_pause(reason: str) -> str:
    """Map a pause/halt reason to Risk-Budget Autonomy tier: 'green' | 'yellow' | 'red'.

    Unknown or empty pause reasons fail closed to 'red'.
    """
    key = str(reason or "").strip().upper()
    if not key:
        return "red"
    if key in _RED_PAUSE_REASONS:
        return "red"
    if key in _GREEN_PAUSE_REASONS:
        return "green"
    if key in _YELLOW_PAUSE_REASONS:
        return "yellow"
    return "red"


def normalize_profile(raw: str | None) -> str:
    if not raw or not str(raw).strip():
        return "standard"
    key = str(raw).strip().lower()
    if key not in PROFILE_ALIASES:
        raise ValueError(f"Unsupported profile {raw!r}; expected spike|smoke|standard|strict (or plan|L0|L1|L2)")
    return PROFILE_ALIASES[key]


def initial_profile(requested: str | None, *, user_requested_strict: bool = False) -> tuple[str, list[str]]:
    """Resolve kickoff profile. Agents cannot self-select strict (L2) without explicit user request."""
    norm = normalize_profile(requested)
    notes: list[str] = []
    if norm == "strict" and not user_requested_strict:
        notes.append("Agents cannot self-select strict (L2); clamped to standard (L1) unless mechanical floor triggers or user requests strict.")
        return "standard", notes
    return norm, notes


def compute_effective_profile(
    requested: str,
    *,
    user_requested_strict: bool,
    status_entries: Iterable[tuple[str, str]],
    manifest_protect: Iterable[str],
    sensitive_globs: Iterable[str],
    extra_config_globs: Iterable[str] = (),
    manifest_monotonic_auto_approved: bool = False,
) -> tuple[str, list[str]]:
    """Compute mechanical effective profile from actual diff status entries [(code, path)].

    Rules:
    - Any touch of manifest.protect, .devloop/manifest.json (unless monotonic auto-approved), or sensitive_globs -> strict (L2).
    - Explicit user_requested_strict -> strict (L2).
    - spike (plan/doc/research) eligibility: diff ONLY touches doc/plan/diagram files (no code,
      tests, or harness configs). Otherwise auto-elevate to standard (L1).
    - smoke (L0) eligibility: diff ONLY adds new files ('A') or modifies '*.md', AND no file
      hits examiner config globs (.devloop/manifest.json / HARNESS_CONFIG_GLOBS / sensitive / protect).
      Otherwise auto-elevate to standard (L1) without error.
    """
    entries = [(code.strip().upper()[:1], policy.norm_path(p)) for code, p in status_entries if p]
    changed_files = [p for _, p in entries]
    reasons: list[str] = []

    protect_hits = policy.check_protect_hits(changed_files, manifest_protect)
    if manifest_monotonic_auto_approved:
        protect_hits = [p for p in protect_hits if p != ".devloop/manifest.json"]
    sens_hits = policy.match_globs(changed_files, sensitive_globs)
    if user_requested_strict:
        reasons.append("user_requested_strict")
        return "strict", reasons
    if protect_hits:
        reasons.append(f"protect_floor:{','.join(protect_hits[:3])}")
        return "strict", reasons
    if sens_hits:
        reasons.append(f"sensitive_floor:{','.join(sens_hits[:3])}")
        return "strict", reasons

    norm_req = normalize_profile(requested)
    if norm_req == "strict":
        reasons.append("agent_cannot_self_select_strict")
        return "standard", reasons
    if norm_req == "standard":
        return "standard", reasons

    config_globs = list(policy.HARNESS_CONFIG_GLOBS) + list(extra_config_globs) + [".devloop/manifest.json"]
    if norm_req == "spike":
        for _, path in entries:
            if policy.match_globs([path], config_globs):
                reasons.append(f"spike_ineligible_config:{path}")
                return "standard", reasons
            if policy._TEST_PATH_RX.search(path):
                reasons.append(f"spike_ineligible_test:{path}")
                return "standard", reasons
            base = path.rsplit("/", 1)[-1]
            ext = ("." + base.rsplit(".", 1)[-1].lower()) if "." in base else ""
            if ext not in _SPIKE_DOC_EXTS:
                reasons.append(f"spike_ineligible_non_doc:{path}")
                return "standard", reasons
        return "spike", reasons

    for code, path in entries:
        if policy.match_globs([path], config_globs):
            reasons.append(f"smoke_ineligible_config:{path}")
            return "standard", reasons
        if code != "A" and not path.lower().endswith(".md"):
            reasons.append(f"smoke_ineligible_modified:{path}")
            return "standard", reasons
    return "smoke", reasons


def empty_review_slot(phase: str) -> dict[str, Any]:
    return {
        "status": "NOT_STARTED",
        "tree_sha": None,
        "mode": None,
        "phase": phase,
        "profile": None,
        "round": 0,
        "reviewers": {},
        "findings": [],
        "truncated_count": 0,
        "skipped_reason": None,
        "delta_used": False,
        "circuit_broken": [],
    }


def new_slice_state(
    *,
    slice_id: str,
    branch: str,
    base_sha: str,
    goal: str,
    mechanism: str,
    non_goals: list[str],
    acceptance: list[dict[str, Any]],
    requested_profile: str,
    effective_profile: str,
    user_requested_strict: bool,
    author_family: str,
    created_at: str,
    profile_notes: list[str] | None = None,
    red_baseline: list[dict[str, Any]] | None = None,
    red_baseline_fingerprint: str = "",
) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "slice_id": slice_id,
        "branch": branch,
        "base_sha": base_sha,
        "created_at": created_at,
        "updated_at": created_at,
        "phase": "INIT",
        "pause_reason": None,
        "pause_detail": None,
        "contract": {
            "goal": goal,
            "mechanism": mechanism,
            "non_goals": list(non_goals),
            "acceptance": list(acceptance),
            "requested_profile": requested_profile,
            "user_requested_strict": bool(user_requested_strict),
            "author_family": author_family,
        },
        "effective_profile": effective_profile,
        "profile_reasons": list(profile_notes or []),
        "red_baseline": list(red_baseline or []),
        "red_baseline_fingerprint": str(red_baseline_fingerprint or ""),
        "verify": None,
        "plan_review": empty_review_slot("plan"),
        "review": empty_review_slot("code"),
        "review_round": 0,
        "finding_seq": 0,
        "plan_finding_seq": 0,
        "review_history": [],
        "dispositions": {},
        "deleted_test_reasons": {},
        "approvals": [],
        "cost": {
            "verify_runs": 0,
            "review_jobs": 0,
            "reviewer_seconds": 0.0,
        },
        "budget_counted_done": False,
        "commit_sha": None,
    }


def has_approval(state: dict[str, Any], kind: str, target: str = "") -> bool:
    for item in state.get("approvals") or []:
        if item.get("kind") == kind and (not target or item.get("target") == target):
            return True
    return False


def unresolved_protect_hits(state: dict[str, Any]) -> list[str]:
    verify = state.get("verify") or {}
    hits = list(verify.get("protect_hits") or [])
    return [p for p in hits if not has_approval(state, "protect", p)]


def unresolved_deleted_tests(state: dict[str, Any]) -> list[str]:
    verify = state.get("verify") or {}
    examiner = verify.get("examiner_changes") or {}
    deleted = list(examiner.get("deleted_tests") or [])
    reasons = state.get("deleted_test_reasons") or {}
    return [p for p in deleted if not str(reasons.get(p) or "").strip()]


def all_findings(state: dict[str, Any], *, phase: str | None = None) -> list[dict[str, Any]]:
    """Collect findings across review_history + current slots without losing prior rounds."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    sources: list[dict[str, Any]] = list(state.get("review_history") or [])
    if isinstance(state.get("plan_review"), dict):
        sources.append(state["plan_review"])
    if isinstance(state.get("review"), dict):
        sources.append(state["review"])
    for rec in sources:
        rec_phase = rec.get("phase") or "code"
        if phase is not None and rec_phase != phase:
            continue
        rec_tree = rec.get("tree_sha")
        for f in rec.get("findings") or []:
            fid = str(f.get("id") or "")
            if not fid or fid in seen:
                continue
            seen.add(fid)
            row = dict(f)
            if not row.get("tree_sha") and rec_tree:
                row["tree_sha"] = rec_tree
            if not row.get("phase"):
                row["phase"] = rec_phase
            out.append(row)
    return out


def ok_reviewer_families(rev: dict[str, Any]) -> list[str]:
    fams = {
        str(info.get("family") or "").strip()
        for info in (rev.get("reviewers") or {}).values()
        if isinstance(info, dict) and info.get("status") == "OK" and info.get("family")
    }
    return sorted(fams)


def unresolved_strict_blockers(
    state: dict[str, Any],
    *,
    current_tree: str | None = None,
) -> list[dict[str, Any]]:
    """Only on strict (L2): code blockers that were rejected, unaddressed, or adopted without edits."""
    if state.get("effective_profile") != "strict":
        return []
    disps = state.get("dispositions") or {}
    eff_tree = current_tree or (state.get("verify") or {}).get("tree_sha")
    out: list[dict[str, Any]] = []
    for f in all_findings(state, phase="code"):
        if str(f.get("severity") or "").lower() != "blocker":
            continue
        fid = str(f.get("id") or "")
        if has_approval(state, "strict_blocker", fid):
            continue
        disp = disps.get(fid)
        if disp and disp.get("action") == "adopt":
            finding_tree = f.get("tree_sha") or (state.get("review") or {}).get("tree_sha")
            if not finding_tree or not eff_tree or eff_tree != finding_tree:
                continue
        out.append(f)
    return out


def check_acceptance_floor(state: dict[str, Any], *, has_base_gates: bool) -> str | None:
    eff = state.get("effective_profile", "standard")
    if eff == "spike":
        return None
    kinds = {str(a.get("kind") or "").lower() for a in (state.get("contract") or {}).get("acceptance") or []}
    if eff == "smoke" and not (kinds & {"pass", "show"}):
        return "Profile `smoke` (L0) requires at least one `pass:` or `show:` acceptance check."
    if eff == "strict" and not (kinds & {"red", "pass"}) and not has_base_gates:
        return "Profile `strict` (L2) requires at least one `red:` or `pass:` acceptance check (or base manifest gate)."
    return None


def review_required(state: dict[str, Any]) -> bool:
    return PROFILE_REVIEWERS.get(state.get("effective_profile", "standard"), 1) > 0


def _primary_only_degrade_ok(state: dict[str, Any], rev: dict[str, Any]) -> bool:
    """True when >=1 cross-family reviewer succeeded and the 2nd reviewer finished in a non-OK state."""
    reviewers = rev.get("reviewers") or {}
    if not isinstance(reviewers, dict) or not reviewers:
        return False
    author_family = str((state.get("contract") or {}).get("author_family") or "").strip().lower()
    ok_cross = 0
    failed_other = 0
    for info in reviewers.values():
        if not isinstance(info, dict):
            continue
        status = str(info.get("status") or "").strip().upper()
        if status in _IN_FLIGHT_REVIEWER_STATUSES:
            return False
        if status == "OK":
            fam = str(info.get("family") or "").strip().lower()
            is_same_family = bool(info.get("same_family_blind")) or (bool(author_family) and fam == author_family)
            if fam and not is_same_family:
                ok_cross += 1
        elif status:
            failed_other += 1
    if ok_cross < 1:
        return False
    return failed_other >= 1 or bool(rev.get("partial_quorum"))


def _code_review_gap(
    state: dict[str, Any],
    *,
    strict_delta_required: bool = False,
    allow_primary_only_on_secondary_failure: bool = False,
) -> tuple[str | None, dict[str, Any]]:
    """Check whether code review satisfies current effective_profile. Returns (reason_code, detail)."""
    if not review_required(state):
        return None, {}
    eff = str(state.get("effective_profile") or "standard")
    rev = state.get("review") or {}
    rev_status = rev.get("status")
    rev_phase = rev.get("phase") or "code"
    waived = has_approval(state, "review")

    if rev_phase != "code":
        return "REVIEW_REQUIRED", {
            "review_status": rev_status,
            "review_phase": rev_phase,
            "hint": "Plan review does not satisfy code review; run `loop.py review` on the verified tree.",
        }

    if rev_status == "SKIPPED_QUOTA":
        if eff == "strict" and not waived:
            return "INSUFFICIENT_STRICT_REVIEWERS", {
                "review_status": rev_status,
                "hint": "Strict (L2) skipped review requires human approval via `loop.py approve --kind review`.",
            }
        return None, {}

    degraded_ok = (
        eff == "strict"
        and allow_primary_only_on_secondary_failure
        and _primary_only_degrade_ok(state, rev)
    )

    if rev_status != "COMPLETED":
        if eff == "strict" and waived and rev_status in ("PAUSED_QUOTA", "FAILED", "INSUFFICIENT"):
            if rev_status != "INSUFFICIENT":
                return None, {}
        elif not (rev_status == "INSUFFICIENT" and degraded_ok):
            return "REVIEW_REQUIRED", {
                "review_status": rev_status,
                "hint": "Run `loop.py review` before finishing.",
            }

    rev_prof = str(rev.get("profile") or "standard")
    if PROFILE_RANK.get(rev_prof, 1) < PROFILE_RANK.get(eff, 1) and not waived:
        return "REVIEW_PROFILE_UPGRADED", {
            "reviewed_profile": rev_prof,
            "effective_profile": eff,
            "hint": f"Profile escalated from `{rev_prof}` to `{eff}` after review; re-run `loop.py review`.",
        }

    needed = PROFILE_REVIEWERS.get(eff, 1)
    ok_fams = ok_reviewer_families(rev)
    if len(ok_fams) < needed and not waived and not degraded_ok:
        return "INSUFFICIENT_STRICT_REVIEWERS" if eff == "strict" else "REVIEW_REQUIRED", {
            "needed": needed,
            "completed_families": ok_fams,
            "hint": f"Profile `{eff}` requires {needed} successful reviewer(s) (got {len(ok_fams)}).",
        }

    delta_waived = has_approval(state, "review", "strict_delta_review_required") or has_approval(state, "review", "all")
    if eff == "strict" and strict_delta_required and not rev.get("delta_used") and not delta_waived:
        return "STRICT_DELTA_REVIEW_REQUIRED", {
            "reviewed_tree": rev.get("tree_sha"),
            "hint": "Post-review edits on strict (L2) hit sensitive/protected paths or churn threshold; run 1 delta `loop.py review`.",
        }

    return None, {}


def can_finish(
    state: dict[str, Any],
    *,
    current_tree: str,
    manifest_hash: str,
    current_branch: str | None = None,
    has_base_gates: bool = False,
    strict_delta_required: bool = False,
    require_review: bool = True,
    allow_primary_only_on_secondary_failure: bool = False,
) -> tuple[bool, str | None, dict[str, Any]]:
    """Pure pre-finish gate check. Returns (ok, reason_code, detail)."""
    if state.get("phase") in ("DONE", "ABORTED"):
        return False, "SLICE_ALREADY_CLOSED", {"phase": state.get("phase")}
    if current_branch and state.get("branch") and current_branch != state.get("branch"):
        return False, "BRANCH_MISMATCH", {
            "expected_branch": state.get("branch"),
            "current_branch": current_branch,
            "hint": f"Switch back to `{state.get('branch')}` before finishing this slice.",
        }
    verify = state.get("verify")
    if not verify or not verify.get("passed"):
        return False, "VERIFY_REQUIRED", {"hint": "Run `loop.py verify` before finishing."}
    if verify.get("tree_sha") != current_tree or verify.get("manifest_hash") != manifest_hash:
        return False, "VERIFY_STALE", {
            "verified_tree": verify.get("tree_sha"),
            "current_tree": current_tree,
            "hint": "Working tree or manifest changed; re-run `loop.py verify`.",
        }
    if acc_err := check_acceptance_floor(state, has_base_gates=has_base_gates):
        return False, "ACCEPTANCE_REQUIRED_FOR_PROFILE", {"error": acc_err}
    if prot := unresolved_protect_hits(state):
        return False, "PROTECT_APPROVAL_REQUIRED", {
            "paths": prot,
            "hint": "Approve protected paths via `loop.py approve --kind protect --target <path> --user-said \"...\"`.",
        }
    if del_tests := unresolved_deleted_tests(state):
        return False, "DELETED_TEST_REASON_REQUIRED", {
            "paths": del_tests,
            "hint": "Record a reason for each deleted existing test via `loop.py decide --deleted-test <path> --note \"...\"`.",
        }
    if require_review:
        gap_code, gap_detail = _code_review_gap(
            state,
            strict_delta_required=strict_delta_required,
            allow_primary_only_on_secondary_failure=allow_primary_only_on_secondary_failure,
        )
        if gap_code:
            return False, gap_code, gap_detail
    if blockers := unresolved_strict_blockers(state, current_tree=current_tree):
        return False, "STRICT_BLOCKER_DECISION_REQUIRED", {
            "blockers": [
                {
                    "id": b.get("id"),
                    "summary": b.get("summary"),
                    "failure_scenario": b.get("failure_scenario"),
                    "disposition": (state.get("dispositions") or {}).get(b.get("id")),
                    "adopt_needs_edit": (
                        ((state.get("dispositions") or {}).get(b.get("id")) or {}).get("action") == "adopt"
                        and bool(b.get("tree_sha"))
                        and b.get("tree_sha") == current_tree
                    ),
                }
                for b in blockers
            ],
            "hint": "Strict (L2) Blocker(s) require code fix + verify + `decide --action adopt` OR human `approve --kind strict_blocker --target <id> --user-said \"...\"`.",
        }
    return True, None, {}


def _pause_next_step(state: dict[str, Any], cli_cmd: str) -> dict[str, Any] | None:
    if state.get("phase") != "PAUSED_FOR_DECISION":
        return None
    reason = str(state.get("pause_reason") or "")
    tier = risk_tier_for_pause(reason)
    detail = state.get("pause_detail") if isinstance(state.get("pause_detail"), dict) else {}
    if reason == "PROTECT_APPROVAL_REQUIRED":
        paths = list(detail.get("paths") or unresolved_protect_hits(state))
        target = paths[0] if paths else ".devloop/manifest.json"
        return {
            "action": "PAUSED_FOR_DECISION",
            "reason": reason,
            "risk_tier": tier,
            "command": f'{cli_cmd} approve --kind protect --target {target} --user-said "<approval>"',
            "summary": f"Protected path modified ({', '.join(paths)}); needs human approval.",
        }
    if reason == "SUPPRESSION_APPROVAL_REQUIRED":
        hits = list(detail.get("suppressions") or [])
        target = f"{hits[0]['file']}:{hits[0]['token']}" if hits else "<file>:<token>"
        return {
            "action": "PAUSED_FOR_DECISION",
            "reason": reason,
            "risk_tier": tier,
            "command": f'{cli_cmd} approve --kind suppression --target "{target}" --user-said "<approval>"',
            "summary": "Suppression marker requires human waiver or removal.",
        }
    if reason == "BRANCH_BUDGET_EXCEEDED":
        return {
            "action": "PAUSED_FOR_DECISION",
            "reason": reason,
            "risk_tier": tier,
            "command": f'{cli_cmd} approve --kind budget --target branch --user-said "<approval>"',
            "summary": f"Branch review budget reached ({detail.get('error') or 'limit exceeded'}); needs human approval.",
        }
    if reason in ("NO_ELIGIBLE_REVIEWER_FAMILY", "ALL_REVIEWERS_FAILED", "INSUFFICIENT_STRICT_REVIEWERS"):
        return {
            "action": "PAUSED_FOR_DECISION",
            "reason": reason,
            "risk_tier": tier,
            "command": f'{cli_cmd} approve --kind review --target {reason.lower()} --user-said "<approval>"',
            "summary": f"Strict (L2) review paused ({reason}); retry `review` or record human waiver via `approve --kind review`.",
        }
    if reason == "STRICT_BLOCKER_DECISION_REQUIRED":
        blockers = unresolved_strict_blockers(state)
        first_id = blockers[0].get("id", "F1") if blockers else "F1"
        return {
            "action": "PAUSED_FOR_DECISION",
            "reason": reason,
            "risk_tier": tier,
            "command": f'{cli_cmd} approve --kind strict_blocker --target {first_id} --user-said "<approval>"',
            "summary": f"Strict (L2) Blocker `{first_id}` requires human decision or code fix.",
        }
    return {
        "action": "PAUSED_FOR_DECISION",
        "reason": reason or "PAUSED",
        "risk_tier": tier,
        "command": f"{cli_cmd} status",
        "summary": f"Slice paused for decision ({reason or 'unknown'}).",
    }


def _in_flight_review_step(rev: dict[str, Any], phase: str, cli_cmd: str) -> dict[str, Any] | None:
    status = rev.get("status")
    if status not in ("RUNNING", "EXTERNAL_PENDING"):
        return None
    mode = str(rev.get("mode") or ("external" if status == "EXTERNAL_PENDING" else "cli"))
    flags = f"--phase {phase}"
    if mode == "external":
        flags += " --mode external"
    return {
        "action": "WAIT_REVIEW",
        "command": f"{cli_cmd} review {flags}",
        "summary": f"Review ({phase}, {mode}) in progress; re-run review to attach and collect.",
    }


def next_step(
    state: dict[str, Any],
    *,
    cli_cmd: str = "python3 scripts/loop.py",
    strict_delta_required: bool = False,
    allow_primary_only_on_secondary_failure: bool = False,
) -> dict[str, Any]:
    """Compute the deterministic next command and concise handoff guidance."""
    phase = state.get("phase")
    if phase in ("DONE", "ABORTED"):
        return {
            "action": phase,
            "command": f'{cli_cmd} start --goal "Goal: ..."',
            "summary": f"Slice {state.get('slice_id')} is {phase}.",
        }

    if paused := _pause_next_step(state, cli_cmd):
        return paused

    if plan_wait := _in_flight_review_step(state.get("plan_review") or {}, "plan", cli_cmd):
        return plan_wait

    verify = state.get("verify")
    if not verify or not verify.get("passed"):
        if prot := unresolved_protect_hits(state):
            return {
                "action": "PAUSED_FOR_DECISION",
                "reason": "PROTECT_APPROVAL_REQUIRED",
                "risk_tier": risk_tier_for_pause("PROTECT_APPROVAL_REQUIRED"),
                "command": f'{cli_cmd} approve --kind protect --target {prot[0]} --user-said "<approval>"',
                "summary": f"Protected path modified ({', '.join(prot)}); needs human approval.",
            }
        plan_hint = ""
        if (
            state.get("effective_profile") == "strict"
            and (state.get("contract") or {}).get("user_requested_strict")
            and (state.get("plan_review") or {}).get("status") == "NOT_STARTED"
        ):
            plan_hint = " (optional before coding: `review --phase plan`)"
        elif (
            state.get("effective_profile") == "spike"
            and (state.get("plan_review") or {}).get("status") == "NOT_STARTED"
        ):
            plan_hint = " (optional: `review --phase plan`)"
        return {
            "action": "VERIFY",
            "command": f"{cli_cmd} verify",
            "summary": f"Implement changes and run trusted verification{plan_hint}.",
        }

    if del_tests := unresolved_deleted_tests(state):
        return {
            "action": "DECIDE",
            "command": f'{cli_cmd} decide --deleted-test {del_tests[0]} --note "<reason>"',
            "summary": f"Record disposition note for deleted test file(s): {', '.join(del_tests)}.",
        }

    rev = state.get("review") or {}
    if code_wait := _in_flight_review_step(rev, "code", cli_cmd):
        return code_wait

    gap_code, _ = _code_review_gap(
        state,
        strict_delta_required=strict_delta_required,
        allow_primary_only_on_secondary_failure=allow_primary_only_on_secondary_failure,
    )
    if gap_code:
        if gap_code == "INSUFFICIENT_STRICT_REVIEWERS":
            return {
                "action": "PAUSED_FOR_DECISION",
                "reason": gap_code,
                "risk_tier": risk_tier_for_pause(gap_code),
                "command": f'{cli_cmd} approve --kind review --target insufficient_strict_reviewers --user-said "<approval>"',
                "summary": "Strict (L2) requires 2 reviewers; re-run `review` or record human waiver via `approve --kind review`.",
            }
        if gap_code == "REVIEW_PROFILE_UPGRADED":
            return {
                "action": "REVIEW",
                "command": f"{cli_cmd} review",
                "summary": f"Profile escalated to `{state.get('effective_profile')}` after prior review; run review for upgraded tier.",
            }
        if gap_code == "STRICT_DELTA_REVIEW_REQUIRED":
            return {
                "action": "REVIEW",
                "command": f"{cli_cmd} review",
                "summary": "Strict (L2) post-review edits hit sensitive/protected paths or churn threshold; run 1 delta review.",
            }
        return {
            "action": "REVIEW",
            "command": f"{cli_cmd} review",
            "summary": f"Verified on {str(verify.get('tree_sha') or '')[:10]}; run 1-round blind review ({state.get('effective_profile')}).",
        }

    if blockers := unresolved_strict_blockers(state):
        first_id = blockers[0].get("id", "F1")
        return {
            "action": "PAUSED_FOR_DECISION",
            "reason": "STRICT_BLOCKER_DECISION_REQUIRED",
            "risk_tier": risk_tier_for_pause("STRICT_BLOCKER_DECISION_REQUIRED"),
            "command": f'{cli_cmd} approve --kind strict_blocker --target {first_id} --user-said "<approval>"',
            "summary": f"Strict (L2) slice has {len(blockers)} unresolved Blocker(s) awaiting code fix or human decision.",
        }

    return {
        "action": "FINISH",
        "command": f"{cli_cmd} finish",
        "summary": f"Ready to finish ({state.get('effective_profile')}, verified {str(verify.get('tree_sha') or '')[:10]}).",
    }
