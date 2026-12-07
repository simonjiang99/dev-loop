"""Pure v5.1 review prompt assembly, reply parsing, and honest 6-section report rendering.

Deterministic and side-effect free: stdlib only, zero file/subprocess/clock I/O.
"""

from __future__ import annotations

import json
import re
from typing import Any

from . import policy, state as st

SPECIMEN_MAX_BYTES = 4096

REVIEW_PLACEHOLDERS = frozenset({
    "{{goal}}",
    "{{mechanism}}",
    "{{non_goals_block}}",
    "{{acceptance_block}}",
    "{{base_sha}}",
    "{{candidate_tree}}",
    "{{profile}}",
    "{{max_findings}}",
    "{{examiner_disclosure_block}}",
    "{{review_md_block}}",
    "{{changed_files_block}}",
    "{{phase}}",
    "{{json_skeleton}}",
})

JSON_SKELETON = json.dumps(
    {
        "verdict": "ok | issues_found",
        "summary": "1-2 sentence overall assessment",
        "findings": [
            {
                "severity": "blocker | high | important | medium | low",
                "file": "relative/path.py",
                "line": 42,
                "summary": "concise defect statement",
                "failure_scenario": "concrete trigger and impact",
                "repro": "optional read-only observation or repro note (never auto-executed)",
            }
        ],
    },
    indent=2,
)


def clip_specimen(text: str, max_bytes: int = SPECIMEN_MAX_BYTES) -> tuple[str, bool]:
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= max_bytes:
        return text, False
    clipped = raw[:max_bytes].decode("utf-8", errors="ignore")
    return clipped + "\n... [truncated to 4 KB]", True


def resolve_k_cap(profile: str, roles: dict[str, Any] | None = None) -> int:
    k_caps = ((roles or {}).get("review_policy") or {}).get("k_caps")
    if isinstance(k_caps, dict) and profile in k_caps:
        try:
            val = int(k_caps[profile])
            if val > 0:
                return val
        except (TypeError, ValueError):
            pass
    return st.PROFILE_K.get(profile, 5)


def build_review_prompt(
    template: str,
    slice_state: dict[str, Any],
    *,
    phase: str,
    changed_files: list[str],
    review_md: str = "",
    roles: dict[str, Any] | None = None,
    candidate_tree: str = "",
    diff_path: str = "",
) -> str:
    """Assemble a read-only review prompt preserving static KV-cache prefix ordering."""
    contract = slice_state.get("contract") or {}
    profile = slice_state.get("effective_profile", "standard")
    max_k = resolve_k_cap(profile, roles)
    verify = slice_state.get("verify") or {}
    examiner = verify.get("examiner_changes") or {}

    non_goals = contract.get("non_goals") or []
    non_goals_block = "\n".join(f"- {ng}" for ng in non_goals) if non_goals else "- (none declared)"

    acc_items = contract.get("acceptance") or []
    acc_block = "\n".join(f"- `{a['kind']}: {a['cmd']}`" for a in acc_items) if acc_items else "- (repo gates only)"

    ex_lines: list[str] = []
    if cfg := examiner.get("config_changed"):
        ex_lines.append("Modified harness/config files: " + ", ".join(f"`{p}`" for p in cfg))
    if mod := examiner.get("modified_or_renamed"):
        ex_lines.append("Modified/renamed existing tests: " + ", ".join(f"`{p}`" for p in mod))
    if dl := examiner.get("deleted_tests"):
        ex_lines.append("Deleted existing tests: " + ", ".join(f"`{p}`" for p in dl))
    ex_block = (
        "**EXAMINER DISCLOSURE (inspect carefully for test weakening):**\n" + "\n".join(f"- {x}" for x in ex_lines)
        if ex_lines
        else "None (no existing test or harness config modified)."
    )

    review_md_block = review_md.strip() if review_md.strip() else "(No repository REVIEW.md)"
    changed_block = "\n".join(f"- `{p}`" for p in changed_files[:200]) if changed_files else "- (no file changes)"
    if len(changed_files) > 200:
        changed_block += f"\n- ... ({len(changed_files) - 200} more files)"
    if diff_path:
        changed_block = f"- **Unified Diff (base -> candidate)**: `{diff_path}` (read directly; do not run shell `git diff`)\n" + changed_block

    subs = {
        "{{goal}}": str(contract.get("goal") or ""),
        "{{mechanism}}": str(contract.get("mechanism") or "(not specified)"),
        "{{non_goals_block}}": non_goals_block,
        "{{acceptance_block}}": acc_block,
        "{{base_sha}}": str(slice_state.get("base_sha") or ""),
        "{{candidate_tree}}": str(candidate_tree or verify.get("tree_sha") or ""),
        "{{profile}}": profile,
        "{{max_findings}}": str(max_k),
        "{{examiner_disclosure_block}}": ex_block,
        "{{review_md_block}}": review_md_block,
        "{{changed_files_block}}": changed_block,
        "{{phase}}": phase,
        "{{json_skeleton}}": JSON_SKELETON,
    }
    out = template
    for key, val in subs.items():
        out = out.replace(key, val)
    return out


