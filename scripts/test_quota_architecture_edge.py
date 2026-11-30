#!/usr/bin/env python3
"""Edge regression tests for HTTP header encoding, builtin adapter coalescing, and blank user filters."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

_SCRIPTS_DIR = Path(__file__).resolve().parent


def _load_loop():
    if str(_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPTS_DIR))
    from test_loop import load_loop_module
    return load_loop_module()


class QuotaArchitectureEdgeTests(unittest.TestCase):
    def _cfg(self) -> dict:
        return json.loads((_SCRIPTS_DIR.parent / "roles.json").read_text(encoding="utf-8"))

    def test_non_latin1_http_headers_and_tokens_fail_closed_per_channel_without_crashing(self) -> None:
        loop = _load_loop()
        cfg = self._cfg()

        magpie_claude_ok = json.dumps([
            {"provider": "claude", "kind": "subscription", "windows": [
                {"name": "5 hours", "remaining": 90.0, "resetsAt": "2099-01-01T05:00:00Z"},
                {"name": "7 days", "remaining": 90.0, "resetsAt": "2099-01-08T00:00:00Z"},
            ]},
        ])
        healthy_claude = loop.make_slot("claude", cfg, "orchestrator")
        bad_tok_slot = {
            **loop.make_slot("gpt", cfg, "reviewer_1"),
            "quota_sources": [{
                "provider": "relay",
                "kind": "balance",
                "transport": {"kind": "http", "url": "https://127.0.0.1:9/q", "token_env": "QTOK_NON_LATIN1"},
            }],
        }
        bad_hdr_slot = {
            **loop.make_slot("gpt", cfg, "reviewer_2"),
            "quota_sources": [{
                "provider": "relay2",
                "kind": "balance",
                "transport": {"kind": "http", "url": "http://127.0.0.1:9/q", "headers": {"X-Q": "中"}},
            }],
        }
        st = {
            "quota_policy": cfg["quota_policy"],
            "roles": {"orchestrator": healthy_claude, "reviewer_1": bad_tok_slot, "reviewer_2": bad_hdr_slot},
            "pause": {"last_slot_resets": {}},
        }
        with mock.patch.dict(os.environ, {"QTOK_NON_LATIN1": "tök€n"}, clear=False):
            os.environ.pop("DEV_LOOP_QUOTA_FILE", None)
            with mock.patch.object(loop, "run_cmd", side_effect=lambda argv, *a, **kw: subprocess.CompletedProcess(argv, 0, magpie_claude_ok, "")):
                gate = loop.eval_quota_gate(st, ["orchestrator", "reviewer_1", "reviewer_2"])
                self.assertEqual((gate["decision"], gate["reason"]), ("HALT", "QUOTA_SLOT_HALT"))
                self.assertEqual([h["slot"] for h in gate["halts"]], ["reviewer_1", "reviewer_2"])
                self.assertNotIn("tök€n", json.dumps(gate, ensure_ascii=False))

        # Direct HttpQuotaTransport with raw non-latin-1 header also catches ValueError without raising
        direct_tr = loop.HttpQuotaTransport("http://127.0.0.1:9/q", headers={"X-Raw": "中"}).fetch()
        self.assertIsNone(direct_tr.payload)
        self.assertFalse(direct_tr.retryable)

    def test_explicit_default_adapter_coalescing_and_blank_user_compatibility(self) -> None:
        loop = _load_loop()
        cfg = self._cfg()

        # Explicit adapter matching builtin default coalesces into builtin:magpie / builtin:agy
        self.assertEqual(
            loop.quota.source_channel_id({"provider": "codex", "kind": "subscription", "adapter": "magpie_json"}, cfg["quota_policy"]),
            "builtin:magpie",
        )
        self.assertEqual(
            loop.quota.source_channel_id({"provider": "agy-cli", "kind": "subscription", "adapter": "agy_usage_json"}, cfg["quota_policy"]),
            "builtin:agy",
        )

        # Blank-string user filter is treated as absent (not an invalid config HALT)
        magpie_out = json.dumps([
            {"provider": "claude", "kind": "subscription", "user": "alice@example.com", "windows": [
                {"name": "5 hours", "remaining": 85.0, "resetsAt": "2099-01-01T05:00:00Z"},
                {"name": "7 days", "remaining": 85.0, "resetsAt": "2099-01-08T00:00:00Z"},
            ]},
        ])
        blank_user_slot = {
            **loop.make_slot("claude", cfg, "reviewer_1"),
            "quota_sources": [{"provider": "claude", "kind": "subscription", "user": ""}],
        }
        explicit_magpie_slot = {
            **loop.make_slot("claude", cfg, "orchestrator"),
            "quota_sources": [{"provider": "claude", "kind": "subscription", "adapter": "magpie_json"}],
        }
        calls = []

        def fake_cmd(argv, *a, **kw):
            calls.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, magpie_out, "")

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DEV_LOOP_QUOTA_FILE", None)
            with mock.patch.object(loop, "run_cmd", side_effect=fake_cmd):
                st = {
                    "quota_policy": cfg["quota_policy"],
                    "roles": {"orchestrator": explicit_magpie_slot, "reviewer_1": blank_user_slot},
                    "pause": {"last_slot_resets": {}},
                }
                gate = loop.eval_quota_gate(st, ["orchestrator", "reviewer_1"])
                self.assertEqual(gate["decision"], "PASS", gate)
                # Coalesced into a single magpie call
                self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
