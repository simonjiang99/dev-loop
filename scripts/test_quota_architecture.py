#!/usr/bin/env python3
"""Acceptance and unit tests for decoupled Quota Transports and Quota Parser Adapters."""

from __future__ import annotations

import email.message
import http.client
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

_SCRIPTS_DIR = Path(__file__).resolve().parent


def _load_loop():
    if str(_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPTS_DIR))
    from test_loop import load_loop_module
    return load_loop_module()


class _FakeHttpResponse:
    def __init__(self, body: bytes, status: int = 200) -> None:
        self._buf = io.BytesIO(body)
        self.status = status

    def read(self, amt: int | None = None) -> bytes:
        return self._buf.read() if amt is None else self._buf.read(amt)

    def __enter__(self) -> _FakeHttpResponse:
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False


def _http_error(url: str, code: int, msg: str = "err") -> urllib.error.HTTPError:
    hdrs = email.message.Message()
    return urllib.error.HTTPError(url, code, msg, hdrs, io.BytesIO(b"secret-upstream-body"))


def _agy_json_payload(rem_frac: float = 0.85) -> str:
    return json.dumps({
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "groups": [{
                    "name": "Gemini Models",
                    "buckets": [
                        {"id": "gemini-weekly", "name": "Weekly Limit Remaining", "window": "weekly", "remaining_fraction": rem_frac, "reset_time": "2099-01-08T00:00:00Z"},
                        {"id": "gemini-5h", "name": "Five Hour Limit Remaining", "window": "5h", "remaining_fraction": rem_frac, "reset_time": "2099-01-01T05:00:00Z"},
                    ],
                }],
            },
        },
    })