def parse_review_reply(raw_text: str, *, reviewer_slot: str, family: str) -> tuple[dict[str, Any] | None, str | None]:
    """Parse structured JSON reply from a reviewer. Parse failure returns (None, error), NEVER pass."""
    text = (raw_text or "").strip()
    if not text:
        return None, "empty reviewer reply"
    candidates: list[str] = [text]
    for m in re.finditer(r"```(?:json)?\s*\n(.*?)```", text, re.S | re.I):
        candidates.append(m.group(1).strip())
    dec = json.JSONDecoder()
    obj: dict[str, Any] | None = None
    for cand in candidates:
        try:
            parsed = json.loads(cand)
            if isinstance(parsed, dict):
                obj = parsed
                break
        except json.JSONDecodeError:
            pass
        for m in re.finditer(r"\{", cand):
            try:
                parsed, _ = dec.raw_decode(cand, m.start())
                if isinstance(parsed, dict) and ("findings" in parsed or "verdict" in parsed):
                    obj = parsed
                    break
            except json.JSONDecodeError:
                continue
        if obj is not None:
            break
    if obj is None:
        return None, "no valid JSON object with verdict/findings found in reviewer reply"
    raw_findings = obj.get("findings")
    if not isinstance(raw_findings, list):
        return None, "reviewer JSON missing `findings` list"
    norm_findings: list[dict[str, Any]] = []
    valid_sev = {"blocker", "high", "important", "medium", "low"}
    for idx, item in enumerate(raw_findings, 1):
        if not isinstance(item, dict):
            continue
        sev = str(item.get("severity") or "important").strip().lower()
        if sev not in valid_sev:
            sev = "important"
        summary = str(item.get("summary") or "").strip()
        if not summary:
            continue
        line_raw = item.get("line")
        line_no = int(line_raw) if isinstance(line_raw, int) and not isinstance(line_raw, bool) and line_raw > 0 else None
        norm_findings.append({
            "id": f"{reviewer_slot}-F{idx}",
            "reviewer": reviewer_slot,
            "family": family,
            "severity": sev,
            "file": policy.norm_path(item.get("file") or ""),
            "line": line_no,
            "summary": summary,
            "failure_scenario": str(item.get("failure_scenario") or "").strip(),
            "repro": str(item.get("repro") or "").strip(),
        })
    verdict = str(obj.get("verdict") or ("issues_found" if norm_findings else "ok")).strip().lower()
    return {
        "verdict": verdict,
        "summary": str(obj.get("summary") or "").strip(),
        "findings": norm_findings,
    }, None


