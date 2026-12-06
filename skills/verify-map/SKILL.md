---
name: verify-map
description: Create, execute, and maintain Tier B Feature Maps (`features/<journey>.md`) with real browser/GUI end-to-end verification, `report.json` evidence validation (`verify_report.py`), traceable UX backlog sync, and drift linting.
---

# Verify-Map

Create, run, and maintain living Tier B Feature Maps (`features/<journey>.md`) backed by real runtime evidence (`report.json` + screenshots) stored outside the repo at `~/.local/state/devloop/evidence/<repo-name>/<tree-sha>/<journey>/`.

- Validator & Linter: `python3 ~/.config/magpie/library/skills/dev-loop/scripts/verify_report.py` (`check` | `sync-ideas` | `lint`; run `--help` for exact flags and schema validation).

## 1. Bootstrap (`create`)
1. **Inspect stack first** before asking: Web (`orca-browser` / `ego-browser` / `playwright`), Python/API (`curl` or browser), WeChat miniprogram (`wechatide`), macOS/iOS (`agent-desktop`).
2. **Ask at most 3 intent questions ONLY if ambiguous**: top user journeys, isolated seed data strategy (never production), and key visual/state invariants.
3. **Create & wire**: Write `features/README.md` and `features/<journey>.md` (front-matter `journey`, `tier`, `driver`, `covers`; 7 headings `Launch`, `Doctor`, `Drive`, `Evidence`, `Cleanup`, `Gotchas`, `Ideas`), wire `verify_report.py check <journey>` into `.devloop/manifest.json` under `verify`, and run `verify_report.py lint --repo .`.
4. **Prove live immediately**: Execute 1 full Tier B pass right away—never ship paper-only maps.

## 2. Execute Tier B Verify & Fix Loop (`verify`)
1. **Launch & Doctor**: Boot against an isolated temp data dir and free local port. If infra/driver fails, write `"doctor": {"ok": false}` (`check` exits `75` `EX_TEMPFAIL`) and fix the environment—not product code.
2. **Drive**: Run every numbered step in `## Drive` with a real driver (never fabricate logs). Capture and visually inspect screenshots; record console errors, network failures, observed state, and verdict.
3. **Cleanup & Validate**: Tear down temp servers/data while keeping off-repo evidence; run `verify_report.py check <journey>` against the candidate `tree_sha`.

### Auto-Fix vs. Subjective UX Boundary
- **Fix automatically**: functional failures, console/network errors, state invariant bugs, and objective visual defects (blank screen, clipping/overflow, broken images, overlapping controls). Leave a Tier A regression test and re-run Tier B on the final tree SHA.
- **Active UX observation (NEVER edit product code for subjective polish mid-task)**: Inspect hierarchy, contrast, copy, empty states, and interaction friction on every screen; log findings into `report.json` `ux_ideas`, merge into `## Ideas` via `verify_report.py sync-ideas <journey> --report <path>`, and surface them at task finish.

## 3. Maintain & Crystallize (`maintain`)
- Run `verify_report.py lint --repo .` whenever files move or delete (0-match `covers` fails immediately).
- Keep `## Gotchas` updated with real selectors/quirks. After 3 consecutive clean runs with zero map edits, propose crystallizing the journey into a deterministic Tier A test (`tier: A`).

## Hard Boundaries
- Never store `report.json` or screenshots inside the git repository, never touch production data, never bypass CAPTCHAs/anti-bot gates, and never pass `--sync-ideas` inside `.devloop/manifest.json` `verify` commands.
