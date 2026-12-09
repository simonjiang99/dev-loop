---
name: verify-map
description: Create, execute, and maintain Tier B Feature Maps (`features/<journey>.md`) with executable probes (`devloop.probe`), Merkle `covers_hash` caching, L1/L2/L3 visual/DOM oracle, Tier 3 boundary contract probes (`devloop.boundary`), `report.json` validation (`verify_report.py`), UX backlog sync, and drift linting.
---

# Verify-Map

Create, run, and maintain living Tier B Feature Maps (`features/<journey>.md`) backed by real runtime evidence (`report.json`, screenshots, `vlm_queue.json`) stored outside the repo at `~/.local/state/devloop/evidence/<repo-name>/` under `<tree-sha>/<journey>/` and `covers-<covers-hash>/<journey>/`.

- Validator & Linter: `python3 ~/.config/magpie/library/skills/dev-loop/scripts/verify_report.py` (`check [--covers-hash <hash>]` | `sync-ideas` | `lint`).
- Living Probe Runner: `python3 -m devloop.probe` (`run <journey>` | `validate <journey>` | `diff <cur> <base>` | `pool-status [--evict]`).
- Tier 3 Boundary Probes: `python3 -m devloop.boundary` (`probe --cmd <cmd> [--vcr-fixture <path>] [--update-golden]` | `check-mock --mock <path> --golden <path>` | `extract` | `diff`).

## 1. Bootstrap (`create`)
1. **Inspect stack first** before asking: Web (`playwright` / `orca-browser` / `ego-browser`), HTTP/API (`http` / `curl`), Canvas/Rendering (`canvas`), WeChat miniprogram (`wechatide`), macOS/iOS (`agent-desktop`).
2. **Ask at most 3 intent questions ONLY if ambiguous**: top user journeys, isolated seed data strategy (never production), and key visual/state invariants.
3. **Create & wire**: Write `features/README.md` and `features/<journey>.md` (front-matter `journey`, `tier`, `driver`, `covers`; 7 headings `Launch`, `Doctor`, `Drive`, `Evidence`, `Cleanup`, `Gotchas`, `Ideas`), optionally attach an executable probe spec (`features/<journey>.probe.json` or a fenced ```` ```json probe ```` block with `launch`, `doctor`, `driver`, `steps`, `cleanup`), wire `verify_report.py check <journey>` into `.devloop/manifest.json` under `verify`, and run `verify_report.py lint --repo .`.
4. **Prove live immediately**: Execute 1 full Tier B pass right away—never ship paper-only maps.

## 2. Execute Tier B Verify, Covers-Hash Cache & 3-Tier Oracle (`verify`)
1. **Merkle Covers-Hash Caching**: `verify_report.py` computes `covers_hash` over candidate-tree blobs matching `covers:` plus lockfiles. Unrelated edits reuse `evidence/<repo>/covers-<covers_hash>/<journey>/report.json`; edits to covered files or lockfiles automatically invalidate the cache.
2. **Warm Pool, Launch & Doctor**: `devloop.probe` reuses live local servers/CDP endpoints from `~/.local/state/devloop/warm-pool/<repo>.json` (PID + port health check with atomic stale eviction). If infra/driver fails, write `"doctor": {"ok": false}` (`check` exits `75` `EX_TEMPFAIL`) and fix the environment—not product code.
3. **3-Tier Visual/DOM Oracle**:
   - **L1 Deterministic Oracle**: Every step enforces 0 console errors, 0 network failures, zero horizontal overflow (`scrollWidth <= clientWidth`), zero broken images (`naturalWidth > 0`), non-empty canvas (`non_bg_pixel_ratio >= min_ratio`), and no overlapping interactive controls.
   - **L2 Baseline Visual Diff Filter**: Compares screenshots against baseline PNGs via fast PNG header/chunk/pixel diff; skips unchanged images and writes only changed/new ones to compact `vlm_queue.json`.
   - **L3 Selective VLM Audit**: Inspect ONLY the screenshots queued in `vlm_queue.json`.
4. **Cleanup & Validate**: Tear down non-warm servers/data while keeping off-repo evidence; run `verify_report.py check <journey>` (accepts matching `tree_sha` or matching `covers_hash`).

### Auto-Fix vs. Subjective UX Boundary
- **Fix automatically**: functional failures, L1 invariant violations (console/network errors, blank canvas, overflow, broken images, overlapping controls), and objective regressions. Leave a Tier A regression test and re-run Tier B on the final tree SHA.
- **Active UX observation (NEVER edit product code for subjective polish mid-task)**: Log subjective findings into `report.json` `ux_ideas`, merge into `## Ideas` via `verify_report.py sync-ideas <journey> --report <path>`, and surface them at task finish.

## 3. Tier 3 Live Boundary Contract Probes (`boundary`)
- For third-party APIs/payment/external integrations, run read-only probes with `python3 -m devloop.boundary probe --cmd "<read-only probe>" --vcr-fixture <golden.json>` (exits `75` `EX_TEMPFAIL` when offline/unconfigured).
- Golden fixtures store ONLY deterministic structural JSON schemas and string format invariants (including URL scheme enums such as `http` vs `https`)—never secrets or tokens.
- Guard unit-test mocks with `validate_mock_against_golden(mock_payload, golden_path)` or `devloop.boundary check-mock` so mocks cannot drift from live reality.

## 4. Maintain & Crystallize (`maintain`)
- Run `verify_report.py lint --repo .` whenever files move or delete (0-match `covers` fails immediately).
- Keep `## Gotchas` updated with real selectors/quirks. After 3 consecutive clean runs with zero map edits, propose crystallizing the journey into a deterministic Tier A test (`tier: A`).

## Hard Boundaries
- Never store `report.json`, screenshots, or raw secret payloads inside the git repository, never touch production data, never bypass CAPTCHAs/anti-bot gates, and never pass `--sync-ideas` inside `.devloop/manifest.json` `verify` commands.
