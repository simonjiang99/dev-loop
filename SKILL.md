---
name: dev-loop
description: Deterministic multi-agent dev-loop v6 (contract -> parallel DAG verify || speculative review -> disposition -> honest report -> idempotent commit). Invoke via /dev-loop.
disable-model-invocation: true
---

# Dev-Loop v6

Use ONLY when explicitly invoked (`/dev-loop`). Delegated reviewers MUST NEVER activate this skill.

- Engine: `python3 ~/.config/magpie/library/skills/dev-loop/scripts/loop.py` (`loop.py <cmd> --help`; `loop.py status` for state & handoff).
- Config (read-only mid-slice): `~/.config/magpie/library/skills/dev-loop/roles.json`.

## Flow (1 Active Slice per Worktree)

`start` -> implement -> `ship` (50ms precheck -> speculative `review` || parallel `verify`) -> `decide` -> `finish` (`verify`/`review` separately anytime; `approve` on human gates).

1. **`loop.py start`**: Feature branch (or `--isolate` CoW worktree). Normalize into `Goal:`, `Mechanism:`, `Non-goal:` (never forward raw chat/invent scope). Auto-detects author family (`--author-family`). Pass `--accept` as `pass:|red:|show: <cmd>`.
   - Profiles: `spike`/`plan` (doc/plan; skips code gates, 1 reviewer), `smoke` (L0, new/`*.md`, ≥1 `pass:`/`show:`, 0 reviewers), `standard` (L1 default, 1 cross-family reviewer, K=5), `strict` (L2, ≥1 `red:`/`pass:` or gate, optional `--phase plan` + 2 reviewers, degrades on 2nd timeout). **Never self-select `strict`**—only floors or `--user-requested-strict`.
2. **`loop.py ship`** (or `loop.py verify` + `loop.py review`): 50ms check (monotonic `.devloop/manifest.json` additions auto-pass; weakened pause) -> detached speculative review (`--wait 300`; `--mode external`) || deduped, Merkle-cached parallel `verify` DAG + Tier 3 `boundaries` (`EX_TEMPFAIL` -> Unverified Surface); cancels stale review if verify fails.
3. **`loop.py decide`** / **`loop.py finish`**: Advisory findings (default `defer`); record `adopt`/`reject`/`defer` or `--deleted-test`. `finish` commits idempotently and emits 6-section honest report (**Unverified Surface** + `show:`).
4. **v6 Modules**: `loop.py probe` (Tier B journeys, warm pool, L1/L2 oracle), `loop.py boundary` (Tier 3 contract/VCR probes), `loop.py dag` (DAG waves & `/swarm` briefs), `loop.py worktree` (CoW pool & preflight), `loop.py lessons` (inbox/stats digest).

## Hard Boundaries & Human Gates
- Never edit `roles.json` mid-slice, run `magpie quota reset`, `git push`, or merge to `main`.
- Interrupt user ONLY for `PAUSED_FOR_DECISION` in 3 lines: **Blocker** / **Evidence** / **Ready `loop.py approve` command** (`protect|strict_blocker|budget|review|suppression`).
