---
name: dev-loop
description: Standardized T3 Code multi-agent development loop (grill-me -> plan -> P2 risk gate -> implement -> verified snapshot -> heterogeneous cross-model review + council -> idempotent finish-task) with quota gating and sleep/wake resume. Invoke explicitly via /dev-loop.
disable-model-invocation: true
---

# Dev-Loop v4

Use ONLY when explicitly invoked (`/dev-loop`). Delegated reviewers MUST NEVER activate this skill.

- Engine: `python3 ~/.config/magpie/library/skills/dev-loop/scripts/loop.py` (run `loop.py <subcmd> --help` for full flags).
- Config (read-only during a run): `~/.config/magpie/library/skills/dev-loop/roles.json`.

## Invocation & Risk

- Forward explicit `/dev-loop` flags to `loop.py start`. Stop before `start` on any unrecognized flag and show the correct syntax (e.g. `--risk high`, not `--risk-high`).
- **Normalize user intent**: NEVER pass raw/verbatim user chat words to `--goal`, subagent prompts, or `delegate_task` briefs. Rewrite intent (plus `/grill-me` clarifications) into one atomic clause per line (`Goal:`, `Req:`, `Constraint:`, `Non-goal:`) without inventing scope, and pass via `--goal -` or `--goal "<clarified goal>"`.
- **Contract modes** (zero `.trellis/` or `.gitignore` setup needed for native repos):
  - **dir**: `--task-dir .devloop/tasks/<slug>` (`finish_mode=native`, `implement.md` optional) or `.trellis/tasks/<slug>` (`finish_mode=trellis`).
  - **ephemeral**: `--ephemeral --task-dir <slug>` writes docs under `.devloop/.runtime/tasks/<slug>/` and produces 1 clean product commit with zero `.devloop/` files.
  - **goal lightweight**: `--goal "<clarified goal>"` without `--task-dir` (optional repeatable `--accept "<red:|pass: ...>"`), normal risk only, single task, no `--queue`.
- **Default risk** (when `--risk` is omitted, state chosen risk and 1-line reason at kickoff; choose `high` if any apply, else `normal`):
  1. Persistent data format compatibility, migration, or backup/restore
  2. Auth, access control, or a security boundary
  3. Deployment, CI, or an external network entry point
  4. Firmware, hardware, or irreversible device operations
  5. A greenfield repo or three or more independent subsystems
- Use each job's `target` exactly as returned by `loop.py`.

## P1 Plan & Acceptance

- Binding contract: `prd.md`, `design.md`, `check.jsonl` (`implement.md`/`implement.jsonl` are implementer notes). Include a compact **Localization Map** (`Entrypoints & Call Chain` with `path:symbol`, callers/callees, and `Invariants`) in `design.md`.
- For `finish_mode=trellis` tasks with `design.md` or `--risk high`: write `implement.md`, curate `implement.jsonl`/`check.jsonl`, and run `task.py validate` with `TRELLIS_CONTEXT_ID=<owner_thread>`.
- Put executable acceptance in `prd.md` as a fenced ```` ```acceptance ```` block (required for `--risk high`; or `--accept` in goal mode):
  - `red: tests/test_x.py::test_new [more nodeids]` (must fail at base by assertion or missing repo target symbol, pass on candidate; untracked test files matching test globs are allowed at `start`)
  - `pass: <shell cmd>` (must exit 0 on candidate)
- Repo gates live in `.devloop/manifest.json` (read from `base_sha`): `gate` (`[{"name","cmd"}]`), `verify` (`[{"name","cmd","covers":[...],"artifacts":[...]}]` writing files under `$DEVLOOP_ARTIFACT_DIR`), `protect` globs, `suppressions.allow` (`[{"rule","paths","reason"}]`).
- Pre-authorize planned sensitive edits with `--sensitive-scope <path-or-anchored-glob>` or a fenced ```` ```sensitive_scope ```` block in `prd.md`/`design.md` (exact paths required for migrations).
- Slice independently verifiable subsystems into queued tasks with `--queue <dir1,dir2,...>` and `--max-tasks <N>`.

## Flow & Action Dispatch

`[P0 /grill-me -> P1 plan] -> start -> [P2] -> [implement] -> snapshot -> [delegate_task] -> ingest -> finish-task -> finish-run`

Mutating commands return the next action. Call `loop.py next --run <id>` after plan edits or compaction; use `--peek` for read-only status.

