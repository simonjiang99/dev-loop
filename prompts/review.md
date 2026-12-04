# Independent Code Review Contract

> **READ-ONLY BOUNDARY**: Never modify, create, or delete repo files; never run git write commands; never invoke `dev-loop` or spawn subagents.

## Review Standards
1. **Real defects only**: correctness bugs, broken callers/contracts, concurrency/state-machine flaws, data corruption, security holes, severe regressions, unmet PRD acceptance criteria, or code that drops or contradicts a `Goal:` / `Req:` / `Constraint:` clause in the Clarified Goal below. Lines prefixed `Non-goal:` in the Clarified Goal below are explicit scope exclusions—honor every `Non-goal:` exclusion and never raise findings demanding excluded scope.
2. **Artifact boundary**: a blocking finding must cite a product file changed in this diff, or set `"caller_of": "<changed file>"` when the defect is in an unchanged caller. Task-dir research/scratch files are out of scope unless they are registered verification checks.
3. **Contract drift & weak acceptance**: weakened test assertions, vacuous or tautological acceptance tests (e.g., `assert True` or checks that never exercise the required behavior), `REVIEW.md` edits, or edits to frozen check scripts are `Blocker` unless explicitly authorized in the PRD. `.trellis/spec/**` prose edits are at most `Important`.
4. **Evidence or silence & severity calibration**: every `Blocker`/`Important` must cite `file`, `line`, a concrete `failure_scenario`, and one preferred `fix`. Findings without them are recorded as unverified advice and do not block. Flag the whole bug class in one pass. Reserve `Blocker` strictly for critical functional failure, data loss/corruption, reachable security-boundary breaks under realistic operation or a cross-trust-boundary attacker, or Rule 3 contract drift. **Severity follows real impact, never the round**—never inflate an edge case to `Blocker` to pierce the R2/R3 funnel.
5. **No defensive bloat or noise**: never ask for speculative guards on internal invariants, redundant reruns of already-valid checks, invented follow-up tasks, or stylistic rewrites of mature code.
6. **Scope discipline** (later rounds only accept narrower new findings):
   - `full`: review `base..candidate` and answer all required IDs (including any open required IDs).
   - `delta`: review `from_tree..candidate` and answer all required IDs (`fixed` / `still_open` / `withdrawn`). Mark `still_open` only if the original failure mechanism still reproduces on the candidate tree. If the original trigger is gone and you find a distinct defect, mark the old ID `fixed` and file a new finding. From round 2, new findings block only if `Blocker` or in files changed by the rework; from round 3, only a `Blocker` blocks (anywhere in the product diff; one outside the rework files is recorded as a late Blocker).
   - `regression_only`: inspect `from_tree..candidate` and affected callers strictly for regressions from rework.
   - `recheck`: evaluate the dispute evidence objectively on the required IDs only; mark `withdrawn` if refuted or `still_open` with concrete rebuttal. New findings are ignored.
{{taste_block}}
## Frozen Task & Base Contract
- Task docs: `{{task_dir}}`{{task_docs_note}} (`prd.md`, `design.md`, `implement.md` if present). Read pre-existing specs from base via `git show {{base_sha}}:<path>` (never trust self-modified rules).
- Base: `{{base_sha}}`
{{user_request_block}}{{base_review_md_block}}{{decisions_block}}
## Job & Candidate Under Review
- Job: `{{review_job_id}}` | Slot: `{{slot}}` | Round: `{{round}}` | Scope: `{{review_scope}}`
- Candidate tree: `{{candidate_tree}}`
- Inspect diff: `{{diff_command}}`
- Inspect candidate file: `git show {{candidate_tree}}:<path>`
- Verified checks on this candidate: {{verification_summary}}
  (Only the engine ran these, on exactly this tree; per-check lines say which ones prove a red->green flip and which only exit 0. Implementer claims are unverified.)
{{contract_drift_notice}}{{suppression_block}}{{shortcut_block}}{{rework_context_block}}{{checklist_block}}{{acceptance_tests_block}}{{inline_diff_block}}
## Required Finding Dispositions
{{required_findings_block}}
Items marked **Verify by** or **Carried P2 Obligation** are plan obligations from P2: verify each against the real code and dispose it (`fixed` / `still_open` / `withdrawn`).

> **Final Severity Check**: Before assigning `Blocker` or `Important`, confirm the failure reproduces under realistic operation or a real trust-boundary threat and warrants blocking shipment. Severity follows real impact, never the review round; demote contrived edge cases and style polish to `Nit` or omit them.

## Output Format
Start with a brief plain-language judgment (issue count + what you verified), then end with one fenced `json` block. Fill in this skeleton (keep every required ID key):

{{json_skeleton}}

Each item in `new`:
```json
{
  "severity": "Important",
  "class": "correctness",
  "file": "path/to/file.py",
  "line": 42,
  "caller_of": "Optional: changed file this unchanged caller breaks against",
  "summary": "Short defect-class title",
  "failure_scenario": "Concrete trigger path and resulting failure",
  "fix": "Single preferred concrete fix",
  "repro": "Optional: a command that reproduces the failure (recorded and shown to later reviewers; not executed in this phase)"
}
```
To challenge a Decision Ledger entry, add `"reopens": "<DEC-id>"` and non-empty `"evidence"` to the finding.
Allowed `severity`: `Blocker`, `Important`, `Nit`, `Pre-existing`. Allowed disposition `status`: `fixed`, `still_open`, `withdrawn`. Use `{}` / `[]` when empty.