class QuotaArchitectureTests(unittest.TestCase):
    def _cfg(self) -> dict:
        return json.loads((_SCRIPTS_DIR.parent / "roles.json").read_text(encoding="utf-8"))

    def test_pure_parser_adapters_decoupled_from_transport_and_finite_guards(self) -> None:
        loop = _load_loop()
        self.assertTrue(hasattr(loop, "quota"), "loop must import pure devloop.quota module")
        quota_mod = loop.quota
        self.assertNotIn("subprocess", quota_mod.__dict__)
        self.assertNotIn("urllib", quota_mod.__dict__)

        # Built-in adapters resolve by name and parse raw strings with zero I/O
        magpie_ad = quota_mod.get_parser_adapter("magpie_json")
        agy_ad = quota_mod.get_parser_adapter("agy_usage_json")
        canon_ad = quota_mod.get_parser_adapter("canonical_json")
        self.assertIsNotNone(magpie_ad)
        self.assertIsNotNone(agy_ad)
        self.assertIsNotNone(canon_ad)
        self.assertIsNone(quota_mod.get_parser_adapter("nonexistent_adapter"))

        # Canonical adapter: stamps unique (provider, kind) on single unlabeled object, rejects multi-target ambiguity
        single_ctx = quota_mod.QuotaParseContext(
            provider="relay-sub",
            kind="subscription",
            requested_targets=(("relay-sub", "subscription"),),
        )
        raw_single = json.dumps({
            "windows": [
                {"name": "5 hours", "remaining": 72.5, "resetsAt": "2099-01-01T05:00:00Z"},
                {"name": "7 days", "remaining": 64.0, "resetsAt": "2099-01-08T00:00:00Z"},
            ]
        })
        c_entries, c_err = canon_ad.parse(raw_single, single_ctx)
        self.assertIsNone(c_err)
        self.assertEqual(len(c_entries), 1)
        self.assertEqual((c_entries[0]["provider"], c_entries[0]["kind"]), ("relay-sub", "subscription"))

        ambig_ctx = quota_mod.QuotaParseContext(
            requested_targets=(("p1", "subscription"), ("p2", "subscription")),
        )
        amb_entries, amb_err = canon_ad.parse(raw_single, ambig_ctx)
        self.assertIsNone(amb_entries)
        self.assertIsNotNone(amb_err)

        # Custom registered parser adapter plug-in
        class _CustomCsvAdapter:
            name = "test_csv_quota"

            def parse(self, raw: str, ctx=None):
                prov, kind = (ctx.requested_targets[0] if ctx and ctx.requested_targets else ("csv", "subscription"))
                rem = float(raw.strip())
                return [{
                    "provider": prov,
                    "kind": kind,
                    "windows": [
                        {"name": "5 hours", "remaining": rem, "resetsAt": "2099-01-01T05:00:00Z"},
                        {"name": "7 days", "remaining": rem, "resetsAt": "2099-01-08T00:00:00Z"},
                    ],
                }], None

            def is_non_retryable_error(self, err: str) -> bool:
                return False

        quota_mod.register_parser_adapter(_CustomCsvAdapter())
        csv_entries, csv_err = quota_mod.get_parser_adapter("test_csv_quota").parse("88.0", single_ctx)
        self.assertIsNone(csv_err)
        self.assertEqual(csv_entries[0]["windows"][0]["remaining"], 88.0)

        # Non-finite float("inf") / float("nan") must fail closed in parse_balance and eval_quota_source
        self.assertEqual(loop.parse_balance(float("inf")), (None, None))
        self.assertEqual(loop.parse_balance(float("nan")), (None, None))
        cfg = self._cfg()
        now = loop.now_utc()
        inf_bal_res = loop.eval_quota_source(
            {"provider": "r1", "kind": "balance"},
            [{"provider": "r1", "kind": "balance", "balance": float("inf")}],
            "reviewer",
            cfg["quota_policy"],
            now,
        )
        self.assertEqual(inf_bal_res["state"], "HALT")
        nan_win_res = loop.eval_quota_source(
            {"provider": "c1", "kind": "subscription"},
            [{"provider": "c1", "kind": "subscription", "windows": [{"name": "5 hours", "remaining": float("nan"), "resetsAt": "2099-01-01T00:00:00Z"}]}],
            "reviewer",
            cfg["quota_policy"],
            now,
        )
        self.assertEqual(nan_win_res["state"], "HALT")

        # DEV_LOOP_QUOTA_FILE + DEV_LOOP_QUOTA_ADAPTER support
        with tempfile.TemporaryDirectory() as td:
            agy_file = Path(td) / "agy_usage.json"
            agy_file.write_text(_agy_json_payload(0.91), encoding="utf-8")
            with mock.patch.dict(os.environ, {"DEV_LOOP_QUOTA_FILE": str(agy_file), "DEV_LOOP_QUOTA_ADAPTER": "agy_usage_json"}, clear=False):
                gem_slot = loop.make_slot("gemini", cfg, "orchestrator")
                st = {"quota_policy": cfg["quota_policy"], "roles": {"orchestrator": gem_slot}, "pause": {"last_slot_resets": {}}}
                self.assertEqual(loop.eval_quota_gate(st, ["orchestrator"])["decision"], "PASS")
            with mock.patch.dict(os.environ, {"DEV_LOOP_QUOTA_FILE": str(agy_file), "DEV_LOOP_QUOTA_ADAPTER": "unknown_xyz"}, clear=False):
                g_bad = loop.eval_quota_gate(st, ["orchestrator"])
                self.assertEqual((g_bad["decision"], g_bad["reason"]), ("HALT", "QUOTA_FETCH_FAILED"))

    def test_http_cli_file_transports_and_security_guards(self) -> None:
        loop = _load_loop()
        self.assertTrue(hasattr(loop, "HttpQuotaTransport"), "loop.HttpQuotaTransport must exist")
        self.assertTrue(hasattr(loop, "CliQuotaTransport"), "loop.CliQuotaTransport must exist")
        self.assertTrue(hasattr(loop, "FileQuotaTransport"), "loop.FileQuotaTransport must exist")

        # 1) HTTPS + token_env injects Authorization header at call time; 503 retries once -> 200 succeeds
        seen_reqs = []

        def fake_http_503_then_200(req, timeout=15):
            seen_reqs.append((req.full_url, dict(req.header_items()), timeout))
            if len(seen_reqs) == 1:
                raise _http_error(req.full_url, 503, "Service Unavailable")
            body = json.dumps({"balance": "$42.00"}).encode("utf-8")
            return _FakeHttpResponse(body, 200)

        cfg = self._cfg()
        http_slot = {
            **loop.make_slot("gpt", cfg, "reviewer_1"),
            "quota_sources": [{
                "provider": "custom-relay",
                "kind": "balance",
                "adapter": "canonical_json",
                "transport": {
                    "kind": "http",
                    "url": "https://quota.example.com/v1/balance",
                    "token_env": "TEST_RELAY_TOKEN",
                    "timeout_s": 9,
                },
            }],
        }
        st = {"quota_policy": cfg["quota_policy"], "roles": {"reviewer_1": http_slot}, "pause": {"last_slot_resets": {}}}
        with mock.patch.dict(os.environ, {"TEST_RELAY_TOKEN": "tok-secret-999"}, clear=False):
            os.environ.pop("DEV_LOOP_QUOTA_FILE", None)
            os.environ.pop("DEV_LOOP_QUOTA_ADAPTER", None)
            with mock.patch.object(loop, "_QUOTA_RETRY_SLEEP_S", 0.0), mock.patch.object(loop, "http_open", side_effect=fake_http_503_then_200):
                gate = loop.eval_quota_gate(st, ["reviewer_1"])
                self.assertEqual(gate["decision"], "PASS", gate)
                self.assertEqual(len(seen_reqs), 2)
                hdr_lower = {k.lower(): v for k, v in seen_reqs[0][1].items()}
                self.assertEqual(hdr_lower.get("authorization"), "Bearer tok-secret-999")

        # 2) HTTP 401 fails fast without retry and redacts upstream body
        calls_401 = []

        def fake_http_401(req, timeout=15):
            calls_401.append(req.full_url)
            raise _http_error(req.full_url, 401, "Unauthorized")

        with mock.patch.dict(os.environ, {"TEST_RELAY_TOKEN": "tok-secret-999"}, clear=False):
            os.environ.pop("DEV_LOOP_QUOTA_FILE", None)
            with mock.patch.object(loop, "_QUOTA_RETRY_SLEEP_S", 0.0), mock.patch.object(loop, "http_open", side_effect=fake_http_401):
                g401 = loop.eval_quota_gate(st, ["reviewer_1"])
                self.assertEqual(g401["decision"], "HALT")
                self.assertEqual(len(calls_401), 1)
                self.assertNotIn("secret-upstream-body", json.dumps(g401))
                self.assertNotIn("tok-secret-999", json.dumps(g401))

        # 3) Security guards: HTTP (non-HTTPS) with token_env, URL userinfo, inline Authorization header, 302 redirect, and >1MiB body
        for bad_transport in (
            {"kind": "http", "url": "http://quota.example.com/v1/balance", "token_env": "TEST_RELAY_TOKEN"},
            {"kind": "http", "url": "https://user:pass@quota.example.com/v1/balance"},
            {"kind": "http", "url": "https://quota.example.com/v1/balance", "headers": {"Authorization": "Bearer inline-secret"}},
            {"kind": "http", "url": "file:///etc/passwd"},
        ):
            bad_slot = {
                **http_slot,
                "quota_sources": [{"provider": "custom-relay", "kind": "balance", "transport": bad_transport}],
            }
            st_bad = {"quota_policy": cfg["quota_policy"], "roles": {"reviewer_1": bad_slot}, "pause": {"last_slot_resets": {}}}
            with mock.patch.dict(os.environ, {"TEST_RELAY_TOKEN": "tok-secret-999"}, clear=False):
                os.environ.pop("DEV_LOOP_QUOTA_FILE", None)
                g_sec = loop.eval_quota_gate(st_bad, ["reviewer_1"])
                self.assertEqual(g_sec["decision"], "HALT", f"Expected HALT for {bad_transport}: {g_sec}")

        # 302 redirect and oversized payload fail closed without retry
        for side_eff in (
            lambda req, timeout=15: (_ for _ in ()).throw(_http_error(req.full_url, 302, "Found")),
            lambda req, timeout=15: _FakeHttpResponse(b"x" * (1_048_576 + 10), 200),
        ):
            n_calls = []

            def wrapped(req, timeout=15, _se=side_eff):
                n_calls.append(1)
                return _se(req, timeout=timeout)

            with mock.patch.dict(os.environ, {"TEST_RELAY_TOKEN": "tok-secret-999"}, clear=False):
                os.environ.pop("DEV_LOOP_QUOTA_FILE", None)
                with mock.patch.object(loop, "_QUOTA_RETRY_SLEEP_S", 0.0), mock.patch.object(loop, "http_open", side_effect=wrapped):
                    g_lim = loop.eval_quota_gate(st, ["reviewer_1"])
                    self.assertEqual(g_lim["decision"], "HALT")
                    self.assertEqual(len(n_calls), 1)

        # 4) http.client.HTTPException (IncompleteRead / BadStatusLine) caught as retryable transport error without crashing
        for http_exc in (http.client.IncompleteRead(b"partial", 10), http.client.BadStatusLine("corrupt")):
            with mock.patch.object(loop, "http_open", side_effect=http_exc):
                tr_exc = loop.HttpQuotaTransport("https://quota.example.com/v1/balance").fetch()
                self.assertIsNone(tr_exc.payload)
                self.assertTrue(tr_exc.retryable)
                self.assertIn(type(http_exc).__name__, tr_exc.error or "")

    def test_channel_attribution_coalescing_override_and_multi_instance_isolation(self) -> None:
        loop = _load_loop()
        self.assertTrue(hasattr(loop, "HttpQuotaTransport"), "loop.HttpQuotaTransport must exist")
        cfg = self._cfg()

        # 1) Channel coalescing: 2 slots with identical (transport, adapter) make 1 HTTP call
        shared_transport = {"kind": "http", "url": "https://quota.example.com/v1/quotas"}
        shared_payload = json.dumps([
            {"provider": "claude", "kind": "subscription", "windows": [
                {"name": "5 hours", "remaining": 80.0, "resetsAt": "2099-01-01T05:00:00Z"},
                {"name": "7 days", "remaining": 80.0, "resetsAt": "2099-01-08T00:00:00Z"},
            ]},
            {"provider": "codex", "kind": "subscription", "windows": [
                {"name": "5 hours", "remaining": 80.0, "resetsAt": "2099-01-01T05:00:00Z"},
                {"name": "7 days", "remaining": 80.0, "resetsAt": "2099-01-08T00:00:00Z"},
            ]},
        ]).encode("utf-8")
        http_count = []

        def fake_coalesced_http(req, timeout=15):
            http_count.append(req.full_url)
            return _FakeHttpResponse(shared_payload, 200)

        s1 = {
            **loop.make_slot("claude", cfg, "reviewer_1"),
            "quota_sources": [{"provider": "claude", "kind": "subscription", "adapter": "magpie_json", "transport": shared_transport}],
        }
        s2 = {
            **loop.make_slot("gpt", cfg, "reviewer_2"),
            "quota_sources": [{"provider": "codex", "kind": "subscription", "adapter": "magpie_json", "transport": shared_transport}],
        }
        st_coal = {"quota_policy": cfg["quota_policy"], "roles": {"reviewer_1": s1, "reviewer_2": s2}, "pause": {"last_slot_resets": {}}}
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DEV_LOOP_QUOTA_FILE", None)
            os.environ.pop("DEV_LOOP_QUOTA_ADAPTER", None)
            with mock.patch.object(loop, "http_open", side_effect=fake_coalesced_http):
                self.assertEqual(loop.eval_quota_gate(st_coal, ["reviewer_1", "reviewer_2"])["decision"], "PASS")
                self.assertEqual(len(http_count), 1)

        # 2) Channel attribution isolation: healthy Magpie `claude` entry MUST NOT let a failing custom HTTP `claude` channel pass!
        magpie_claude_ok = json.dumps([
            {"provider": "claude", "kind": "subscription", "windows": [
                {"name": "5 hours", "remaining": 95.0, "resetsAt": "2099-01-01T05:00:00Z"},
                {"name": "7 days", "remaining": 95.0, "resetsAt": "2099-01-08T00:00:00Z"},
            ]},
        ])
        slot_magpie_claude = loop.make_slot("claude", cfg, "orchestrator")
        slot_http_claude_broken = {
            **loop.make_slot("claude", cfg, "reviewer_1"),
            "quota_sources": [{
                "provider": "claude",
                "kind": "subscription",
                "adapter": "canonical_json",
                "transport": {"kind": "http", "url": "https://broken.example.com/claude"},
            }],
        }
        st_iso = {
            "quota_policy": cfg["quota_policy"],
            "roles": {"orchestrator": slot_magpie_claude, "reviewer_1": slot_http_claude_broken},
            "pause": {"last_slot_resets": {}},
        }
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DEV_LOOP_QUOTA_FILE", None)
            with (
                mock.patch.object(loop, "_QUOTA_RETRY_SLEEP_S", 0.0),
                mock.patch.object(loop, "run_cmd", side_effect=lambda argv, *a, **kw: subprocess.CompletedProcess(argv, 0, magpie_claude_ok, "")),
                mock.patch.object(loop, "http_open", side_effect=lambda req, timeout=15: (_ for _ in ()).throw(_http_error(req.full_url, 500))),
            ):
                g_iso = loop.eval_quota_gate(st_iso, ["orchestrator", "reviewer_1"])
                self.assertEqual((g_iso["decision"], g_iso["reason"]), ("HALT", "QUOTA_SLOT_HALT"))
                self.assertEqual([h["slot"] for h in g_iso["halts"]], ["reviewer_1"])

        # 3) Explicit invalid adapter/transport MUST beat `allow_unmetered: True`
        unmetered_bad = {
            **loop.make_slot("gpt", cfg, "reviewer_1"),
            "quota_sources": [{
                "provider": "relay-u",
                "kind": "balance",
                "allow_unmetered": True,
                "adapter": "no_such_adapter",
                "transport": {"kind": "http", "url": "https://quota.example.com/u"},
            }],
        }
        st_unm = {"quota_policy": cfg["quota_policy"], "roles": {"reviewer_1": unmetered_bad}, "pause": {"last_slot_resets": {}}}
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DEV_LOOP_QUOTA_FILE", None)
            g_unm = loop.eval_quota_gate(st_unm, ["reviewer_1"])
            self.assertEqual((g_unm["decision"], g_unm["reason"]), ("HALT", "QUOTA_SLOT_HALT"))

        # 4) Multi-instance custom channels: shared unscoped channel halts; distinct per-instance channels fail over cleanly!
        shared_inst_slot = {
            **loop.make_slot("gpt", cfg, "reviewer_1"),
            "instances": [
                {"providerInstanceId": "codex_a", "quota_sources": [{"provider": "codex", "kind": "subscription", "adapter": "canonical_json", "transport": {"kind": "http", "url": "https://q.example.com/shared"}}]},
                {"providerInstanceId": "codex_b", "quota_sources": [{"provider": "codex", "kind": "subscription", "adapter": "canonical_json", "transport": {"kind": "http", "url": "https://q.example.com/shared"}}]},
            ],
        }
        distinct_inst_slot = {
            **loop.make_slot("gpt", cfg, "reviewer_1"),
            "instances": [
                {"providerInstanceId": "codex_a", "quota_sources": [{"provider": "codex", "kind": "subscription", "adapter": "canonical_json", "transport": {"kind": "http", "url": "https://q.example.com/acct", "token_env": "TOK_A"}}]},
                {"providerInstanceId": "codex_b", "quota_sources": [{"provider": "codex", "kind": "subscription", "adapter": "canonical_json", "transport": {"kind": "http", "url": "https://q.example.com/acct", "token_env": "TOK_B"}}]},
            ],
        }
        soon_iso = (loop.now_utc() + loop.dt.timedelta(hours=1)).isoformat()

        def fake_per_token_http(req, timeout=15):
            hdrs = {k.lower(): v for k, v in req.header_items()}
            rem = 0.0 if hdrs.get("authorization") == "Bearer token-a" else 90.0
            body = json.dumps({"windows": [
                {"name": "5 hours", "remaining": rem, "resetsAt": soon_iso},
                {"name": "7 days", "remaining": 90.0, "resetsAt": "2099-01-08T00:00:00Z"},
            ]}).encode("utf-8")
            return _FakeHttpResponse(body, 200)

        with mock.patch.dict(os.environ, {"TOK_A": "token-a", "TOK_B": "token-b"}, clear=False):
            os.environ.pop("DEV_LOOP_QUOTA_FILE", None)
            with mock.patch.object(loop, "http_open", side_effect=fake_per_token_http):
                st_sh = {"quota_policy": cfg["quota_policy"], "roles": {"reviewer_1": shared_inst_slot}, "pause": {"last_slot_resets": {}}}
                self.assertEqual(loop.eval_quota_gate(st_sh, ["reviewer_1"])["decision"], "HALT")

                st_dist = {"quota_policy": cfg["quota_policy"], "roles": {"reviewer_1": distinct_inst_slot}, "pause": {"last_slot_resets": {}}}
                g_dist = loop.eval_quota_gate(st_dist, ["reviewer_1"])
                self.assertEqual(g_dist["decision"], "PASS", g_dist)
                self.assertEqual(distinct_inst_slot["active_instance_id"], "codex_b")

        # 5) Distinct-provider instances sharing builtin:magpie succeed (entries are already separated by provider)
        magpie_dp = json.dumps([
            {"provider": "claude-code", "kind": "subscription", "windows": [
                {"name": "5 hours", "remaining": 0.0, "resetsAt": soon_iso},
                {"name": "7 days", "remaining": 80.0, "resetsAt": "2099-01-08T00:00:00Z"},
            ]},
            {"provider": "openrouter-sub", "kind": "subscription", "windows": [
                {"name": "5 hours", "remaining": 88.0, "resetsAt": "2099-01-01T05:00:00Z"},
                {"name": "7 days", "remaining": 88.0, "resetsAt": "2099-01-08T00:00:00Z"},
            ]},
        ])
        dp_slot = {
            **loop.make_slot("claude", cfg, "reviewer_1"),
            "instances": [
                {"providerInstanceId": "inst_a", "quota_sources": [{"provider": "claude-code", "kind": "subscription"}]},
                {"providerInstanceId": "inst_b", "quota_sources": [{"provider": "openrouter-sub", "kind": "subscription"}]},
            ],
        }
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DEV_LOOP_QUOTA_FILE", None)
            with mock.patch.object(loop, "run_cmd", side_effect=lambda argv, *a, **kw: subprocess.CompletedProcess(argv, 0, magpie_dp, "")):
                g_dp = loop.eval_quota_gate({"quota_policy": cfg["quota_policy"], "roles": {"reviewer_1": dp_slot}, "pause": {"last_slot_resets": {}}}, ["reviewer_1"])
                self.assertEqual(g_dp["decision"], "PASS", g_dp)
                self.assertEqual(dp_slot["active_instance_id"], "inst_b")

        # 6) Mixed scoped (`agy-cli` with user) + unscoped (`agy`) in builtin:agy stamps unscoped provider accurately
        s_scoped = {
            **loop.make_slot("gemini", cfg, "orchestrator"),
            "quota_sources": [{"provider": "agy-cli", "kind": "subscription", "pool": "Gemini", "user": "u1"}],
        }
        s_unscoped = {
            **loop.make_slot("gemini", cfg, "reviewer_1"),
            "quota_sources": [{"provider": "agy", "kind": "subscription", "pool": "Gemini"}],
        }
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DEV_LOOP_QUOTA_FILE", None)
            with mock.patch.object(loop, "run_cmd", side_effect=lambda argv, *a, **kw: subprocess.CompletedProcess(argv, 0, _agy_json_payload(0.9), "")):
                g_mix = loop.eval_quota_gate(
                    {"quota_policy": cfg["quota_policy"], "roles": {"orchestrator": s_scoped, "reviewer_1": s_unscoped}, "pause": {"last_slot_resets": {}}},
                    ["orchestrator", "reviewer_1"],
                )
                self.assertEqual([h["slot"] for h in g_mix["halts"]], ["orchestrator"])


if __name__ == "__main__":
    unittest.main()
