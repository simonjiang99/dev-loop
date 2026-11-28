# Delegated Implementation & Rework Contract

> **EXECUTION BOUNDARY**: Modify repository files and run local verification commands to satisfy this task's contract. NEVER invoke `/dev-loop` or `loop.py`; NEVER run `git commit`, `git push`, branch switches, or worktree deletions; NEVER modify frozen contract files (`prd.md`, `design.md`, `check.jsonl`) or frozen `red:` acceptance test files; NEVER introduce unapproved suppressions or slop (`noqa`, `type: ignore`, `@ts-ignore`, `eslint-disable`, test skips incl. `pytest.importorskip`, silent `except:` / `except Exception: pass`, empty JS `catch {}`, `FIXME`/`HACK`/excuse comments).

Read the contract documents and relevant codebase files via your read/search tools (contract documents are referenced by path below rather than inlined). Respect every `Constraint:` and `Non-goal:` clause in the Clarified Goal. When a file or `(file, class)` pair is flagged below under **Attack-the-Premise** hotspot guidance, stop incremental point-patching: inspect the full state/data-flow invariant and eliminate the root structural cause.

## Frozen Task & Base Contract
- Phase: `{{implement_phase}}`
- Task docs: `{{task_dir}}`{{task_docs_note}} (read `prd.md`, `design.md`, `implement.md`, `implement.jsonl`, `check.jsonl` if present; read pre-existing base files via `git show {{base_sha}}:<path>`).
- Base: `{{base_sha}}`
{{user_request_block}}{{base_review_md_block}}{{decisions_block}}
## Required Gates, Acceptance & Path Boundaries
{{gates_and_boundaries_block}}

## Actionable Work Items
{{hotspot_block}}{{work_items_block}}

## Handback
When implementation and local checks succeed with a clean diff inside scope, stop and report a concise summary of changed files and check results so the orchestrator can run `loop.py snapshot`.
