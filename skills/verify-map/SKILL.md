---
name: verify-map
description: Create, execute, and maintain Tier B Feature Maps (`features/<journey>.md`) with real browser/GUI end-to-end verification, `report.json` evidence validation (`verify_report.py`), traceable UX backlog sync, and drift linting.
---

# Verify-Map

Create, run, and maintain living Tier B Feature Maps (`features/<journey>.md`) backed by real runtime evidence (`report.json` + screenshots) outside the repo tree.

- Validator & Linter: `python3 ~/.config/magpie/library/skills/dev-loop/scripts/verify_report.py` (`check` | `sync-ideas` | `lint`; Python 3.9+ stdlib only).
- Evidence root (always outside the repo to avoid harness watch): `~/.local/state/devloop/evidence/<repo-name>/<tree-sha>/<journey>/report.json` (override via `--evidence-root` or `DEVLOOP_EVIDENCE_ROOT`).

## 1. Bootstrap (`create`)

1. **Inspect the repo first** (read files before asking): detect stack & default driver:
   - Web (`package.json`: Vite / Next.js / React / Vue) -> `orca-browser`, `ego-browser`, or `playwright`
   - Python / FastAPI (`pyproject.toml`, `requirements.txt`, `uvicorn`) -> `curl` (API) or browser driver (full-stack)
   - WeChat miniprogram (`project.config.json`) -> `wechatide`
   - macOS / iOS (`.xcodeproj` / `.xcworkspace`) -> `agent-desktop`
   - CLI / HTTP service -> `curl`
2. **Ask at most 3 intent questions ONLY if ambiguous** (infer what the repo already answers):
   - Top 3 user journeys to protect
   - Test account / isolated seed data strategy (never use production data)
   - Done criteria / critical visual & state invariants
3. **Generate Feature Maps**:
   - Create `features/README.md` (journey index, shared setup, driver notes) and `features/<journey>.md` per journey using the exact contract below.
   - Wire each journey into `.devloop/manifest.json` under `verify`:
     ```json
     {
       "name": "verify-<journey>",
       "cmd": "python3 ~/.config/magpie/library/skills/dev-loop/scripts/verify_report.py check <journey>",
       "covers": ["<matching repo globs>"],
       "artifacts": ["report.json"]
     }
     ```
   - Run `verify_report.py lint --repo .` and fix any schema, heading, manifest, or 0-match `covers` error.
4. **Prove live immediately**: Execute **1 full Tier B pass** right away (never ship paper-only maps). Confirm launch, doctor, drive, screenshots, cleanup, and `verify_report.py check <journey>` exit `0`; seed real findings into `## Gotchas` and `## Ideas`.

## 2. Execute Tier B Verify & Fix Loop (`verify`)

Follow the Feature Map strictly in order:

1. **Launch**: Boot the app against an isolated temporary data directory and free local port. Never touch production databases or user state.
2. **Doctor**: Verify server health, seeded test data, and driver readiness.
   - On environment/infra failure (port clash, build tool missing, driver unavailable), write `report.json` with `"doctor": {"ok": false, "detail": "..."}` so `verify_report.py check` exits **`75` (`EX_TEMPFAIL`)**. Fix the environment, **NOT** product code.
3. **Drive**: Execute every numbered step in `## Drive` with a real browser/GUI/HTTP driver (never fabricate logs or skip steps). For each step:
   - Capture a real non-empty screenshot (for UI journeys) and inspect it visually.
   - Record `console_errors`, `network_failures`, `observed`, `state`, and `verdict` (`pass` | `fail` | `blocked`).
4. **Evidence & Cleanup**:
   - Write `report.json` and screenshots under `~/.local/state/devloop/evidence/<repo-name>/<tree-sha>/<journey>/` where `<tree-sha>` matches the candidate worktree tree (`HEAD^{tree}` when clean, or uncommitted candidate tree during `dev-loop snapshot`).
   - Always tear down temporary servers and temp data directories (keep evidence artifacts intact).
5. **Validate**: Run `verify_report.py check <journey>` (when invoked by `dev-loop snapshot`, `DEVLOOP_ARTIFACT_DIR` automatically receives `report.json` and referenced screenshots for cryptographic sha256 credentials).

### Auto-Fix Boundary
- **Fix automatically**: functional assertion failures, console errors, failed network requests (4xx/5xx on normal flows), state invariant bugs, and objective visual defects (blank screen, layout overflow/clipping, broken images, overlapping controls).
- **Mandatory Tier A regression**: After fixing any Tier B `fail`, leave a deterministic root-cause Tier A unit/API/component regression test before finishing, then re-run Tier B on the updated tree SHA so `report.json` matches the final candidate.

