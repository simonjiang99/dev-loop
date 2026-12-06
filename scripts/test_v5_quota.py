#!/usr/bin/env python3
"""Standalone unit tests for preserved pure devloop.quota parsers and v5 quota floor policy."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from devloop import policy, quota


class TestV5Quota(unittest.TestCase):
    def test_builtin_adapters_parse_cleanly(self) -> None:
        magpie_ad = quota.get_parser_adapter("magpie_json")
        agy_ad = quota.get_parser_adapter("agy_usage_json")
        canon_ad = quota.get_parser_adapter("canonical_json")
        self.assertIsNotNone(magpie_ad)
        self.assertIsNotNone(agy_ad)
        self.assertIsNotNone(canon_ad)
        self.assertIsNone(quota.get_parser_adapter("no_such_adapter"))

        raw_agy = json.dumps({
            "status": "SUCCESS",
            "command": {
                "name": "usage",
                "data": {
                    "groups": [{
                        "name": "Gemini Models",
                        "buckets": [
                            {"id": "gemini-weekly", "name": "Weekly Limit Remaining", "window": "weekly", "remaining_fraction": 0.75, "reset_time": "2099-01-08T00:00:00Z"},
                            {"id": "gemini-5h", "name": "Five Hour Limit Remaining", "window": "5h", "remaining_fraction": 0.90, "reset_time": "2099-01-01T05:00:00Z"},
                        ],
                    }],
                },
            },
        })
        entries, err = agy_ad.parse(raw_agy, quota.QuotaParseContext(provider="agy-cli", kind="subscription"))
        self.assertIsNone(err)
        self.assertEqual(len(entries or []), 1)
        self.assertEqual(entries[0]["provider"], "agy-cli")

    def test_parse_balance_and_iso(self) -> None:
        self.assertEqual(quota.parse_balance("$12.50"), (12.5, "USD"))
        self.assertEqual(quota.parse_balance("¥20"), (20.0, "CNY"))
        self.assertEqual(quota.parse_balance("1.5k credits"), (1500.0, "credits"))
        self.assertEqual(quota.parse_balance("bad"), (None, None))
        dt_val = quota.parse_iso("2099-01-01T05:00:00Z")
        self.assertIsNotNone(dt_val)
        self.assertIsNone(quota.parse_iso("not-a-date"))

    def test_eval_family_quota_floors(self) -> None:
        fam = {"quota_sources": [{"provider": "codex", "kind": "subscription"}]}
        qpol = {"role_floors": {"reviewer": {"5h": 10.0, "7d": 8.0}}, "ignored_windows": ["Image generation"]}
        ok, _ = policy.eval_family_quota_ok(
            fam,
            [{"provider": "codex", "kind": "subscription", "windows": [
                {"name": "5 hours", "remaining": 25.0},
                {"name": "7 days", "remaining": 15.0},
                {"name": "Image generation", "remaining": 0.0},
            ]}],
            qpol,
            parse_balance_fn=quota.parse_balance,
        )
        self.assertTrue(ok)

        low_ok, why = policy.eval_family_quota_ok(
            fam,
            [{"provider": "codex", "kind": "subscription", "windows": [
                {"name": "5 hours", "remaining": 4.0, "resetsAt": "2099-01-01T05:00:00Z"},
                {"name": "7 days", "remaining": 50.0},
            ]}],
            qpol,
            parse_balance_fn=quota.parse_balance,
        )
        self.assertFalse(low_ok)
        self.assertIn("4.0% < 10.0%", why)


if __name__ == "__main__":
    unittest.main()
