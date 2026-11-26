# Dev-Loop Project Agent Instructions

These instructions apply to all AI coding agents (Antigravity/Gemini, Claude Code, Codex, OpenCode) working in this repository.

## 1. Mandatory Self-Hosting Flywheel (`/dev-loop`)
- **Dogfood `/dev-loop` on every non-trivial change**: Any feature, policy, prompt, schema, or engine change in this repository MUST be executed on a feature branch through `/dev-loop` (`python3 scripts/loop.py`) with `.devloop/manifest.json` gates and heterogeneous cross-model review (`delegate_task`), rather than committing ad-hoc edits directly on `main`.
- **Base gates & protected core**: `.devloop/manifest.json` enforces Python 3.9 compilation (`/usr/bin/python3 -m compileall -f -q scripts`) and the full unit/integration suite (`python3 -m unittest discover -s scripts -q`). `roles.json` and `scripts/devloop/kernel.py` are protected (`sensitive:<tree>` human approval required).

## 2. Context Engineering for Subagents & Heterogeneous Agents
Stateless subagents and cross-model delegates (`delegate_task` / `invoke_subagent`) start with zero parent chat history. Whenever briefing a subagent or rendering prompts in `dev-loop`, follow these three rules:

1. **Never Pass Verbatim User Chat**:
   - Never copy raw, colloquial, or multi-turn user chat messages into `--goal`, `delegate_task` briefs, or `invoke_subagent` prompts.
   - Always synthesize user intent and `/grill-me` clarifications into clear, unambiguous, logically structured single-line clauses (`Goal:`, `Req:`, `Constraint:`, `Non-goal:`) that preserve every hard requirement and boundary without inventing scope.
2. **Use Tool Calls for File Reading (No Document Inlining Bloat)**:
   - Do not inline task contract documents (`prd.md`, `design.md`, `check.jsonl`, `implement.md`) or full source files into prompts; pass exact paths, git revisions (`base_sha`, `candidate_tree`), and `git show` / `git diff` commands so agents read source of truth via tools on demand.
3. **Supply Surgical Context for Requirement Decomposition & Defect Localization**:
   - Beyond readable code, always provide the non-obvious structural context an isolated agent cannot infer from a diff alone:
     - **Explicit `Non-goal:` exclusions** so reviewers and implementers neither demand nor build excluded scope.
     - **Localization Map** in `design.md` (`Entrypoints & Call Chain` as `path:symbol`, affected callers/callees, and state/data `Invariants`).
     - **Rework & Impact Context** in delta/regression rounds (full `base..candidate` blast radius, `regression_only` impact triggers, and concurrent peer rework targets).
     - **Complete Finding Anchors** (`file:line`, `caller_of`, `evidence_ref`, `fix`, plus bounded non-full-file anchor excerpts in council adjudication).
     - **Deterministic Implementer Boundaries** (manifest gates, frozen `red:` test paths, sensitive/protected globs, and suppression/slop blocklists).

## 3. Codebase Invariants
- Keep all modules under `scripts/` compatible with **Python 3.9+** (`from __future__ import annotations`; verify with `/usr/bin/python3 -m compileall -f -q scripts`).
- Keep `scripts/devloop/` (`kernel.py`, `policy.py`, `ledger.py`) pure, deterministic, and free of LLM or subprocess side effects.
- Do not introduce unapproved `noqa`, `type: ignore`, test skips, silent `except` blocks, or excuse comments; house allow-listed rules live exclusively in `.devloop/manifest.json`.
