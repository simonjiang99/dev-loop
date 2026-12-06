"""Pure v5.1 slice state machine, profile boundaries, and invariants.

Deterministic and side-effect free: stdlib only, zero file/subprocess/clock I/O.
"""

from __future__ import annotations

from typing import Any, Iterable

from . import policy

SCHEMA_VERSION = 5

PROFILES = ("smoke", "standard", "strict")
PROFILE_ALIASES = {
    "l0": "smoke",
    "smoke": "smoke",
    "l1": "standard",
    "standard": "standard",
    "normal": "standard",
    "l2": "strict",
    "strict": "strict",
    "high": "strict",
}
PROFILE_K = {"smoke": 3, "standard": 5, "strict": 8}
PROFILE_REVIEWERS = {"smoke": 0, "standard": 1, "strict": 2}
PROFILE_PLAN_REVIEWERS = {"smoke": 0, "standard": 0, "strict": 1}

PHASES = (
    "INIT",
    "VERIFIED",
    "REVIEWING",
    "READY",
    "PAUSED_FOR_DECISION",
    "DONE",
    "ABORTED",
)

DISPOSITION_ACTIONS = ("adopt", "defer", "reject")
REJECT_REASONS = ("false_positive", "out_of_scope", "disproportionate", "wont_fix")
SEVERITY_RANK = {"blocker": 0, "high": 1, "important": 2, "medium": 3, "low": 4}


def normalize_profile(raw: str | None) -> str:
    if not raw or not str(raw).strip():
        return "standard"
    key = str(raw).strip().lower()
    if key not in PROFILE_ALIASES:
        raise ValueError(f"Unsupported profile {raw!r}; expected smoke|standard|strict (or L0|L1|L2)")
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
) -> tuple[str, list[str]]:
    """Compute mechanical effective profile from actual diff status entries [(code, path)].

    Rules:
    - Any touch of manifest.protect, .devloop/manifest.json, or sensitive_globs -> strict (L2).
    - Explicit user_requested_strict -> strict (L2).
    - smoke (L0) eligibility: diff ONLY adds new files ('A') or modifies '*.md', AND no file
      hits examiner config globs (.devloop/manifest.json / HARNESS_CONFIG_GLOBS / sensitive / protect).
      Otherwise auto-elevate to standard (L1) without error.
    """
    entries = [(code.strip().upper()[:1], policy.norm_path(p)) for code, p in status_entries if p]
    changed_files = [p for _, p in entries]
    reasons: list[str] = []

    protect_hits = policy.check_protect_hits(changed_files, manifest_protect)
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

    # Requested smoke (L0): mechanically verify eligibility.
    config_globs = list(policy.HARNESS_CONFIG_GLOBS) + list(extra_config_globs) + [".devloop/manifest.json"]
    for code, path in entries:
        if policy.match_globs([path], config_globs):
            reasons.append(f"smoke_ineligible_config:{path}")
            return "standard", reasons
        if code != "A" and not path.lower().endswith(".md"):
            reasons.append(f"smoke_ineligible_modified:{path}")
            return "standard", reasons
    return "smoke", reasons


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
        "verify": None,
        "review": {
            "status": "NOT_STARTED",
            "tree_sha": None,
            "mode": None,
            "phase": None,
            "reviewers": {},
            "findings": [],
            "truncated_count": 0,
            "skipped_reason": None,
            "delta_used": False,
        },
        "dispositions": {},
        "deleted_test_reasons": {},
        "approvals": [],
        "cost": {
            "verify_runs": 0,
            "review_jobs": 0,
            "reviewer_seconds": 0.0,
        },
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


def unresolved_strict_blockers(state: dict[str, Any]) -> list[dict[str, Any]]:
    """Only on strict (L2): blockers that were rejected or left unaddressed require human finish approval."""
    if state.get("effective_profile") != "strict":
        return []
    rev = state.get("review") or {}
    disps = state.get("dispositions") or {}
    out: list[dict[str, Any]] = []
    for f in rev.get("findings") or []:
        if str(f.get("severity") or "").lower() != "blocker":
            continue
        fid = str(f.get("id") or "")
        disp = disps.get(fid)
        if disp and disp.get("action") == "adopt":
            continue
        if has_approval(state, "strict_blocker", fid):
            continue
        out.append(f)
    return out


def review_required(state: dict[str, Any]) -> bool:
    return PROFILE_REVIEWERS.get(state.get("effective_profile", "standard"), 1) > 0


