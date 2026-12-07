---
name: dev-loop
description: Minimal deterministic multi-agent dev-loop engine v5 (contract -> verified tree -> 1-round K-capped blind review -> disposition -> honest report -> idempotent commit). Invoke explicitly via /dev-loop.
disable-model-invocation: true
---

# Dev-Loop v5

Use ONLY when explicitly invoked (`/dev-loop`). Delegated reviewers MUST NEVER activate this skill.

- Engine: `python3 ~/.config/magpie/library/skills/dev-loop/scripts/loop.py` (`loop.py <cmd> --help`; `loop.py status` for state & handoff).
- Config (read-only mid-slice): `~/.config/magpie/library/skills/dev-loop/roles.json`.

## Flow (7 Commands, 1 Active Slice per Worktree)

`start` -> implement (run local fast tests) -> `verify` -> `review` -> `decide` -> `finish` (`status` anytime; `approve` only on human gates).

1. **`loop.py start`**: Feature branch only (never `main`/`master`). Normalize intent into `Goal:`, `Mechanism:`, `Non-goal:` (never forward raw chat or invent scope). Author family auto-detects from host env (`--author-family` if needed). Pass `--accept` as `pass: <cmd>`, `red: <cmd>` (non-zero on base + changed tests, 0 on candidate), or `show: <cmd>` (≤4 KB specimen).
   - Profiles control LLM review only (repo gates always run): `smoke` (L0, new files/`*.md` only, ≥1 `pass:`/`show:`, 0 reviewers), `standard` (L1 default, 1 cross-family reviewer, K=5), `strict` (L2, ≥1 `red:`/`pass:` or repo gate, optional `--phase plan` + 2 code reviewers). **Never self-select `strict`**—only mechanical floors (`protect`/`sensitive_globs`) or explicit `--user-requested-strict`.
2. **`loop.py verify`**: 50ms static check (`protect` + anti-slop) before base gates & acceptance; tree-cached. Must pass before `review`.
3. **`loop.py review`**: Starts/attaches detached snapshot-worktree reviewers (`--wait 300`; re-run on `RUNNING`; `--mode external` if CLIs unavailable).
4. **`loop.py decide`**: Findings are advisory; unaddressed default to `defer`. Record `adopt`/`reject`/`defer` or `--deleted-test` reasons.
5. **`loop.py finish`**: Reuses cache, commits idempotently, emits 6-section honest report (**Unverified Surface** + `show:` specimens).

## Hard Boundaries & Human Gates
- Never edit `roles.json` mid-slice, run `magpie quota reset`, `git push`, or merge to `main`.
- Interrupt user ONLY for `PAUSED_FOR_DECISION` in 3 lines: **Blocker** / **Evidence** / **Ready `loop.py approve` command** (`protect|strict_blocker|budget|review|suppression`).
