---
name: dev-loop
description: Minimal deterministic multi-agent dev-loop engine v5 (contract -> verified tree -> 1-round K-capped cross-family blind review -> disposition -> honest report -> idempotent commit). Invoke explicitly via /dev-loop.
disable-model-invocation: true
---

# Dev-Loop v5

Use ONLY when explicitly invoked (`/dev-loop`). Delegated reviewers MUST NEVER activate this skill.

- Engine: `python3 ~/.config/magpie/library/skills/dev-loop/scripts/loop.py` (`loop.py <cmd> --help` for flags; `loop.py status` for state & handoff).
- Config (read-only mid-slice): `~/.config/magpie/library/skills/dev-loop/roles.json`.

## Flow (7 Commands, 1 Active Slice per Worktree)

`start` -> implement (run local fast tests in shell) -> `verify` -> `review` -> `decide` -> `finish` (`status` anytime; `approve` only on human gates).

1. **`loop.py start`**: Work on a feature branch (never `main`/`master`). Normalize intent into `Goal:`, `Mechanism:`, and `Non-goal:` (never forward raw chat words or invent scope). Pass `--accept` as `pass: <cmd>`, `red: <cmd>` (non-zero on base + new test, 0 on candidate), or `show: <cmd>` (captures ≤4 KB specimen for non-UI/subjective work).
   - Profiles control LLM review depth only (repo gates always run): `smoke` (L0, new files/`*.md` only, 0 reviewers), `standard` (L1 default, 1 code reviewer, max 5 findings), `strict` (L2, 1 plan + 2 code reviewers). **Never self-select `strict`**—only mechanical floors (`protect`/`sensitive_globs`) or explicit user request (`--user-requested-strict`).
2. **`loop.py verify`**: 50ms static check (`protect` + anti-slop) before base gates & acceptance; tree-cached. Must pass before `review`.
3. **`loop.py review`**: Starts or attaches to detached snapshot-worktree reviewers (`--wait 300`; re-run on `RUNNING`; `--mode external` when CLIs are unavailable).
4. **`loop.py decide`**: Findings are advisory; unaddressed items default to `defer`. Record `adopt`/`reject`/`defer` or `--deleted-test` reasons.
5. **`loop.py finish`**: Reuses cache, commits idempotently, emits the 6-section honest report (including **Unverified Surface** & `show:` specimens). Start next slice in a fresh session via `loop.py status`.

## Hard Boundaries & Human Gates
- Never edit `roles.json` mid-slice, run `magpie quota reset`, `git push`, or merge to `main`.
- Interrupt the user ONLY for `PAUSED_FOR_DECISION` in 3 lines: **Blocker** / **Evidence** / **Ready `loop.py approve` command**.