def aggregate_review_findings(
    reviewer_replies: dict[str, dict[str, Any]],
    profile: str,
    *,
    start_seq: int = 1,
    id_prefix: str = "F",
    max_k: int | None = None,
    tree_sha: str | None = None,
    phase: str = "code",
    round_num: int = 1,
) -> tuple[list[dict[str, Any]], int, int]:
    """Combine parsed replies, assign monotonic IDs, and apply deterministic K cap per reviewer.

    Returns (combined_findings, truncated_total, next_seq).
    """
    cap = max_k if (max_k is not None and max_k > 0) else st.PROFILE_K.get(profile, 5)
    combined: list[dict[str, Any]] = []
    truncated_total = 0
    seq = max(1, int(start_seq))
    for slot in sorted(reviewer_replies):
        rep = reviewer_replies[slot]
        if rep.get("status") != "OK":
            continue
        items, trunc = policy.truncate_findings(list(rep.get("findings") or []), cap)
        truncated_total += trunc
        for item in items:
            row = dict(item)
            row["id"] = f"{id_prefix}{seq}"
            row["phase"] = phase
            row["round"] = round_num
            if tree_sha:
                row["tree_sha"] = tree_sha
            seq += 1
            combined.append(row)
    return combined, truncated_total, seq


def render_final_report(
    slice_state: dict[str, Any],
    branch_budget: dict[str, Any],
    *,
    commit_sha: str | None = None,
    roles: dict[str, Any] | None = None,
) -> str:
    """Render the mandatory 6-section honest final report."""
    contract = slice_state.get("contract") or {}
    verify = slice_state.get("verify") or {}
    rev = slice_state.get("review") or {}
    plan_rev = slice_state.get("plan_review") or {}
    disps = slice_state.get("dispositions") or {}
    cost = slice_state.get("cost") or {}
    approvals = list(slice_state.get("approvals") or [])
    profile = slice_state.get("effective_profile", "standard")
    max_k = resolve_k_cap(profile, roles)

    lines: list[str] = [f"# Dev-Loop v5 Report — `{slice_state.get('slice_id')}`", ""]

    # 1. Contract & Outcome
    lines.append("## 1. Contract & Outcome")
    lines.append(f"- **Goal**: {contract.get('goal') or '(none)'}")
    lines.append(f"- **Profile**: `{profile}` (requested: `{contract.get('requested_profile', 'standard')}`)")
    if reasons := slice_state.get("profile_reasons"):
        lines.append(f"- **Profile notes**: {'; '.join(reasons)}")
    if mech := contract.get("mechanism"):
        lines.append(f"- **Mechanism**: {mech}")
    if ngs := contract.get("non_goals"):
        lines.append("- **Non-goals**: " + " | ".join(ngs))
    lines.append(f"- **Branch / Base -> Commit**: `{slice_state.get('branch')}` | `{str(slice_state.get('base_sha') or '')[:10]}` -> `{str(commit_sha or slice_state.get('commit_sha') or 'uncommitted')[:10]}`")
    if approvals:
        lines.append("- **Human Approvals**:")
        for ap in approvals:
            lines.append(f"  - `{ap.get('kind')}` on `{ap.get('target')}` — \"{ap.get('user_said')}\"")
    lines.append("")

    # 2. Verified Surface
    lines.append("## 2. Verified Surface")
    v_results = list(verify.get("results") or [])
    if v_results:
        for r in v_results:
            tag = "PASS" if r.get("ok") else "FAIL"
            lines.append(f"- `[{tag}]` **{r.get('kind')}:{r.get('name')}** (`rc={r.get('rc')}`, `{r.get('elapsed_s', 0.0):.2f}s`): `{r.get('cmd')}`")
    else:
        lines.append("- (no deterministic checks executed)")
    if red_base := slice_state.get("red_baseline"):
        for rb in red_base:
            lines.append(f"- `[RED-BASE]` **{rb.get('id')}** (`rc={rb.get('rc')}` on base+tests): `{rb.get('cmd')}`")
    lines.append("")

    # 3. Specimens (show:)
    lines.append("## 3. Specimens (`show:`)")
    specimens = list(verify.get("specimens") or [])
    if specimens:
        for sp in specimens:
            lines.append(f"### `{sp.get('id')}` (`rc={sp.get('rc')}`, `{sp.get('elapsed_s', 0.0):.2f}s`): `{sp.get('cmd')}`")
            lines.append("```text")
            lines.append(str(sp.get("output") or "(no output)"))
            lines.append("```")
    else:
        lines.append("- None configured for this slice.")
    lines.append("")

    # 4. Review & Dispositions (all rounds preserved; rejected & unaddressed pinned at top!)
    lines.append("## 4. Review & Dispositions")
    rev_mode = rev.get("mode") or "cli"
    rev_reviewers = rev.get("reviewers") or {}
    if rev_reviewers:
        r_desc = []
        for slot, rinfo in sorted(rev_reviewers.items()):
            tag = " [same-family blind]" if rinfo.get("same_family_blind") else ""
            r_desc.append(f"`{slot}`={rinfo.get('family')}/{rinfo.get('model') or '?'}{tag} ({rinfo.get('status')})")
        lines.append(f"- **Code Reviewers (`{rev_mode}`)**: " + ", ".join(r_desc))
    if plan_rev.get("status") and plan_rev.get("status") != "NOT_STARTED":
        p_findings = list(plan_rev.get("findings") or [])
        lines.append(f"- **Plan Review**: `{plan_rev.get('status')}` ({len(p_findings)} finding(s))")

    findings = st.all_findings(slice_state, phase="code")
    pinned: list[tuple[dict[str, Any], dict[str, Any] | None]] = []
    adopted: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for f in findings:
        d = disps.get(str(f.get("id") or ""))
        if d and d.get("action") == "adopt":
            adopted.append((f, d))
        else:
            pinned.append((f, d))
    if pinned:
        lines.append("### Rejected / Unaddressed Findings (Pinned)")
        for f, d in pinned:
            action = d.get("action") if d else "defer (default)"
            reason = f" [{d.get('reason')}]" if d and d.get("reason") else ""
            note = f" — {d.get('note')}" if d and d.get("note") else ""
            loc = f"{f.get('file')}:{f.get('line')}" if f.get("line") else (f.get("file") or "general")
            lines.append(f"- **`{f.get('id')}` [{f.get('severity')}] ({loc})** — {action}{reason}{note}")
            lines.append(f"  - Summary: {f.get('summary')}")
            if scen := f.get("failure_scenario"):
                lines.append(f"  - Failure scenario: {scen}")
            if rep := f.get("repro"):
                lines.append(f"  - Repro note: {rep}")
    if adopted:
        lines.append("### Adopted Findings")
        for f, d in adopted:
            note = f" — {d.get('note')}" if d.get("note") else ""
            lines.append(f"- `{f.get('id')}` [{f.get('severity')}] {f.get('summary')}{note}")
    if not findings:
        lines.append(f"- Review status: `{rev.get('status', 'NOT_STARTED')}` (0 findings recorded).")
    trunc_total = int(rev.get("truncated_count") or 0) + sum(
        int(h.get("truncated_count") or 0)
        for h in (slice_state.get("review_history") or [])
        if (h.get("phase") or "code") == "code"
    )
    if trunc_total:
        lines.append(f"- Truncated {trunc_total} lower-priority finding(s) by profile K cap (`K={max_k}`).")
    lines.append("")

    # 5. Unverified Surface (mandatory honesty section)
    lines.append("## 5. Unverified Surface")
    unverified: list[str] = []
    rev_status = rev.get("status", "NOT_STARTED")
    if rev_status == "NOT_STARTED" and profile == "smoke":
        unverified.append("LLM review skipped (`smoke`/L0 profile).")
    elif rev_status == "SKIPPED_QUOTA":
        unverified.append(f"LLM review skipped due to quota/availability: {rev.get('skipped_reason') or 'no eligible family'}.")
    elif rev_status != "COMPLETED":
        unverified.append(f"LLM review not completed (`status={rev_status}`).")
    if rev_mode == "external" and rev_status == "COMPLETED":
        unverified.append("Review executed in `--mode external` (replies supplied via host/external files rather than isolated CLI).")
    if st.has_approval(slice_state, "review"):
        unverified.append("Strict (L2) review quorum or skip was waived via explicit human `approve --kind review`.")
    for slot, rinfo in sorted(rev_reviewers.items()):
        if rinfo.get("status") != "OK":
            unverified.append(f"Reviewer `{slot}` ({rinfo.get('family')}) absent/failed: `{rinfo.get('status')}` ({rinfo.get('error') or 'no detail'}).")
        elif rinfo.get("same_family_blind"):
            unverified.append(f"Reviewer `{slot}` ({rinfo.get('family')}/{rinfo.get('model') or '?'}) ran as fresh-context same-family blind second reviewer.")
    if rev_status == "COMPLETED" and verify.get("tree_sha") and rev.get("tree_sha") and verify.get("tree_sha") != rev.get("tree_sha"):
        unverified.append("Post-review edits verified by deterministic tests only (no second review round; accepted L1 risk).")
    if specimens:
        unverified.append(f"{len(specimens)} `show:` specimen check(s) rely on human inspection (exit codes advisory only).")
    if pinned:
        unverified.append(f"{len(pinned)} finding(s) rejected or deferred (see Section 4).")
    examiner = verify.get("examiner_changes") or {}
    ex_any = list(examiner.get("config_changed") or []) + list(examiner.get("modified_or_renamed") or []) + list(examiner.get("deleted_tests") or [])
    if ex_any:
        label = "Examiner/test files modified (disclosed"
        label += " to reviewers" if rev_status == "COMPLETED" else ", NOT LLM-reviewed"
        label += "): " + ", ".join(f"`{p}`" for p in sorted(set(ex_any)))
        unverified.append(label)
    if del_reasons := slice_state.get("deleted_test_reasons"):
        for p, rsn in sorted(del_reasons.items()):
            unverified.append(f"Deleted existing test `{p}` — reason: {rsn}")
    if audits := verify.get("suppression_audits"):
        unverified.append(f"{len(audits)} multi-language/comment audit marker(s) flagged in diff.")
    if not unverified:
        unverified.append("No unverified gaps detected beyond standard test coverage bounds.")
    for item in unverified:
        lines.append(f"- {item}")
    lines.append("")

    # 6. Cost & Branch Budget
    lines.append("## 6. Cost & Branch Budget")
    lines.append(
        f"- **This slice**: verify runs={cost.get('verify_runs', 0)}, "
        f"review jobs={cost.get('review_jobs', 0)}, "
        f"reviewer time={float(cost.get('reviewer_seconds', 0.0)):.1f}s"
    )
    lines.append(
        f"- **Branch cumulative (`{slice_state.get('branch')}`)**: "
        f"slices={branch_budget.get('slices_completed', 0)}, "
        f"review jobs={branch_budget.get('review_jobs', 0)}, "
        f"reviewer time={float(branch_budget.get('reviewer_seconds', 0.0)):.1f}s"
    )
    return "\n".join(lines) + "\n"


