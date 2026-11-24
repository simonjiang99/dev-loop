# Independent Plan / Design Review Contract (P2)

> **READ-ONLY BOUNDARY**: Never modify, create, or delete repo files; never invoke `dev-loop` or spawn subagents.

## Context
- Job: `{{review_job_id}}` | Slot: `{{slot}}` | Scope: `{{review_scope}}`
- Task dir: `{{task_dir}}` (inspect `prd.md`, `design.md`, `implement.md`, `implement.jsonl`, `check.jsonl` against the real codebase at `{{base_sha}}`).
- Read pre-existing specs from base via `git show {{base_sha}}:<path>`.
{{base_review_md_block}}
## Required Finding Dispositions
{{required_findings_block}}
For `delta`, verify every required ID against the revised plan docs and flag newly introduced contract or risk flaws.

## Review Focus (Testable Contract Only — Not Implementation Details)
1. **Testable acceptance**: can every PRD acceptance criterion map to a concrete check command or verifiable E2E step? Flag vague or untestable criteria.
2. **Irreversible risks & failure modes**: flag missing rollback paths, destructive migrations, concurrency hazards, or broken security boundaries.
3. **Contract conflicts**: flag contradictions with existing codebase interfaces, callers, or base `.trellis/spec/` invariants.
4. **Skip noise**: do not critique prose style, formatting, speculative abstractions, or low-level code details best decided during implementation. Give one preferred revision per finding.
5. **Task size**. If independently verifiable subsystems are bundled and unlikely to converge within {{max_rounds}} code review rounds, raise one `Important` recommending queued task slices with acceptance checks anchored to the PRD and base contracts.
{{taste_block}}
## Output Format
Give a brief summary, then end with a fenced `json` block:

```json
{
  "dispositions": {},
  "new": [
    {
      "severity": "Important",
      "file": ".trellis/tasks/.../design.md",
      "line": 18,
      "summary": "Short title of the contract/risk flaw",
      "failure_scenario": "What fails during implementation or production if executed as planned",
      "fix": "Single preferred concrete revision"
    }
  ]
}
```
Allowed `severity`: `Blocker`, `Important`, `Nit`, `Pre-existing`. Allowed disposition `status`: `fixed`, `still_open`, `withdrawn`.
