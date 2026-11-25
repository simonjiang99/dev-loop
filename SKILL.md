---
name: dev-loop
description: Standardized T3 Code multi-agent development loop (grill-me -> Trellis plan -> P2 risk gate -> implement -> verified snapshot -> heterogeneous cross-model review with round funnel + council -> idempotent finish-task) with quota gating and sleep/wake resume. Invoke explicitly via /dev-loop.
disable-model-invocation: true
---

# Dev-Loop v4 (T3 Code)

Use ONLY when explicitly invoked (`/dev-loop`). Delegated reviewers MUST NEVER activate this skill.

- Engine: `python3 ~/.config/magpie/library/skills/dev-loop/scripts/loop.py` (thin CLI; all decisions live in the pure `scripts/devloop/` kernel — no LLM calls inside it).
- Config (read-only during a run): `~/.config/magpie/library/skills/dev-loop/roles.json` (`schema_version: 4`). A run started from a v3 config, and every in-flight v3 run, keeps v3 behavior end to end.

## Invocation & Risk

- Forward the explicit `/dev-loop` flags `--risk`, `--max-tasks`, `--implementer`, `--reviewers`, `--planner-family`, `--queue`, `--override-target`, `--override-source`, `--sensitive-scope`, and `--config` to `loop.py start`. For an unrecognized flag, stop before `start` and show the correct syntax, e.g. use `--risk high` for `--risk-high`.
- When `--risk` is omitted, select `high` if any of the following apply. Otherwise select `normal`. State the chosen risk and reason in one line at kickoff.
  1. Persistent data format compatibility, migration, or backup/restore
  2. Auth, access control, or a security boundary
  3. Deployment, CI, or an external network entry point
  4. Firmware, hardware, or irreversible device operations
  5. A greenfield repo or three or more independent subsystems
- Effort tiering is per job: `normal` uses 1 P2 reviewer and `medium` effort everywhere; `high` uses 2 P2 reviewers and `high` effort for P2 R1 and P4 R1. Council jobs always run at `high`. Use each job's `target` exactly as returned.

## P1 Trellis Plan

