# Independent Plan Risk Gate Contract (P2)

> **READ-ONLY BOUNDARY**: Never modify, create, or delete repo files; never invoke `dev-loop` or spawn subagents.

## What This Gate Blocks On (and Nothing Else)
The binding contract is `prd.md`, `design.md`, `check.jsonl`. `implement.md` / `implement.jsonl` are the implementer's notes: a finding whose `file` is one of them is advice and never blocks, even if its `evidence_ref` cites code.
A finding blocks only when ALL hold:
1. `class` is `irreversible` (data loss, destructive migration, no rollback, or broken security boundary under realistic operation or realistic threat model), `contract_conflict` (contradicts existing interfaces, callers, or base `.trellis/spec/` invariants), or `untestable_acceptance` (an acceptance criterion with no concrete check command or verifiable E2E step) — or `severity` is `Blocker` (reserved for critical impact under realistic operation or cross-trust-boundary threats; never inflate edge cases to `Blocker` to bypass delta/round limits).
2. `file` or `evidence_ref` (`path:line`) points to this task's contract docs, a file that exists at `{{base_sha}}`, or a line of the Clarified Goal below as `user_request:<line>`. Never cite sibling or parent task dirs (`.trellis/tasks/*`, `.devloop/tasks/*`, `.devloop/.runtime/*`).
   A plan that drops or contradicts a `Goal:` / `Req:` / `Constraint:` clause in the Clarified Goal below is a `contract_conflict` with `evidence_ref: "user_request:<line>"`; it blocks in every round, also outside the R2 delta. Lines prefixed `Non-goal:` in the Clarified Goal below are explicit scope exclusions—honor every `Non-goal:` exclusion and never raise blocking findings demanding excluded scope.
3. `failure_scenario` states what concretely fails in implementation or production.
4. In `delta`, a NEW non-`irreversible` finding additionally needs `class` `contract_conflict` (or `Blocker`) and an anchor on a line changed since R1 (±2 lines), unless it is a `contract_conflict` anchored on `user_request:<line>`. `irreversible` risks block wherever they are found.

An `untestable_acceptance` finding MUST carry `verify_by` (the command or concrete P4 check that would prove it).

**Acceptance syntax** the engine executes (in `prd.md`): a fenced ```` ```acceptance ```` block with `red: <pytest nodeid>...` lines (each `path::test`, must FAIL by assertion or missing repo target symbol at base and pass on the candidate) and `pass: <shell command>` lines (must exit 0 on the candidate). High-risk tasks require one. Missing, vacuous, or unverifiable acceptance is `untestable_acceptance`.

Everything else (test-plan detail, prose, style, process, speculative risks) is non-blocking advice with the matching `class` (`test_gap`, `doc_sync`, `style_nit`, `process_meta`, ...). Omit non-substantive nitpicks instead of flooding P4 checklists; keep only genuine implementation or verification risks, and add `verify_by` (a command or concrete P4 check) when the risk is best verified against real code.

**Task size**: if independently verifiable subsystems are bundled and unlikely to converge within {{max_rounds}} code review rounds, do NOT file findings against parent docs. Return a `split` recommendation of 2-3 slices, each with its own acceptance criteria.
{{taste_block}}
## Frozen Task & Base Contract
- Task dir: `{{task_dir}}`{{task_docs_note}} (inspect `prd.md`, `design.md`, `implement.md`, `implement.jsonl`, `check.jsonl` against the real codebase at `{{base_sha}}`).
- Read pre-existing specs from base via `git show {{base_sha}}:<path>`.
{{user_request_block}}{{base_review_md_block}}{{decisions_block}}
## Job & Plan Snapshot Under Review
- Job: `{{review_job_id}}` | Slot: `{{slot}}` | Round: `{{round}}` | Scope: `{{review_scope}}`
{{acceptance_tests_block}}{{inline_diff_block}}
## Required Finding Dispositions
{{required_findings_block}}
For `delta`, verify every required ID against the revised plan docs. Only raise a NEW finding if it is introduced by the changes shown above (except `irreversible` risks, which block anywhere).

> **Final Severity Check**: Before marking `Blocker`, `irreversible`, or blocking `Important`, confirm the risk is reachable under realistic operation or a real trust-boundary threat and cannot safely wait for implementation. Severity follows real impact, never the review round; omit non-substantive nitpicks.

## Output Format
Give a brief summary, then end with one fenced `json` block. Fill in this skeleton:

{{json_skeleton}}

Each item in `new`:
```json
{
  "severity": "Blocker|Important|Nit",
  "class": "irreversible|contract_conflict|untestable_acceptance|correctness|security|regression|scope_split|test_gap|doc_sync|style_nit|performance|process_meta",
  "file": "{{task_dir}}/design.md",
  "line": 18,
  "evidence_ref": "src/existing_caller.py:42",
  "summary": "Short title of the contract/risk flaw",
  "failure_scenario": "What fails during implementation or production if executed as planned",
  "fix": "Single preferred concrete revision",
  "verify_by": "Optional: command or P4 check that proves it is handled"
}
```
Optional top-level `"split": {"reason": "...", "slices": [{"name": "...", "acceptance": "..."}]}`.
Allowed `severity`: `Blocker`, `Important`, `Nit`, `Pre-existing`. Allowed disposition `status`: `fixed`, `still_open`, `withdrawn`.