### Active UX / 审美 / 人性化 Observation Rule (CRITICAL)
- During **every** Tier B walkthrough, actively inspect each screen and interaction like a demanding human user: visual hierarchy, spacing/alignment, contrast, copy clarity, loading/empty states, interaction friction, and ergonomic shortcuts.
- **NEVER edit product code for subjective UX polish during a feature or bug-fix run** (prevents scope creep and infinite rework loops).
- **ALWAYS record** every concrete UX finding into `report.json` `ux_ideas`, then merge it into `features/<journey>.md` `## Ideas` via:
  ```bash
  python3 ~/.config/magpie/library/skills/dev-loop/scripts/verify_report.py sync-ideas <journey> --report <path/to/report.json>
  ```
- Surface newly recorded UX ideas in a concise follow-up list at task finish so the user keeps a permanent, traceable UX backlog.

## 3. Maintain & Crystallize (`maintain`)

- **Anti-drift lint**: Run `verify_report.py lint --repo .` whenever files move or delete. A `covers` glob matching `0` files fails lint immediately — update the glob or retire the obsolete map.
- **Living `## Gotchas`**: Record flaky selectors, seed prerequisites, auth quirks, or platform caveats discovered during runs.
- **Crystallize to Tier A**: When a Tier B journey passes **3 consecutive runs** with zero Feature Map edits, propose crystallizing it into a deterministic Tier A automated test script and update front-matter to `tier: A` once migrated.

## 4. Exact Contracts & CLI

### Feature Map (`features/<journey>.md`)
```yaml
---
journey: <slug>
tier: B   # or A
driver: ego-browser | orca-browser | playwright | curl | wechatide | agent-desktop
covers:
  - path/or/glob/**
---
```
Required level-2 headings (all 7): `## Launch`, `## Doctor`, `## Drive` (numbered steps with `- expect: ...`), `## Evidence`, `## Cleanup`, `## Gotchas`, `## Ideas`.

### `report.json` Schema
```json
{
  "schema": 1,
  "journey": "<slug>",
  "tier": "B",
  "driver": "<driver>",
  "tree_sha": "<git tree sha matching candidate/HEAD>",
  "generated_at": "<ISO-8601>",
  "doctor": {"ok": true, "detail": "..."},
  "steps": [
    {
      "id": "S1",
      "action": "...",
      "expect": "...",
      "observed": "...",
      "verdict": "pass",
      "screenshot": "s1.png",
      "console_errors": [],
      "network_failures": [],
      "state": {}
    }
  ],
  "ux_ideas": [
    {
      "step": "S1",
      "area": "visual|copy|interaction|empty-state|layout",
      "observation": "...",
      "suggestion": "...",
      "screenshot": "s1.png"
    }
  ]
}
```

### `verify_report.py` Commands & Exit Codes
- `verify_report.py check <journey> [--repo .] [--evidence-root <dir>] [--tree <sha>] [--require-steps <N>] [--sync-ideas]`
  - Exit `0`: full pass (copies `report.json` + screenshots to `$DEVLOOP_ARTIFACT_DIR` if set; prints JSON summary with `ux_ideas`).
  - Exit `75` (`EX_TEMPFAIL`): `doctor.ok` is `false` (environment failure, not a product bug).
  - Exit `1`: missing/invalid report, tree mismatch, failing/blocked step, non-empty console/network errors, missing/empty/symlinked screenshot, or insufficient steps.
- `verify_report.py sync-ideas <journey> --report <path> [--repo .]`
  - Idempotently merges new `ux_ideas` into `features/<journey>.md` `## Ideas` as `- [YYYY-MM-DD] (<step> · <area>) <observation> -> <suggestion> (ref: <screenshot>)` (deduped by `(step, observation)`). Never edits product code.
- `verify_report.py lint [--repo .]`
  - Validates every `features/*.md` (excluding `README.md`) front-matter, 7 required headings, `>= 1` `## Drive` step, matching `.devloop/manifest.json` `verify` entry, and `>= 1` real repo file match per `covers` glob.

## Hard Boundaries
- Never store `report.json` or screenshots inside the git repository.
- Never bypass CAPTCHAs or anti-bot gates; stop and report if gated.
- Never point Tier B runs at production data or commit temporary seed databases.
- Never run `--sync-ideas` inside `.devloop/manifest.json` `verify` commands (checks must keep the worktree unmodified).