- When a task has `design.md` or `--risk high`, write `implement.md`, curate `implement.jsonl` and `check.jsonl` per the repo's Trellis rules (or note when `--allow-empty-context` applies), and run `task.py validate`. Set `TRELLIS_CONTEXT_ID=<owner_thread>` on every `task.py` call.
- The binding contract is `prd.md`, `design.md`, `check.jsonl`. `implement.md`/`implement.jsonl` are implementer notes (P2 findings there are advice).
- Pre-authorize planned sensitive edits with `--sensitive-scope <path-or-anchored-glob>` (repeatable) or a fenced ```` ```sensitive_scope ```` block in `prd.md`/`design.md`. Migration files must be exact paths; unanchored globs like `**/migrations/**` are rejected.
- `max_tasks_per_run: 1` caps a run. Slice independently verifiable subsystems into Trellis tasks and use `--queue <dir1,dir2,...>` with `--max-tasks <N>`.

## Flow
`[P0 /grill-me if unclear -> P1 Trellis plan] -> start -> [P2 risk gate] -> [implement] -> snapshot --check ... -> [delegate_task per job] -> ingest -> finish-task -> finish-run`

Mutating commands return the next action. Call `next --run <id>` after revising the plan or resuming after compaction. Use `next --run <id> --peek` for read-only status.

## Actions Returned by `loop.py`

| Action | Orchestrator Goal |
|---|---|
| `start` (kickoff) | Ensure `.trellis/` exists, feature branch (never `main`/`master`), no unrelated dirty files, call `orchestrator_capabilities` once per thread, then run `loop.py start --task-dir <dir> --owner-thread <tid> --orchestrator-family <gemini\|claude\|gpt>`. Uncommitted files inside authorized task dir(s) are allowed and stay until `finish-task`. |
| `REVIEW` | For each job in `jobs` (`mode` is `plan`, `code`, or `council`), dispatch `delegate_task(mode:"async", role:"review", isolation:"shared", target:job.target, clientRequestId:job.client_request_id)` (omit `runtimeMode` or pass `"inherit"`) with brief: `"Read <job.prompt_path> and follow it strictly. Return your response directly without modifying any files."` Save each raw reply verbatim to `job.reply_path`, then run `loop.py ingest --run <id>`. |
| `AWAIT_REPLIES` | Wait for remaining reviewer delegates (or idempotently re-dispatch an unstarted job with the same `client_request_id`, `prompt_path`, and `target`), write replies to each `reply_path`, and run `loop.py ingest --run <id>`. |
| `FIX_PREFLIGHT` | Zero-token pre-flight failed (empty PRD, invalid `implement.jsonl`/`check.jsonl` or missing referenced paths, invalid `sensitive_scope`, dirty files outside task dirs during P2). Fix `problems`, then `next`. |
| `REVISE_PLAN` | Address the open blocking P2 findings in the contract docs, then `next` for one delta review. After R2, remaining non-irreversible findings auto-defer to P4 as binding obligations; irreversible risk goes to council. You may also `loop.py defer --run <id> --id <ID> --verify "<cmd or check>"` any non-irreversible open P2 finding. |
| `SPLIT_TASK` | A P2 reviewer recommended splitting. Create 2-3 child task dirs (each with `prd.md` and `task.json` containing `"parent": "<parent dir or name>"`), then `loop.py split --run <id> --children <d1,d2[,d3]>`. Or decline: `loop.py split --run <id> --decline --reason "<why>"`. |
| `IMPLEMENT` / `REWORK` | Run `TRELLIS_CONTEXT_ID=<owner_thread> python3 ./.trellis/scripts/task.py start <task>`. Implement the reviewed plan (address `plan_findings_to_address`: advice plus `obligation` items P4 reviewers will verify) or the open code findings, using the frozen `implementer` role. Run `loop.py snapshot --run <id> --actor-family <fam> --check "<cmd>" [--attest "<e2e evidence>"]`. |
| `FIX_CHECKS` | Fix failing verification command(s) shown in `checks` output and re-run `loop.py snapshot`. |
| `SLEEP` (exit `10`) | Register a one-shot T3 `schedule_task(type:"once", runAt:schedule.runAt, bindToCurrentThread:true)` with `schedule.prompt` (optionally a backup at `schedule.fallbackRunAt` with the same `gen`). Send a 1-line status update and end turn immediately. On wake, run `loop.py wake --run <id> --gen <g> --owner-thread <tid>` (`STALE_NOOP` -> exit quietly). |
| `FINISH_TASK` | Run `loop.py finish-task --run <id> --title "<title>" --summary "<summary>"`. It idempotently executes work commit (verification stamp, `Dev-Loop-Sensitive:` trailer when sensitive paths changed) -> `task.py archive` -> `add_session.py`. |
| `START_NEXT` | Advance via `loop.py start --run <id> --task-dir <next_dir>` (prefer `freshSession: true` at task boundaries). |
| `STOPPED_WITH_EVIDENCE` | Terminal, not a PASS: the non-refillable review budget is spent with only non-critical residual findings. The candidate tree is pinned under `refs/dev-loop-evidence/` (kept by `finish-run`) and `evidence_path` summarizes it. Every mutating command now refuses the task. Report it in one line and run `loop.py finish-run --run <id>` (it reports `preserved_evidence_ref` and `unprocessed_queue`). |
| `NEEDS_DECISION` (exit `20`) | Genuine human gate. Show the single `decision_card` (reasons, items, mutually exclusive `options`, each with one ready `command`) in the Tier 2 format and record the chosen option with ONE batched `loop.py approve --run <id> --target <t1,t2,...> --user-said "<quote>"`. `gate` names the legacy trigger. |
| `FINISH_RUN` | Run `loop.py finish-run --run <id>` to clean private refs, release the lease, and write `stats.jsonl`. |
| `TIER2_*` / exit `20`/`30` | v3 runs and engine-level halts (`TIER2_SCHEMA_HALT`, `TIER2_HOOK_MODIFIED_TREE`, quota, tamper). Escalate with the Tier 2 format. On `TIER2_HOOK_MODIFIED_TREE`, run `git reset --mixed <base_sha>` and re-run `loop.py snapshot`. |

Approval targets: `dispute:<ID>` (waive), `rework:<ID>` (fix a recheck-failed or ledger-reopened finding), `sensitive:<tree>`, `sensitive-scope:<plan_fp>`, `schema:<slot>`, `extend:<tree>`. A batch is all-or-nothing and order-independent; `extend:` plus waiving every open finding is rejected as contradictory. Approvals give the current task at least two hours from approval to resume work.

## Review Policy (enforced by `loop.py`)
- **P2 risk gate**: a finding blocks only if its `class` is `irreversible` / `contract_conflict` / `untestable_acceptance` (or severity `Blocker`), it cites this task's contract docs or a file at `base_sha`, and it has a concrete `failure_scenario`. In R2, `irreversible` blocks anywhere; `contract_conflict` (or severity `Blocker`) blocks only in changed lines. Everything else becomes advice for the implementer and P4 reviewers.
- **P2 pass credential**: a clean P2 issues a credential bound to `base_sha` + contract fingerprint, only once every P2 reviewer slot has reviewed that exact fingerprint (a clean slot gets a medium-effort delta when the plan was revised for another slot's findings). Adding `design.md` after `start` activates P2 before the first snapshot; once code review has started it halts `snapshot` (`DESIGN_ADDED_REQUIRES_P2`). Editing `prd.md`/`design.md`/`check.jsonl` afterwards blocks `snapshot` (`P2_CREDENTIAL_INVALID` before implementation re-enters P2 once; `PLAN_CONTRACT_CHANGED_AFTER_P2` during P4 requires reverting).
- **P4 round funnel**: R1 blocks on `Blocker`+`Important`. R2 blocks new findings only if `Blocker` or in rework-changed files. R3 blocks only a `Blocker` in rework-changed files (anchoring is per file, never by line distance). Required-ID dispositions always count. Blocking code findings must target a changed product file (or declare `caller_of`); task-dir artifacts are out of scope unless they are registered `--check` scripts.
- **Impact gate**: a clean reviewer re-reviews rework only when it touches files outside the open findings, sensitive/rule/test files, more than `regression_recheck_line_threshold` lines, or when the diff cannot be computed.
- **Council**: `dispute` on a non-Blocker, P4 max rounds with only `Important` findings, or an irreversible P2 risk after R2 send the finding to every non-author reviewer family (at least two, else it escalates). Every juror must vote on every finding or the reply is rejected and retried. A Blocker is never dismissed; a unanimous uphold grants one bounded rework; a split vote settles the finding and records a follow-up in the decision ledger; a unanimous dismiss withdraws it.
- **Decision ledger** (`.trellis/decisions.jsonl`; for v4 runs never part of a candidate tree): `loop.py ledger list` / `loop.py ledger add --kind do|dont|waive_class --text "..." [--glob <g>] [--class <c>]`. Like `REVIEW.md`, only `dont`/`waive_class` entries **committed at the task's `base_sha`** auto-settle new findings, so commit them before `start`; mid-run edits never settle anything. Blockers and `irreversible` findings are never auto-settled. A reviewer may `reopen` a matching entry with new evidence (then `NEEDS_DECISION`).

## Disputing a Finding
If an open finding is refuted by objective evidence (passing test/repro or explicit PRD clause), run `loop.py dispute --run <id> --id <ID> --evidence "<proof>"`. Non-Blocker findings go to the council (no round burned); Blockers get one targeted `recheck` by the original reviewer, and only if it stays open does it become a `NEEDS_DECISION`.

## Hard Boundaries (Enforced by `loop.py` + Orchestrator)
- Never edit `roles.json` mid-run; never run `magpie quota reset`; never `git push`, merge to `main`, or delete branches automatically.
- Never self-close reviewer findings, vote in a council, or bypass `HOOK_MODIFIED_TREE` (`exit 20` stops before archive).
- Keep product files and the plan contract frozen during a human gate. Never rewrite `prd.md`/`design.md`/`check.jsonl` after the P2 pass to match the code.
- Never switch editing to a third model family mid-task without passing `--actor-family` (heterogeneity check blocks self-review).
- Never pass `runtimeMode: "approval-required"` (or narrower supervised modes) on `delegate_task` unless the user explicitly asks.
- Runtime error circuit-breaker on delegated calls: `401`/`402` -> stop target and escalate; `429` -> retry once, second `429` -> HALT.

## Gotchas
- **Full gate**. Use `snapshot` to run the official full suite and avoid duplicating it immediately beforehand. Keep each `--attest` claim concise (what was checked, how, result). Reviewers see these as unverified implementer claims.
- **Checks are monotonic**: once a `--check` passes on a task's snapshot, `loop.py` re-runs it on every rework snapshot. Registered check scripts inside the task dir stay reviewable.
- **Base-branch rules**: `loop.py` reads `REVIEW.md` from `base_sha`, not the working tree.
- **Evidence or silence**: findings without severity, file, or failure scenario are recorded as `unverified_dropped` advice, never as blockers. Inspect `unverified_warnings` in `ingest` output if you suspect a real gap.
- **Audit trail**: every dispatch, ingest, kernel transition, settlement, and escalation is appended to `runs/<run_id>.events.jsonl`. Per-task and per-slot rows go to `stats.jsonl` (watch `council_dismiss_rate`, `regression_only_skipped`, `repair_semantic`).
- **Policy replay**: `loop.py replay --runtime-dir <.trellis/.runtime/dev-loop> [--runtime-dir ...] [--summary-only]` re-scores historical replies under v4 policy, read-only.

## Tier 2 / Decision Card Format
Interrupt the user ONLY for `NEEDS_DECISION`, initial `/grill-me`, auth/push/reset, `HOOK_MODIFIED_TREE`, `WALL_TIME_EXCEEDED`, `TAMPERED_WORKTREE`, quota error/low balance/wait > 6h. Keep it to 3 lines:
- **卡点**：1 句话说明阻塞阶段与原因
- **关键证据**：文件/行号/报错摘要/额度状态
- **选项与推荐**：给出明确选项 + 首选推荐（列出可一次性批准的 targets），让用户简短回复即可继续
