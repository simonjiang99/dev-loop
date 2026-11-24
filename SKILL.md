---
name: dev-loop
description: Standardized T3 Code multi-agent development loop (grill-me -> Trellis plan -> implement -> verified snapshot -> heterogeneous cross-model review -> idempotent finish-task) with quota gating and sleep/wake resume. Invoke explicitly via /dev-loop.
disable-model-invocation: true
---

# Dev-Loop v3.1 (T3 Code)

Use ONLY when explicitly invoked (`/dev-loop`). Delegated reviewers MUST NEVER activate this skill.

- Engine: `python3 ~/.config/magpie/library/skills/dev-loop/scripts/loop.py`
- Config (read-only during a run): `~/.config/magpie/library/skills/dev-loop/roles.json`

## Invocation & Risk

- Forward the explicit `/dev-loop` flags `--risk`, `--max-tasks`, `--implementer`, `--reviewers`, `--planner-family`, `--queue`, `--override-target`, `--override-source`, and `--config` to `loop.py start`. For an unrecognized flag, stop before `start` and show the correct syntax, e.g. use `--risk high` for `--risk-high`.
- When `--risk` is omitted, select `high` if any of the following apply. Otherwise select `normal`. State the chosen risk and reason in one line at kickoff.
  1. Persistent data format compatibility, migration, or backup/restore
  2. Auth, access control, or a security boundary
  3. Deployment, CI, or an external network entry point
  4. Firmware, hardware, or irreversible device operations
  5. A greenfield repo or three or more independent subsystems
- `high` requires two heterogeneous P2 reviewers and selects `t3_high_target` for implementer and reviewer slots where configured (currently `gpt`). Start a fresh run for a queued task requiring high-risk model targets after a normal run, since targets are frozen at kickoff.

## P1 Trellis Plan

- When a task has `design.md` or `--risk high`, write `implement.md`, curate `implement.jsonl` and `check.jsonl` per the repo's Trellis rules (or note when `--allow-empty-context` applies), and run `task.py validate`. Set `TRELLIS_CONTEXT_ID=<owner_thread>` on every `task.py` call.
- `max_tasks_per_run: 1` caps a run. Slice independently verifiable subsystems into Trellis tasks and use `--queue <dir1,dir2,...>` with `--max-tasks <N>` to authorize and budget multiple tasks in one run.
- For hardware or external-runtime projects, prioritize an early minimal vertical-slice smoke test before polishing edge cases.

## Flow
`[P0 /grill-me if unclear -> P1 Trellis plan] -> start -> [P2 if complex] -> [implement] -> snapshot --check ... -> [2x delegate_task] -> ingest -> finish-task -> finish-run`

Mutating commands return the next action. Call `next --run <id>` after revising the plan or resuming after compaction. Use `next --run <id> --peek` for read-only status.

## Actions Returned by `loop.py`

| Action | Orchestrator Goal |
|---|---|
| `start` (kickoff) | Ensure `.trellis/` exists, feature branch (never `main`/`master`), no unrelated dirty files, call `orchestrator_capabilities` once per thread, then run `loop.py start --task-dir <dir> --owner-thread <tid> --orchestrator-family <gemini\|claude\|gpt>`. Uncommitted files inside authorized task dir(s) are allowed and stay until `finish-task`. |
| `REVIEW` | For each job in `jobs`, dispatch `delegate_task(mode:"async", role:"review", isolation:"shared", target:job.target, clientRequestId:job.client_request_id)` (omit `runtimeMode` or pass `"inherit"` so reviewers run in parent YOLO/`full-access` mode; never pass `"approval-required"` to simulate read-only) with brief: `"Read <job.prompt_path> and follow it strictly. Return your response directly without modifying any files."` Save each raw reply verbatim to `job.reply_path`, then run `loop.py ingest --run <id>`. |
| `AWAIT_REPLIES` | Wait for remaining pending reviewer delegates (or idempotently re-dispatch any unstarted job after a crash/compaction using the same `client_request_id`, `prompt_path`, and `target`), write replies to each `reply_path`, and run `loop.py ingest --run <id>`. |
| `REVISE_PLAN` | Address the open P2 findings in the plan docs, then run `loop.py next --run <id>` for one delta review by the reviewers with open findings. If Round 2 leaves findings open, `TIER2_PLAN_UNRESOLVED` requires per-ID `dispute:<ID>` approval before implementation. |
| `IMPLEMENT` / `REWORK` | Run `TRELLIS_CONTEXT_ID=<owner_thread> python3 ./.trellis/scripts/task.py start <task>`. Implement the reviewed plan or address open code findings using the frozen `implementer` role. Run `loop.py snapshot --run <id> --actor-family <fam> --check "<cmd>" [--attest "<e2e evidence>"]`. |
| `FIX_CHECKS` | Fix failing verification command(s) shown in `checks` output and re-run `loop.py snapshot`. |
| `SLEEP` (exit `10`) | Register a one-shot T3 `schedule_task(type:"once", runAt:schedule.runAt, bindToCurrentThread:true)` with `schedule.prompt` (optionally a backup at `schedule.fallbackRunAt` with the same `gen`). Send a 1-line status update and end turn immediately. On wake, run `loop.py wake --run <id> --gen <g> --owner-thread <tid>` (`STALE_NOOP` -> exit quietly). |
| `FINISH_TASK` | Run `loop.py finish-task --run <id> --title "<title>" --summary "<summary>"`. It idempotently executes work commit (with verification stamp) -> `task.py archive` -> `add_session.py` (passing `--idempotency-key` when supported). |
| `START_NEXT` | Advance to the next authorized task via `loop.py start --run <id> --task-dir <next_dir>` (prefer `freshSession: true` at task boundaries). |
| `FINISH_RUN` | Run `loop.py finish-run --run <id>` to clean private refs, release the lease, and write `stats.jsonl`. |
| `TIER2_*` / exit `20`/`30` | Pause and escalate to the user using the Tier 2 format below. Record decisions via `loop.py approve --run <id> --target <sensitive:tree\|dispute:ID\|rework:ID\|schema:slot\|extend:tree> --user-said "<quote>"`. On `TIER2_HOOK_MODIFIED_TREE`, run `git reset --mixed <base_sha>` and re-run `loop.py snapshot` so hook edits are verified and reviewed. |