| Action | Orchestrator Action |
|---|---|
| `start` | Ensure feature branch (never `main`/`master`), no unrelated dirty files, call `orchestrator_capabilities` once per thread, then run `loop.py start [--task-dir <dir> \| --ephemeral --task-dir <slug>] --goal "<clarified goal>" [--accept "..."] --owner-thread <tid> --orchestrator-family <gemini\|claude\|gpt>`. |
| `REVIEW` | For each job in `jobs`, dispatch `delegate_task(mode:"async", role:"review", isolation:"shared", target:job.target, clientRequestId:job.client_request_id)` (omit `runtimeMode` or pass `"inherit"`) with brief `"Read <job.prompt_path> and follow it strictly. Return your response directly without modifying any files."`. Save each raw reply verbatim to `job.reply_path`, then run `loop.py ingest --run <id>`. |
| `AWAIT_REPLIES` | Wait for remaining delegates (or idempotently re-dispatch with identical `client_request_id`, `prompt_path`, `target`), save replies to `reply_path`, then `loop.py ingest --run <id>`. |
| `FIX_PREFLIGHT` | Fix reported `problems`, then run `loop.py next --run <id>`. |
| `REVISE_PLAN` | Address blocking P2 findings in contract docs (or `loop.py defer --run <id> --id <ID> --verify "<cmd>"` on an open non-locked finding), then `loop.py next --run <id>`. |
| `SPLIT_TASK` | Create 2–3 child task dirs (`prd.md` + `task.json` with `"parent"`) and run `loop.py split --run <id> --children <d1,d2[,d3]>`, or `loop.py split --run <id> --decline --reason "<why>"`. |
| `IMPLEMENT` / `REWORK` | If `finish_mode == "trellis"`, run `TRELLIS_CONTEXT_ID=<owner_thread> python3 ./.trellis/scripts/task.py start <task>`. Implement plan/findings (if `implementer_mode == "delegate"`, dispatch `delegate_task(mode:"async", role:"implementation", isolation:"shared", target:implementer.target, clientRequestId:client_request_id)` with brief `"Read <prompt_path> and follow it strictly. Implement the changes and run local checks without committing or invoking dev-loop."`). Then run `loop.py snapshot --run <id> --actor-family <fam> [--check "<cmd>"] [--attest "<concise claim>"]`. |
| `FIX_CHECKS` | Inspect logs under returned `dir`, fix failures/harness/suppressions (or re-verify after `HOOK_MODIFIED_TREE_REVERIFY` auto-reset), and re-run `loop.py snapshot` (pass `--request-approval` only when a genuine human exception is needed; release an invalid ad-hoc `--check` listed in `droppable` via `loop.py approve --run <id> --target drop-check:<hash>/implementer --user-said "<quote>"`). |
| `SLEEP` (exit `10`) | Register one-shot `schedule_task(type:"once", runAt:schedule.runAt, bindToCurrentThread:true)` with `schedule.prompt` (optional backup at `schedule.fallbackRunAt`), post 1-line status, and end turn. On wake: `loop.py wake --run <id> --gen <g> --owner-thread <tid>` (`STALE_NOOP` -> exit quietly). |
| `FINISH_TASK` | Run `loop.py finish-task --run <id> --title "<title>" --summary "<summary>"`. |
| `START_NEXT` | Run `loop.py start --run <id> --task-dir <next_dir>` (include `--ephemeral` for ephemeral slugs; prefer `freshSession: true`). |
| `STOPPED_WITH_EVIDENCE` | Terminal (not PASS). Report in 1 line and run `loop.py finish-run --run <id>`. |
| `NEEDS_DECISION` (exit `20`) | Present `decision_card` in the 3-line Tier 2 format (hard stops only: harness drift, suppressions, protected paths, irreversible plan risk); record chosen option via ONE batched `loop.py approve --run <id> --target <t1,t2,...> --user-said "<quote>"` using the card's ready command. |
| `FINISH_RUN` | Run `loop.py finish-run --run <id>` (use `--orphan` from a surviving worktree if a linked worktree was deleted). |
| `TIER2_*` / exit `20`/`30` | Escalate in Tier 2 format. |

## Disputing & Decision Ledger

- Dispute with objective evidence only: `loop.py dispute --run <id> --id <ID> --evidence "<claim>" [--check "<cmd>"] [--cite <path[:a[-b]]>]` (prose alone is rejected).
- Record persistent project review guidance before `start`: `loop.py ledger add --kind do|dont|waive_class --text "..." [--glob <exact-path>] [--class <c>]` (commit before `start` for `waive_class` to apply).

## Hard Boundaries

- Never edit `roles.json` mid-run; never run `magpie quota reset`; never `git push`, merge to `main`, or delete branches automatically.
- Keep product files and the plan frozen during human gates; never self-close reviewer findings or vote in a council.
- Never forward raw user chat words to `--goal`, subagents, or delegates; never pass `runtimeMode: "approval-required"` on `delegate_task` unless explicitly requested.
- Never edit frozen contract docs or frozen `red:` acceptance files after freeze; pass `--actor-family` accurately on `snapshot`.
- Delegated error circuit-breaker: `401`/`402` -> stop target and escalate; `429` -> retry once, second `429` -> halt.
- Avoid duplicating the full gate suite right before `snapshot`; keep `--attest` claims concise (reviewers see them as unverified).

## Tier 2 / Decision Card Format

Interrupt the user ONLY for `NEEDS_DECISION`, initial `/grill-me`, auth/push/reset, `HOOK_MODIFIED_TREE`, `WALL_TIME_EXCEEDED`, `TAMPERED_WORKTREE`, or quota error/low balance/wait > 6h. Keep it to 3 lines:
- **卡点**：1 句话说明阻塞阶段与原因
- **关键证据**：文件/行号/报错摘要/额度状态
- **选项与推荐**：给出明确选项 + 首选推荐（列出可一次性批准的 targets），让用户简短回复即可继续