def render_status_handoff(
    slice_state: dict[str, Any],
    branch_budget: dict[str, Any],
    *,
    cli_cmd: str = "python3 scripts/loop.py",
    strict_delta_required: bool = False,
) -> dict[str, Any]:
    """Build compact status + handoff payload for `status` (replaces separate `handoff` command)."""
    contract = slice_state.get("contract") or {}
    verify = slice_state.get("verify") or {}
    rev = slice_state.get("review") or {}
    plan_rev = slice_state.get("plan_review") or {}
    nxt = st.next_step(slice_state, cli_cmd=cli_cmd, strict_delta_required=strict_delta_required)
    return {
        "slice_id": slice_state.get("slice_id"),
        "phase": slice_state.get("phase"),
        "pause_reason": slice_state.get("pause_reason"),
        "branch": slice_state.get("branch"),
        "base_sha": slice_state.get("base_sha"),
        "profile": slice_state.get("effective_profile"),
        "author_family": contract.get("author_family"),
        "goal": contract.get("goal"),
        "non_goals": contract.get("non_goals") or [],
        "verified": bool(verify.get("passed")),
        "verified_tree": verify.get("tree_sha"),
        "plan_review_status": plan_rev.get("status"),
        "review_status": rev.get("status"),
        "open_findings": len(st.all_findings(slice_state, phase="code")),
        "branch_budget": branch_budget,
        "next": nxt,
    }