Approvals give the current task at least two hours from approval to resume work. The original run deadline still governs queued work. Ingest outstanding replies and finish a verified task or run even after the deadline.

## Exits from `TIER2_MAX_ROUNDS_EXCEEDED`

- **A — Waive by ID.** Record each user-approved `approve --target dispute:<ID>`, run `finish-task` once eligible, and create a follow-up Trellis task for the waived findings. The work commit records `waived=<ids>`.
- **B — Abort the run.** `finish-run --abort` leaves uncommitted work in place and deletes the `refs/dev-loop/*` pins for this run. To preserve the reviewed tree, commit it on a branch you will keep before aborting.
- **C — Extend once.** Record user approval with `approve --target extend:<candidate_tree>` for one more rework and review round.

## Disputing a Finding
If an open finding is refuted by objective evidence (passing test/repro or explicit PRD clause), run:
`loop.py dispute --run <id> --id <ID> --evidence "<proof>"`
This sends 1 targeted `recheck` job back to the original reviewer on the same tree without burning a round. Only if the reviewer still keeps it open does `loop.py` escalate to `TIER2_DISPUTE`.

## Hard Boundaries (Enforced by `loop.py` + Orchestrator)
- Never edit `roles.json` mid-run; never run `magpie quota reset`; never `git push`, merge to `main`, or delete branches automatically.
- Never self-close reviewer findings or bypass `HOOK_MODIFIED_TREE` (`exit 20` stops before archive).
- Keep product files frozen during a Tier 2 halt. At the round cap, exit or resume through A, B, or C before making product edits.
- Never switch editing to a third model family mid-task without passing `--actor-family` (heterogeneity check blocks self-review).
- Never pass `runtimeMode: "approval-required"` (or narrower supervised modes) on `delegate_task` unless the user explicitly asks; omit `runtimeMode` (or pass `"inherit"`) so delegated reviewers and implementers inherit YOLO/`full-access` instead of pausing for manual approval.
- Runtime error circuit-breaker on delegated calls: `401`/`402` -> stop target and escalate Tier 2; `429` -> retry once, second `429` -> Tier 2 HALT.

## Gotchas
- **Full gate**. Use `snapshot` to run the official full suite and avoid duplicating that suite immediately beforehand. Keep each `--attest` claim concise and include what was checked, how, and the result. Reviewers see these as unverified implementer claims.
- **Checks are monotonic**: once a `--check` command passes on a task's snapshot, `loop.py` automatically re-runs it on every rework snapshot. Verify command syntax first; a failing new check won't lock in until it passes.
- **Base-branch rules**: `loop.py` reads `REVIEW.md` from `base_sha`, not the working tree. Updating `REVIEW.md` or `.trellis/spec/` mid-task does not weaken the current review.
- **Uncommitted task docs**: planning files inside `task_dir` stay unstaged and ride in the work commit; code review diffs exclude `.trellis/tasks/` automatically so reviewers only see product/spec changes.
- **No-file findings**: code findings missing a `file` path are logged as unverified warnings instead of blocking; inspect `unverified_warnings` in `ingest` output if you suspect a real gap.
- **Review signal hygiene**: check `.trellis/.runtime/dev-loop/stats.jsonl` after runs—if a reviewer slot consistently shows `0` `fixed_after_rework` across tasks, ask the user whether to trim its scope.

## Tier 2 Escalation Format
Interrupt the user ONLY on Tier 2 triggers (initial `/grill-me`, auth/push/reset, `TIER2_SENSITIVE`, `TIER2_DISPUTE`, `HOOK_MODIFIED_TREE`, `TIER2_PLAN_UNRESOLVED`, `TIER2_MAX_ROUNDS_EXCEEDED`, `WALL_TIME_EXCEEDED`, `TAMPERED_WORKTREE`, quota error/low balance/wait > 6h). Keep it to 3 lines:
- **卡点**：1 句话说明阻塞阶段与原因
- **关键证据**：文件/行号/报错摘要/额度状态
- **选项与推荐**：给出明确选项 + 首选推荐，让用户简短回复即可继续
