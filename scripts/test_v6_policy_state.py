#!/usr/bin/env python3
"""Comprehensive unit tests for Dev-Loop v6 pure policy & state core."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from devloop import policy, state as st


def _base_manifest(**overrides: Any) -> dict[str, Any]:
    m: dict[str, Any] = {
        "schema": 1,
        "gate": [
            {"name": "lint", "cmd": "python3 scripts/lint_repo.py"},
            {"name": "unit", "cmd": "python3 -m unittest -q"},
        ],
        "protect": ["roles.json", "src/auth/**"],
        "pytest": ["python3", "-m", "pytest"],
        "suppressions": {
            "allow": [
                {"rule": "noqa:F401", "paths": ["src/legacy.py"], "reason": "re-export"},
            ]
        },
        "verify": [
            {
                "name": "web-build",
                "cmd": "cd web && npm run build",
                "covers": ["web/src/**"],
                "artifacts": ["dist-report.json"],
            }
        ],
        "boundaries": [
            {
                "name": "xorpay-live",
                "cmd": "python3 scripts/probe_xorpay.py",
                "covers": ["src/payment/**"],
                "mode": "read_only_live",
                "vcr_fixture": "fixtures/xorpay.golden.json",
                "max_staleness_hours": 24,
                "on_env_unavailable": "warn_unverified",
                "timeout_s": 30,
            }
        ],
        "examiner_configs": ["custom-lint.json"],
    }
    m.update(overrides)
    return m


def _strict_slice_state(
    *,
    review_status: str = "COMPLETED",
    review_profile: str = "strict",
    reviewers: dict[str, dict[str, Any]] | None = None,
    author_family: str = "gemini",
    partial_quorum: bool = False,
    delta_used: bool = False,
    tree_sha: str = "tree11111111",
    manifest_hash: str = "mh1111",
) -> dict[str, Any]:
    s = st.new_slice_state(
        slice_id="sl-v6-1",
        branch="feat/v6-test",
        base_sha="base00000000",
        goal="Update auth flow",
        mechanism="token guard",
        non_goals=["rewrite storage"],
        acceptance=[{"id": "A1", "kind": "pass", "cmd": "true"}],
        requested_profile="strict",
        effective_profile="strict",
        user_requested_strict=True,
        author_family=author_family,
        created_at="2026-12-09T00:00:00+00:00",
    )
    s["phase"] = "READY"
    s["verify"] = {
        "tree_sha": tree_sha,
        "manifest_hash": manifest_hash,
        "passed": True,
        "protect_hits": [],
        "examiner_changes": {"modified_or_renamed": [], "deleted_tests": [], "config_changed": []},
    }
    s["review"] = {
        "status": review_status,
        "tree_sha": tree_sha,
        "mode": "cli",
        "phase": "code",
        "profile": review_profile,
        "round": 1,
        "reviewers": reviewers if reviewers is not None else {},
        "findings": [],
        "truncated_count": 0,
        "skipped_reason": None,
        "delta_used": delta_used,
        "partial_quorum": partial_quorum,
        "circuit_broken": [],
    }
    return s


class TestV6ManifestSchema(unittest.TestCase):
    def test_v5_manifest_backwards_compatible_and_defaults(self) -> None:
        v5 = {
            "schema": 1,
            "gate": [{"name": "unit", "cmd": "python3 -m unittest"}],
            "protect": ["roles.json"],
            "verify": [{"name": "api", "cmd": "pytest api", "covers": ["api/**"]}],
        }
        norm, errs = policy.validate_manifest(v5)
        self.assertEqual(errs, [])
        assert norm is not None
        self.assertEqual(norm["boundaries"], [])
        self.assertEqual(norm["gate"][0]["covers"], [])
        self.assertEqual(norm["gate"][0]["depends_on"], [])
        self.assertTrue(norm["gate"][0]["reads_only"])
        self.assertEqual(norm["verify"][0]["depends_on"], [])
        self.assertTrue(norm["verify"][0]["reads_only"])
        self.assertEqual(norm["verify"][0]["artifacts"], [])

        empty_norm, empty_errs = policy.validate_manifest(None)
        self.assertEqual(empty_errs, [])
        assert empty_norm is not None
        self.assertEqual(empty_norm["boundaries"], [])

    def test_v6_extended_gate_verify_and_boundaries_valid(self) -> None:
        m = {
            "schema": 1,
            "gate": [
                {
                    "name": "compile",
                    "cmd": "python3 -m compileall -q scripts",
                    "covers": ["scripts/**/*.py"],
                    "reads_only": True,
                },
                {
                    "name": "unit",
                    "cmd": "python3 -m unittest -q",
                    "depends_on": ["compile"],
                    "reads_only": False,
                },
            ],
            "verify": [
                {
                    "name": "web-e2e",
                    "cmd": "cd web && npm run e2e",
                    "covers": ["web/src/**"],
                    "depends_on": ["unit"],
                    "reads_only": False,
                    "timeout_s": 120,
                    "artifacts": ["e2e/summary.json"],
                }
            ],
            "boundaries": [
                {
                    "name": "pay-probe",
                    "cmd": "python3 probes/pay.py",
                    "covers": ["src/payments/**"],
                    "mode": "sandbox_live",
                    "vcr_fixture": "fixtures/pay.golden.json",
                    "max_staleness_hours": 12.5,
                    "on_env_unavailable": "fail",
                    "timeout_s": 45,
                },
                {
                    "name": "docker-smoke",
                    "cmd": "docker build --check .",
                    "covers": ["Dockerfile", "docker/**"],
                    "mode": "container_smoke",
                },
            ],
        }
        norm, errs = policy.validate_manifest(m)
        self.assertEqual(errs, [], msg=errs)
        assert norm is not None
        self.assertEqual(norm["gate"][0]["covers"], ["scripts/**/*.py"])
        self.assertEqual(norm["gate"][1]["depends_on"], ["compile"])
        self.assertFalse(norm["gate"][1]["reads_only"])
        self.assertEqual(norm["verify"][0]["timeout_s"], 120)
        self.assertFalse(norm["verify"][0]["reads_only"])
        self.assertEqual(norm["boundaries"][0]["mode"], "sandbox_live")
        self.assertEqual(norm["boundaries"][0]["on_env_unavailable"], "fail")
        self.assertEqual(norm["boundaries"][0]["max_staleness_hours"], 12.5)
        self.assertEqual(norm["boundaries"][1]["mode"], "container_smoke")
        self.assertEqual(norm["boundaries"][1]["on_env_unavailable"], "warn_unverified")

        # Normalization is strictly idempotent
        norm2, errs2 = policy.validate_manifest(norm)
        self.assertEqual(errs2, [], msg=errs2)
        self.assertEqual(norm2, norm)

    def test_manifest_rejects_invalid_v6_fields_duplicates_and_cycles(self) -> None:
        # Duplicate name across gate and boundaries
        _, errs = policy.validate_manifest({
            "schema": 1,
            "gate": [{"name": "shared", "cmd": "true"}],
            "boundaries": [{"name": "shared", "cmd": "true", "covers": ["src/pay/**"]}],
        })
        self.assertTrue(any("duplicate" in e for e in errs), msg=errs)

        # Duplicate name across verify and boundaries
        _, errs = policy.validate_manifest({
            "schema": 1,
            "verify": [{"name": "dup", "cmd": "true", "covers": ["src/**"]}],
            "boundaries": [{"name": "dup", "cmd": "true", "covers": ["src/pay/**"]}],
        })
        self.assertTrue(any("duplicate" in e for e in errs), msg=errs)

        # Invalid boundary mode, env policy, vcr_fixture, staleness, timeout_s, reads_only
        _, errs = policy.validate_manifest({
            "schema": 1,
            "gate": [{"name": "g1", "cmd": "true", "reads_only": "yes", "covers": ["*.py"]}],
            "verify": [{"name": "v1", "cmd": "true", "covers": ["src/**"], "timeout_s": True}],
            "boundaries": [{
                "name": "b1",
                "cmd": "true",
                "covers": ["src/pay/**"],
                "mode": "live_prod",
                "vcr_fixture": "../escape.json",
                "max_staleness_hours": 0,
                "on_env_unavailable": "ignore",
                "timeout_s": -5,
            }],
        })
        joined = "\n".join(errs)
        self.assertIn("reads_only", joined)
        self.assertIn("unanchored wildcard", joined)
        self.assertIn("timeout_s", joined)
        self.assertIn("mode", joined)
        self.assertIn("vcr_fixture", joined)
        self.assertIn("max_staleness_hours", joined)
        self.assertIn("on_env_unavailable", joined)

        # Unknown dependency in manifest
        _, errs = policy.validate_manifest({
            "schema": 1,
            "gate": [{"name": "g1", "cmd": "true", "depends_on": ["missing_rule"]}],
        })
        self.assertTrue(any("unknown dependency" in e for e in errs), msg=errs)

        # Cycle across gate -> verify -> gate
        _, errs = policy.validate_manifest({
            "schema": 1,
            "gate": [{"name": "g1", "cmd": "true", "depends_on": ["v1"]}],
            "verify": [{"name": "v1", "cmd": "true", "covers": ["src/**"], "depends_on": ["g1"]}],
        })
        self.assertTrue(any("cycle" in e for e in errs), msg=errs)


class TestV6MonotonicManifest(unittest.TestCase):
    def test_monotonic_strengthening_returns_true(self) -> None:
        base = _base_manifest()
        cand = _base_manifest(
            gate=base["gate"] + [{"name": "typecheck", "cmd": "mypy scripts"}],
            protect=base["protect"] + ["scripts/devloop/policy.py"],
            suppressions={"allow": []},  # removing allow entry is strengthening
            verify=[
                {
                    "name": "web-build",
                    "cmd": "cd web && npm run build",
                    "covers": ["web/src/**", "web/package.json"],
                    "artifacts": ["dist-report.json", "bundle-stats.json"],
                    "timeout_s": 180,
                },
                {
                    "name": "api-smoke",
                    "cmd": "pytest tests/api",
                    "covers": ["api/**"],
                },
            ],
            boundaries=[
                {
                    **base["boundaries"][0],
                    "covers": ["src/payment/**", "src/billing/**"],
                    "max_staleness_hours": 12,  # stricter freshness
                    "on_env_unavailable": "fail",  # stricter env policy
                },
                {
                    "name": "crawler-live",
                    "cmd": "python3 probes/crawler.py",
                    "covers": ["scrapers/**"],
                },
            ],
            examiner_configs=base["examiner_configs"] + ["ruff.toml"],
        )
        ok, reasons = policy.is_monotonic_manifest_change(base, cand)
        self.assertTrue(ok, msg=reasons)
        self.assertEqual(reasons, [])

    def test_adding_new_manifest_from_none_is_monotonic_if_clean(self) -> None:
        cand = {
            "schema": 1,
            "gate": [{"name": "unit", "cmd": "python3 -m unittest"}],
            "protect": ["roles.json"],
        }
        ok, reasons = policy.is_monotonic_manifest_change(None, cand)
        self.assertTrue(ok, msg=reasons)

        cand_with_allow = {
            **cand,
            "suppressions": {"allow": [{"rule": "noqa:F401", "paths": ["a.py"], "reason": "x"}]},
        }
        ok2, reasons2 = policy.is_monotonic_manifest_change(None, cand_with_allow)
        self.assertFalse(ok2)
        self.assertTrue(any("suppressions.allow" in r for r in reasons2))

    def test_broadening_covers_glob_and_removing_gate_covers_are_monotonic(self) -> None:
        base = {
            "schema": 1,
            "gate": [{"name": "g1", "cmd": "pytest", "covers": ["src/sub/**"]}],
            "verify": [{"name": "v1", "cmd": "npm test", "covers": ["web/src/app.ts"]}],
        }
        cand = {
            "schema": 1,
            "gate": [{"name": "g1", "cmd": "pytest"}],  # unconditional is stronger
            "verify": [{"name": "v1", "cmd": "npm test", "covers": ["web/**"]}],  # broader superset
        }
        ok, reasons = policy.is_monotonic_manifest_change(base, cand)
        self.assertTrue(ok, msg=reasons)

    def test_weakening_any_section_returns_false_with_reasons(self) -> None:
        base = _base_manifest()

        # 1. Removing a gate
        c_rm_gate = _base_manifest(gate=[base["gate"][0]])
        ok, rs = policy.is_monotonic_manifest_change(base, c_rm_gate)
        self.assertFalse(ok)
        self.assertTrue(any("gate 'unit' was removed" in r for r in rs), msg=rs)

        # 2. Changing gate cmd or adding covers to an unconditional gate
        c_mod_gate = _base_manifest(gate=[
            {"name": "lint", "cmd": "true"},
            {"name": "unit", "cmd": "python3 -m unittest -q", "covers": ["docs/**"]},
        ])
        ok, rs = policy.is_monotonic_manifest_change(base, c_mod_gate)
        self.assertFalse(ok)
        self.assertTrue(any("cmd changed" in r for r in rs), msg=rs)
        self.assertTrue(any("added covers restriction" in r for r in rs), msg=rs)

        # 3. Narrowing verify covers or dropping artifacts
        c_weak_v = _base_manifest(verify=[{
            "name": "web-build",
            "cmd": "cd web && npm run build",
            "covers": ["web/src/only_one.ts"],
            "artifacts": [],
        }])
        ok, rs = policy.is_monotonic_manifest_change(base, c_weak_v)
        self.assertFalse(ok)
        self.assertTrue(any("covers weakened" in r for r in rs), msg=rs)
        self.assertTrue(any("removed artifacts" in r for r in rs), msg=rs)

        # 4. Dropping protect glob
        c_drop_prot = _base_manifest(protect=["roles.json"])
        ok, rs = policy.is_monotonic_manifest_change(base, c_drop_prot)
        self.assertFalse(ok)
        self.assertTrue(any("protect globs removed" in r for r in rs), msg=rs)

        # 5. Expanding suppressions.allow (new path or new rule)
        c_exp_allow = _base_manifest(suppressions={
            "allow": [
                {"rule": "noqa:F401", "paths": ["src/legacy.py", "src/new.py"], "reason": "re-export"},
            ]
        })
        ok, rs = policy.is_monotonic_manifest_change(base, c_exp_allow)
        self.assertFalse(ok)
        self.assertTrue(any("suppressions.allow expanded" in r for r in rs), msg=rs)

        # 6. Weakening pytest
        c_weak_pt = _base_manifest(pytest=["python3", "-m", "pytest", "-k", "fast"])
        ok, rs = policy.is_monotonic_manifest_change(base, c_weak_pt)
        self.assertFalse(ok)
        self.assertTrue(any("pytest command changed" in r for r in rs), msg=rs)

        # 7. Weakening boundaries (mode, staleness, vcr_fixture, fail->warn)
        base_strict_b = _base_manifest(boundaries=[{
            **base["boundaries"][0],
            "on_env_unavailable": "fail",
        }])
        c_weak_b = _base_manifest(boundaries=[{
            "name": "xorpay-live",
            "cmd": "python3 scripts/probe_xorpay.py",
            "covers": ["src/payment/**"],
            "mode": "sandbox_live",
            "max_staleness_hours": 48,
            "on_env_unavailable": "warn_unverified",
        }])
        ok, rs = policy.is_monotonic_manifest_change(base_strict_b, c_weak_b)
        self.assertFalse(ok)
        joined = "\n".join(rs)
        self.assertIn("mode changed", joined)
        self.assertIn("on_env_unavailable", joined)
        self.assertIn("vcr_fixture", joined)
        self.assertIn("max_staleness_hours", joined)

        # 8. Invalid candidate manifest
        ok, rs = policy.is_monotonic_manifest_change(base, {"schema": 99})
        self.assertFalse(ok)
        self.assertTrue(any("invalid candidate manifest" in r for r in rs))


class TestV6CanonicalizeAndWaves(unittest.TestCase):
    def test_canonicalize_cmd_whitespace_build_clean_and_cd_preservation(self) -> None:
        self.assertEqual(policy.canonicalize_cmd("  npm   run\tcheck  "), "npm run check")
        self.assertEqual(
            policy.canonicalize_cmd("rm -rf dist && npm run build"),
            policy.canonicalize_cmd("npm run build"),
        )
        self.assertEqual(
            policy.canonicalize_cmd("rm -fr ./dist/ build .vite &&   npm  run build"),
            "npm run build",
        )
        # Directory context cd ... MUST stay intact, while clean prefix after cd is normalized
        self.assertEqual(
            policy.canonicalize_cmd("cd web && rm -rf dist && npm run build"),
            "cd web && npm run build",
        )
        self.assertEqual(
            policy.canonicalize_cmd("cd ./web/ && npm run build"),
            "cd web && npm run build",
        )
        self.assertNotEqual(
            policy.canonicalize_cmd("cd web && npm test"),
            policy.canonicalize_cmd("cd api && npm test"),
        )
        # Quoted spaces and && inside quotes must be preserved verbatim
        self.assertEqual(
            policy.canonicalize_cmd('python3 -c "print(\'a   &&   b\')"'),
            'python3 -c "print(\'a   &&   b\')"',
        )
        # Non-build-dir rm commands must NOT be stripped
        self.assertEqual(
            policy.canonicalize_cmd("rm -rf src && pytest"),
            "rm -rf src && pytest",
        )
        self.assertEqual(
            policy.canonicalize_cmd("rm -rf /tmp/data && pytest"),
            "rm -rf /tmp/data && pytest",
        )
        # Standalone rm -rf dist is not erased to empty
        self.assertEqual(policy.canonicalize_cmd("rm -rf dist"), "rm -rf dist")
        self.assertEqual(policy.canonicalize_cmd("   "), "")

    def test_plan_verify_waves_topological_and_reads_only_isolation(self) -> None:
        self.assertEqual(policy.plan_verify_waves([]), [])

        items = [
            {"name": "lint", "cmd": "lint"},
            {"name": "typecheck", "cmd": "tsc"},
            {"name": "unit", "cmd": "pytest", "depends_on": ["lint"]},
            {"name": "e2e", "cmd": "playwright", "depends_on": ["unit", "typecheck"]},
        ]
        waves = policy.plan_verify_waves(items)
        self.assertEqual([[x["name"] for x in w] for w in waves], [
            ["lint", "typecheck"],
            ["unit"],
            ["e2e"],
        ])

        # reads_only=False items run in solo waves and never race with concurrent items
        mixed = [
            {"name": "lint", "reads_only": True},
            {"name": "db-reset", "reads_only": False},
            {"name": "typecheck", "reads_only": True},
            {"name": "integration", "reads_only": True, "depends_on": ["db-reset"]},
        ]
        waves2 = policy.plan_verify_waves(mixed)
        self.assertEqual([[x["name"] for x in w] for w in waves2], [
            ["lint", "typecheck"],
            ["db-reset"],
            ["integration"],
        ])

        # Leading reads_only=False unlocks parallel dependents in wave 2
        lead_rw = [
            {"name": "build", "reads_only": False},
            {"name": "test-a", "reads_only": True, "depends_on": ["build"]},
            {"name": "test-b", "reads_only": True, "depends_on": ["build"]},
            {"name": "lint", "reads_only": True},
        ]
        waves3 = policy.plan_verify_waves(lead_rw)
        self.assertEqual([[x["name"] for x in w] for w in waves3], [
            ["build"],
            ["test-a", "test-b", "lint"],
        ])

    def test_plan_verify_waves_raises_on_cycles_unknown_and_duplicates(self) -> None:
        with self.assertRaisesRegex(ValueError, "cycle"):
            policy.plan_verify_waves([
                {"name": "a", "depends_on": ["b"]},
                {"name": "b", "depends_on": ["a"]},
            ])
        with self.assertRaisesRegex(ValueError, "itself"):
            policy.plan_verify_waves([{"name": "a", "depends_on": ["a"]}])
        with self.assertRaisesRegex(ValueError, "unknown dependency"):
            policy.plan_verify_waves([{"name": "a", "depends_on": ["ghost"]}])
        with self.assertRaisesRegex(ValueError, "duplicate"):
            policy.plan_verify_waves([{"name": "a"}, {"name": "a"}])


class TestV6BoundariesAndDiffKind(unittest.TestCase):
    def test_select_boundary_rules_and_detect_unconfigured_boundaries(self) -> None:
        rules = [
            {
                "name": "xorpay",
                "cmd": "python3 probes/xorpay.py",
                "covers": ["src/payment/**"],
                "mode": "read_only_live",
                "vcr_fixture": "fixtures/xorpay.json",
                "max_staleness_hours": 24.0,
                "on_env_unavailable": "warn_unverified",
                "timeout_s": 30,
            }
        ]
        changed = [
            "src/payment/xorpay.py",
            "api/webhooks/stripe.ts",
            "lib/http_client.py",
            "workers/crawler/goofish.py",
            "deploy/Dockerfile.prod",
            "docker-compose.yml",
            "src/utils/payload.py",       # benign, must NOT match `pay`
            "client/src/App.tsx",         # frontend dir, must NOT match http-client
            "tests/test_payment.py",      # test file, must NOT trigger warning
            "docs/webhooks.md",           # doc file, must NOT trigger warning
        ]
        selected = policy.select_boundary_rules(rules, changed)
        self.assertEqual(len(selected), 1)
        self.assertEqual(selected[0]["name"], "xorpay")
        self.assertEqual(selected[0]["matched"], ["src/payment/xorpay.py"])
        self.assertEqual(selected[0]["vcr_fixture"], "fixtures/xorpay.json")
        self.assertEqual(selected[0]["timeout_s"], 30)

        unconfigured = policy.detect_unconfigured_boundaries(changed, rules)
        self.assertEqual(unconfigured, [
            "api/webhooks/stripe.ts",
            "deploy/Dockerfile.prod",
            "docker-compose.yml",
            "lib/http_client.py",
            "workers/crawler/goofish.py",
        ])

    def test_select_verify_rules_preserves_v6_metadata(self) -> None:
        rules = [{
            "name": "e2e",
            "cmd": "npm run e2e",
            "covers": ["web/**"],
            "artifacts": ["report.json"],
            "depends_on": ["build"],
            "reads_only": False,
            "timeout_s": 90,
        }]
        sel = policy.select_verify_rules(rules, ["web/app.tsx"])
        self.assertEqual(len(sel), 1)
        self.assertEqual(sel[0]["depends_on"], ["build"])
        self.assertFalse(sel[0]["reads_only"])
        self.assertEqual(sel[0]["timeout_s"], 90)

    def test_classify_diff_path_kind(self) -> None:
        cases = {
            "package-lock.json": "lockfile",
            "web/pnpm-lock.yaml": "lockfile",
            "yarn.lock": "lockfile",
            "uv.lock": "lockfile",
            "Cargo.lock": "lockfile",
            "go.sum": "lockfile",
            "web/src/i18n/zh-CN.json": "locale",
            "app/locales/en/common.yaml": "locale",
            "translations/messages.po": "locale",
            "src/messages.en-US.json": "locale",
            "src/i18n/loader.ts": "code",
            "public/icons/logo.svg": "asset",
            "assets/banner.png": "asset",
            "static/fonts/inter.woff2": "asset",
            "dist/vendor.min.js": "asset",
            "dist/app.js.map": "asset",
            "data/export.csv": "bulk_data",
            "logs/sample.jsonl": "bulk_data",
            "tests/__snapshots__/ui.test.tsx.snap": "bulk_data",
            "tests/fixtures/huge_payload.json": "bulk_data",
            ".devloop/manifest.json": "code",
            "package.json": "code",
            "roles.json": "code",
            "scripts/devloop/policy.py": "code",
            "README.md": "code",
        }
        for path, expected in cases.items():
            self.assertEqual(policy.classify_diff_path_kind(path), expected, msg=f"path={path}")


class TestV6StateSpikeDegradeAndRiskTier(unittest.TestCase):
    def test_spike_profile_aliases_constants_eligibility_and_acceptance_floor(self) -> None:
        self.assertIn("spike", st.PROFILES)
        self.assertEqual(st.normalize_profile("spike"), "spike")
        self.assertEqual(st.normalize_profile("plan"), "spike")
        self.assertEqual(st.normalize_profile("PLAN"), "spike")
        self.assertEqual(st.PROFILE_RANK["spike"], 0)
        self.assertEqual(st.PROFILE_K["spike"], 5)
        self.assertEqual(st.PROFILE_REVIEWERS["spike"], 1)
        self.assertEqual(st.PROFILE_PLAN_REVIEWERS["spike"], 1)

        prof, notes = st.initial_profile("plan", user_requested_strict=False)
        self.assertEqual(prof, "spike")
        self.assertEqual(notes, [])

        # Doc/plan/research files stay spike
        p_doc, _ = st.compute_effective_profile(
            "spike",
            user_requested_strict=False,
            status_entries=[("A", "docs/v6-rfc.md"), ("M", "README.md"), ("A", "plans/arch.mmd")],
            manifest_protect=["roles.json"],
            sensitive_globs=["**/auth/**"],
        )
        self.assertEqual(p_doc, "spike")

        # Empty diff stays spike
        p_empty, _ = st.compute_effective_profile(
            "plan",
            user_requested_strict=False,
            status_entries=[],
            manifest_protect=[],
            sensitive_globs=[],
        )
        self.assertEqual(p_empty, "spike")

        # Code edit auto-elevates spike -> standard
        p_code, r_code = st.compute_effective_profile(
            "spike",
            user_requested_strict=False,
            status_entries=[("A", "scripts/helper.py")],
            manifest_protect=[],
            sensitive_globs=[],
        )
        self.assertEqual(p_code, "standard")
        self.assertTrue(any("spike_ineligible_non_doc" in r for r in r_code), msg=r_code)

        # Config edit auto-elevates spike -> standard
        p_cfg, _ = st.compute_effective_profile(
            "spike",
            user_requested_strict=False,
            status_entries=[("M", "pytest.ini")],
            manifest_protect=[],
            sensitive_globs=[],
        )
        self.assertEqual(p_cfg, "standard")

        # Protected or sensitive file elevates spike -> strict
        p_prot, _ = st.compute_effective_profile(
            "spike",
            user_requested_strict=False,
            status_entries=[("M", "roles.json")],
            manifest_protect=["roles.json"],
            sensitive_globs=[],
        )
        self.assertEqual(p_prot, "strict")

        # check_acceptance_floor does not require code gates or acceptance checks for spike
        spike_state = {"effective_profile": "spike", "contract": {"acceptance": []}}
        self.assertIsNone(st.check_acceptance_floor(spike_state, has_base_gates=False))

    def test_strict_secondary_failure_degradation_flag(self) -> None:
        s = _strict_slice_state(
            review_status="COMPLETED",
            reviewers={
                "reviewer_1": {"family": "claude", "status": "OK", "same_family_blind": False},
                "reviewer_2": {"family": "gemini", "status": "TIMEOUT", "same_family_blind": True},
            },
            author_family="gemini",
            partial_quorum=True,
        )

        # Default (False) preserves strict v5 quorum requirement
        ok_default, reason_default, _ = st.can_finish(
            s,
            current_tree="tree11111111",
            manifest_hash="mh1111",
            has_base_gates=True,
        )
        self.assertFalse(ok_default)
        self.assertEqual(reason_default, "INSUFFICIENT_STRICT_REVIEWERS")
        nxt_default = st.next_step(s)
        self.assertEqual(nxt_default["action"], "PAUSED_FOR_DECISION")
        self.assertEqual(nxt_default["reason"], "INSUFFICIENT_STRICT_REVIEWERS")
        self.assertEqual(nxt_default["risk_tier"], "yellow")

        # Enabled (True): >=1 cross-family OK + 2nd timed out -> satisfied!
        ok_deg, reason_deg, _ = st.can_finish(
            s,
            current_tree="tree11111111",
            manifest_hash="mh1111",
            has_base_gates=True,
            allow_primary_only_on_secondary_failure=True,
        )
        self.assertTrue(ok_deg, msg=reason_deg)
        self.assertIsNone(reason_deg)
        nxt_deg = st.next_step(s, allow_primary_only_on_secondary_failure=True)
        self.assertEqual(nxt_deg["action"], "FINISH")

        # Also accepts INSUFFICIENT status when cross-family succeeded and 2nd failed
        s_insuff = _strict_slice_state(
            review_status="INSUFFICIENT",
            reviewers={
                "reviewer_1": {"family": "claude", "status": "OK", "same_family_blind": False},
                "reviewer_2": {"family": "gpt", "status": "IDLE_TIMEOUT", "same_family_blind": False},
            },
            author_family="gemini",
        )
        ok_ins, reason_ins, _ = st.can_finish(
            s_insuff,
            current_tree="tree11111111",
            manifest_hash="mh1111",
            has_base_gates=True,
            allow_primary_only_on_secondary_failure=True,
        )
        self.assertTrue(ok_ins, msg=reason_ins)

        # Still blocks if 2nd reviewer is RUNNING!
        s_running = _strict_slice_state(
            review_status="COMPLETED",
            reviewers={
                "reviewer_1": {"family": "claude", "status": "OK", "same_family_blind": False},
                "reviewer_2": {"family": "gemini", "status": "RUNNING", "same_family_blind": True},
            },
            author_family="gemini",
        )
        ok_run, reason_run, _ = st.can_finish(
            s_running,
            current_tree="tree11111111",
            manifest_hash="mh1111",
            has_base_gates=True,
            allow_primary_only_on_secondary_failure=True,
        )
        self.assertFalse(ok_run)
        self.assertEqual(reason_run, "INSUFFICIENT_STRICT_REVIEWERS")

        # Still blocks if ONLY same-family blind reviewer succeeded while cross-family failed!
        s_same_only = _strict_slice_state(
            review_status="COMPLETED",
            reviewers={
                "reviewer_1": {"family": "claude", "status": "TIMEOUT", "same_family_blind": False},
                "reviewer_2": {"family": "gemini", "status": "OK", "same_family_blind": True},
            },
            author_family="gemini",
            partial_quorum=True,
        )
        ok_sf, reason_sf, _ = st.can_finish(
            s_same_only,
            current_tree="tree11111111",
            manifest_hash="mh1111",
            has_base_gates=True,
            allow_primary_only_on_secondary_failure=True,
        )
        self.assertFalse(ok_sf)
        self.assertEqual(reason_sf, "INSUFFICIENT_STRICT_REVIEWERS")

        # Still blocks if 0 reviewers succeeded
        s_zero = _strict_slice_state(
            review_status="COMPLETED",
            reviewers={
                "reviewer_1": {"family": "claude", "status": "TIMEOUT", "same_family_blind": False},
                "reviewer_2": {"family": "gemini", "status": "FAILED", "same_family_blind": True},
            },
            author_family="gemini",
        )
        ok_z, reason_z, _ = st.can_finish(
            s_zero,
            current_tree="tree11111111",
            manifest_hash="mh1111",
            has_base_gates=True,
            allow_primary_only_on_secondary_failure=True,
        )
        self.assertFalse(ok_z)
        self.assertEqual(reason_z, "INSUFFICIENT_STRICT_REVIEWERS")

        # Still enforces REVIEW_PROFILE_UPGRADED and STRICT_DELTA_REVIEW_REQUIRED
        s_old_prof = _strict_slice_state(
            review_status="COMPLETED",
            review_profile="standard",
            reviewers={
                "reviewer_1": {"family": "claude", "status": "OK", "same_family_blind": False},
                "reviewer_2": {"family": "gemini", "status": "TIMEOUT", "same_family_blind": True},
            },
            author_family="gemini",
        )
        ok_up, reason_up, _ = st.can_finish(
            s_old_prof,
            current_tree="tree11111111",
            manifest_hash="mh1111",
            has_base_gates=True,
            allow_primary_only_on_secondary_failure=True,
        )
        self.assertFalse(ok_up)
        self.assertEqual(reason_up, "REVIEW_PROFILE_UPGRADED")

        ok_delta, reason_delta, _ = st.can_finish(
            s,
            current_tree="tree11111111",
            manifest_hash="mh1111",
            has_base_gates=True,
            strict_delta_required=True,
            allow_primary_only_on_secondary_failure=True,
        )
        self.assertFalse(ok_delta)
        self.assertEqual(reason_delta, "STRICT_DELTA_REVIEW_REQUIRED")

    def test_risk_tier_for_pause_classification(self) -> None:
        # Green: autonomous / auto-approved / self-recoverable
        for r in (
            "MONOTONIC_MANIFEST_ENHANCEMENT",
            "BOUNDARY_ENV_UNAVAILABLE",
            "SECONDARY_REVIEWER_DEGRADED",
            "VERIFY_REQUIRED",
            "REVIEW_REQUIRED",
            "DELETED_TEST_REASON_REQUIRED",
            "checks_failed",
        ):
            self.assertEqual(st.risk_tier_for_pause(r), "green", msg=r)

        # Yellow: budget / degraded quorum / operational friction
        for r in (
            "BRANCH_BUDGET_EXCEEDED",
            "INSUFFICIENT_STRICT_REVIEWERS",
            "NO_ELIGIBLE_REVIEWER_FAMILY",
            "ALL_REVIEWERS_FAILED",
            "WORKTREE_LOCKED",
            "branch_mismatch",
        ):
            self.assertEqual(st.risk_tier_for_pause(r), "yellow", msg=r)

        # Red: hard human gates + fail-closed unknown/empty reasons
        for r in (
            "PROTECT_APPROVAL_REQUIRED",
            "STRICT_BLOCKER_DECISION_REQUIRED",
            "SUPPRESSION_APPROVAL_REQUIRED",
            "UNAUTHORIZED_SUPPRESSIONS",
            "MAIN_BRANCH_FORBIDDEN",
            "MANIFEST_WEAKENED",
            "protect_approval_required",
            "TOTALLY_UNKNOWN_GATE_REASON",
            "",
        ):
            self.assertEqual(st.risk_tier_for_pause(r), "red", msg=r)

        # _pause_next_step attaches risk_tier cleanly
        paused = _strict_slice_state()
        paused["phase"] = "PAUSED_FOR_DECISION"
        paused["pause_reason"] = "PROTECT_APPROVAL_REQUIRED"
        paused["pause_detail"] = {"paths": ["roles.json"]}
        nxt = st.next_step(paused)
        self.assertEqual(nxt["action"], "PAUSED_FOR_DECISION")
        self.assertEqual(nxt["risk_tier"], "red")


if __name__ == "__main__":
    unittest.main()