def can_finish(
    state: dict[str, Any],
    *,
    current_tree: str,
    manifest_hash: str,
    require_review: bool = True,
) -> tuple[bool, str | None, dict[str, Any]]:
    """Pure pre-finish gate check. Returns (ok, reason_code, detail)."""
    if state.get("phase") in ("DONE", "ABORTED"):
        return False, "SLICE_ALREADY_CLOSED", {"phase": state.get("phase")}
    verify = state.get("verify")
    if not verify or not verify.get("passed"):
        return False, "VERIFY_REQUIRED", {"hint": "Run `loop5.py verify` before finishing."}
    if verify.get("tree_sha") != current_tree or verify.get("manifest_hash") != manifest_hash:
        return False, "VERIFY_STALE", {
            "verified_tree": verify.get("tree_sha"),
            "current_tree": current_tree,
            "hint": "Working tree or manifest changed; re-run `loop5.py verify`.",
        }
    if prot := unresolved_protect_hits(state):
        return False, "PROTECT_APPROVAL_REQUIRED", {
            "paths": prot,
            "hint": "Approve protected paths via `loop5.py approve --kind protect --target <path> --user-said \"...\"`.",
        }
    if del_tests := unresolved_deleted_tests(state):
        return False, "DELETED_TEST_REASON_REQUIRED", {
            "paths": del_tests,
            "hint": "Record a reason for each deleted existing test via `loop5.py decide --deleted-test <path> --note \"...\"`.",
        }
    if require_review and review_required(state):
        rev = state.get("review") or {}
        if rev.get("status") not in ("COMPLETED", "SKIPPED_QUOTA"):
            return False, "REVIEW_REQUIRED", {
                "review_status": rev.get("status"),
                "hint": "Run `loop5.py review` before finishing.",
            }
        if rev.get("status") == "COMPLETED" and rev.get("tree_sha") != current_tree:
            # L1 accepted risk: fixes applied after review do NOT require another review round;
            # only verify must match current_tree (already checked above).
            pass
    if blockers := unresolved_strict_blockers(state):
        return False, "STRICT_BLOCKER_DECISION_REQUIRED", {
            "blockers": [
                {
                    "id": b.get("id"),
                    "summary": b.get("summary"),
                    "failure_scenario": b.get("failure_scenario"),
                    "disposition": (state.get("dispositions") or {}).get(b.get("id")),
                }
                for b in blockers
            ],
            "hint": "Strict (L2) rejected/unaddressed Blocker(s) require human approval via `loop5.py approve --kind strict_blocker --target <id> --user-said \"...\"` or fix + `decide --action adopt`.",
        }
    return True, None, {}


def next_step(state: dict[str, Any], *, cli_name: str = "loop5.py") -> dict[str, Any]:
    """Compute the deterministic next command and concise handoff guidance."""
    phase = state.get("phase")
    if phase in ("DONE", "ABORTED"):
        return {
            "action": phase,
            "command": f"python3 scripts/{cli_name} start --goal \"Goal: ...\"",
            "summary": f"Slice {state.get('slice_id')} is {phase}.",
        }
    verify = state.get("verify")
    if not verify or not verify.get("passed"):
        if prot := unresolved_protect_hits(state):
            return {
                "action": "PAUSED_FOR_DECISION",
                "command": f"python3 scripts/{cli_name} approve --kind protect --target {prot[0]} --user-said \"<approval>\"",
                "summary": f"Protected path modified ({', '.join(prot)}); needs human approval.",
            }
        return {
            "action": "VERIFY",
            "command": f"python3 scripts/{cli_name} verify",
            "summary": "Implement changes and run trusted verification.",
        }
    if del_tests := unresolved_deleted_tests(state):
        return {
            "action": "DECIDE",
            "command": f"python3 scripts/{cli_name} decide --deleted-test {del_tests[0]} --note \"<reason>\"",
            "summary": f"Record disposition note for deleted test file(s): {', '.join(del_tests)}.",
        }
    rev = state.get("review") or {}
    if review_required(state) and rev.get("status") not in ("COMPLETED", "SKIPPED_QUOTA"):
        if rev.get("status") == "RUNNING":
            return {
                "action": "WAIT_REVIEW",
                "command": f"python3 scripts/{cli_name} review",
                "summary": "Detached review in progress; re-run review to attach and collect.",
            }
        return {
            "action": "REVIEW",
            "command": f"python3 scripts/{cli_name} review",
            "summary": f"Verified on {str(verify.get('tree_sha') or '')[:10]}; run 1-round blind review ({state.get('effective_profile')}).",
        }
    if blockers := unresolved_strict_blockers(state):
        first_id = blockers[0].get("id", "F1")
        return {
            "action": "PAUSED_FOR_DECISION",
            "command": f"python3 scripts/{cli_name} approve --kind strict_blocker --target {first_id} --user-said \"<approval>\"",
            "summary": f"Strict (L2) slice has {len(blockers)} unaddressed/rejected Blocker(s) awaiting human decision.",
        }
    return {
        "action": "FINISH",
        "command": f"python3 scripts/{cli_name} finish",
        "summary": f"Ready to finish ({state.get('effective_profile')}, verified {str(verify.get('tree_sha') or '')[:10]}).",
    }
