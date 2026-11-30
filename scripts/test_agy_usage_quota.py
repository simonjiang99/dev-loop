#!/usr/bin/env python3
"""Acceptance and unit tests for Gemini `agy -p /usage` quota integration."""

from __future__ import annotations

import datetime as dt
import errno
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


def _make_agy_usage_json(
    *,
    gemini_7d_frac: object = 0.7525317,
    gemini_5h_frac: object = 0.9473686,
    gemini_7d_reset: str = "2099-01-08T07:31:36Z",
    gemini_5h_reset: str = "2099-01-01T05:05:20Z",
    omit_gemini_5h_frac: bool = False,
    tsv_5h_pct: str = "0%",
    include_5h_bucket: bool = True,
    status: str = "SUCCESS",
    prefix_log: str = "",
) -> str:
    gem_buckets: list[dict] = [
        {
            "id": "gemini-weekly",
            "name": "Weekly Limit Remaining",
            "window": "weekly",
            **({"remaining_fraction": gemini_7d_frac} if gemini_7d_frac is not None else {}),
            "reset_time": gemini_7d_reset,
        }
    ]
    if include_5h_bucket:
        b5: dict = {
            "id": "gemini-5h",
            "name": "Five Hour Limit Remaining",
            "window": "5h",
            "reset_time": gemini_5h_reset,
        }
        if not omit_gemini_5h_frac and gemini_5h_frac is not None:
            b5["remaining_fraction"] = gemini_5h_frac
        gem_buckets.append(b5)

    num_7d = float(gemini_7d_frac) if isinstance(gemini_7d_frac, (int, float)) and not isinstance(gemini_7d_frac, bool) else 0.0
    num_5h = float(gemini_5h_frac) if isinstance(gemini_5h_frac, (int, float)) and not isinstance(gemini_5h_frac, bool) else 0.0
    pct_7d = f"{round(num_7d * 100)}%"
    pct_5h = tsv_5h_pct if omit_gemini_5h_frac else f"{round(num_5h * 100)}%"
    payload = {
        "conversation_id": "",
        "status": status,
        "response": (
            f"Gemini Models\tWeekly Limit Remaining\t{pct_7d}\t{gemini_7d_reset}\n"
            f"Gemini Models\tFive Hour Limit Remaining\t{pct_5h}\t{gemini_5h_reset}\n"
            "Claude and GPT models\tWeekly Limit Remaining\t100%\t2099-01-03T01:00:04Z\n"
            "Claude and GPT models\tFive Hour Limit Remaining\t100%\t1970-01-01T00:00:00Z\n"
        ),
        "duration_seconds": 0,
        "num_turns": 0,
        "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {"name": "Gemini Models", "buckets": gem_buckets},
                    {
                        "name": "Claude and GPT models",
                        "buckets": [
                            {
                                "id": "3p-weekly",
                                "name": "Weekly Limit Remaining",
                                "window": "weekly",
                                "remaining_fraction": 1.0,
                                "reset_time": "2099-01-03T01:00:04Z",
                            },
                            {
                                "id": "3p-5h",
                                "name": "Five Hour Limit Remaining",
                                "window": "5h",
                                "remaining_fraction": 1,
                                "reset_time": "1970-01-01T00:00:00Z",
                            },
                        ],
                    },
                ]
            },
        },
    }
    return prefix_log + json.dumps(payload)


class AgyUsageQuotaTests(unittest.TestCase):
    def _cfg(self) -> dict:
        roles_p = _SCRIPTS_DIR.parent / "roles.json"
        return json.loads(roles_p.read_text(encoding="utf-8"))

    def test_parse_agy_usage_normalizes_groups_windows_omitempty_zero_and_epoch_reset(self) -> None:
        loop = _load_loop()
        self.assertTrue(hasattr(loop, "parse_agy_usage"), "loop.parse_agy_usage must exist")

        # Python 3.9-compatible RFC3339 fractional-second normalization (1-digit & 9-digit nanoseconds)
        dt1 = loop.parse_iso("2099-01-01T05:05:20.5Z")
        dt9 = loop.parse_iso("2099-01-01T05:05:20.123456789Z")
        self.assertIsNotNone(dt1)
        self.assertIsNotNone(dt9)
        self.assertEqual(dt1.microsecond, 500000)
        self.assertEqual(dt9.microsecond, 123456)

        cfg = self._cfg()
        qpol = cfg["quota_policy"]
        now = dt.datetime(2026, 11, 30, 1, 0, 0, tzinfo=dt.timezone.utc)

        # Normal healthy reading with leading log line + unused 3p epoch reset
        raw_ok = _make_agy_usage_json(
            gemini_5h_reset="1970-01-01T00:00:00Z",
            gemini_5h_frac=1.0,
            prefix_log="2026/11/30 info: startup\n",
        )
        entries, err = loop.parse_agy_usage(raw_ok)
        self.assertIsNone(err)
        self.assertIsNotNone(entries)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["provider"], "agy-cli")
        self.assertEqual(entries[0]["kind"], "subscription")
        gem_wins = [w for w in entries[0]["windows"] if w.get("pool") == "Gemini"]
        self.assertEqual({w["name"] for w in gem_wins}, {"5 hours", "7 days"})
        win_5h = next(w for w in gem_wins if w["name"] == "5 hours")
        win_7d = next(w for w in gem_wins if w["name"] == "7 days")
        self.assertNotIn("resetsAt", win_5h)
        self.assertAlmostEqual(win_7d["remaining"], 75.25317, places=4)
        src_gem = {"provider": "agy-cli", "kind": "subscription", "pool": "Gemini"}
        self.assertEqual(loop.eval_quota_source(src_gem, entries, "orchestrator", qpol, now)["state"], "OK")

        # Go `omitempty` omits remaining_fraction when 0.0 -> must evaluate to WAIT, never OK or crash
        unlock_iso = "2026-11-30T03:00:00Z"
        raw_zero = _make_agy_usage_json(omit_gemini_5h_frac=True, tsv_5h_pct="0%", gemini_5h_reset=unlock_iso)
        entries_z, err_z = loop.parse_agy_usage(raw_zero)
        self.assertIsNone(err_z)
        ev_z = loop.eval_quota_source(src_gem, entries_z, "orchestrator", qpol, now)
        self.assertEqual(ev_z["state"], "WAIT")
        self.assertEqual(ev_z["unlock_at"], loop.parse_iso(unlock_iso))

        # Omitted remaining_fraction conflicting with positive TSV % must fail closed
        raw_conflict = _make_agy_usage_json(omit_gemini_5h_frac=True, tsv_5h_pct="75%")
        entries_c, err_c = loop.parse_agy_usage(raw_conflict)
        self.assertIsNone(entries_c)
        self.assertIsNotNone(err_c)

        # 0% remaining with 1970 epoch reset omits resetsAt -> eval_quota_source halts cleanly
        raw_zero_epoch = _make_agy_usage_json(omit_gemini_5h_frac=True, tsv_5h_pct="0%", gemini_5h_reset="1970-01-01T00:00:00Z")
        entries_ze, err_ze = loop.parse_agy_usage(raw_zero_epoch)
        self.assertIsNone(err_ze)
        ev_ze = loop.eval_quota_source(src_gem, entries_ze, "orchestrator", qpol, now)
        self.assertEqual(ev_ze["state"], "HALT")

        # Missing one of the two required windows (5h / weekly) must fail closed
        entries_mw, err_mw = loop.parse_agy_usage(_make_agy_usage_json(include_5h_bucket=False))
        self.assertIsNone(entries_mw)
        self.assertIsNotNone(err_mw)

        # Out-of-range / bool remaining_fraction, plain-text CST table, and non-SUCCESS status fail closed
        for bad_raw in (
            _make_agy_usage_json(gemini_5h_frac=1.5),
            _make_agy_usage_json(gemini_5h_frac=-0.1),
            _make_agy_usage_json(gemini_5h_frac=True),
            _make_agy_usage_json(status="ERROR"),
            "Quota:\nGemini Models  Weekly Limit Remaining  75%  2026-12-03 15:31 CST\n",
        ):
            e_bad, err_bad = loop.parse_agy_usage(bad_raw)
            self.assertIsNone(e_bad)
            self.assertIsNotNone(err_bad)

    def test_fetch_quota_routes_gemini_to_agy_only_and_sanitizes_acp_env(self) -> None:
        loop = _load_loop()
        self.assertTrue(hasattr(loop, "parse_agy_usage"), "loop.parse_agy_usage must exist")
        cfg = self._cfg()

        calls: list[tuple[list[str], dict | None]] = []

        def fake_run_cmd(argv, *args, **kwargs):
            calls.append((list(argv), kwargs.get("env")))
            if argv[0] == "agy":
                return subprocess.CompletedProcess(argv, 0, _make_agy_usage_json(), "")
            raise AssertionError(f"Unexpected non-agy command when only Gemini slots are checked: {argv}")

        gemini_orch = loop.make_slot("gemini", cfg, "orchestrator")
        gemini_rev = {
            **loop.make_slot("gemini", cfg, "reviewer_1"),
            "same_family_distinct_model": True,
            "quota_sources": [{"provider": "agy", "kind": "plan", "pool": "Gemini"}],
        }
        fake_state = {
            "quota_policy": cfg["quota_policy"],
            "roles": {"orchestrator": gemini_orch, "reviewer_1": gemini_rev},
            "pause": {"last_slot_resets": {}},
        }
        t3_env = {
            "GEMINI_HOME": "/tmp/t3-acp-provider",
            "AGY_ACP_FORCE_FILE_STORAGE": "1",
            "ANTIGRAVITY_APP_DATA_DIR": "/tmp/t3-acp-provider/antigravity-acp",
            "ANTIGRAVITY_AGENT": "1",
            "SSH_CONNECTION": "127.0.0.1 0 127.0.0.1 0",
        }
        with mock.patch.dict(os.environ, t3_env, clear=False):
            os.environ.pop("DEV_LOOP_QUOTA_FILE", None)
            with mock.patch.object(loop, "run_cmd", side_effect=fake_run_cmd):
                gate = loop.eval_quota_gate(fake_state, ["orchestrator", "reviewer_1"])
                self.assertEqual(gate["decision"], "PASS", gate)
                # Shared single `agy -p /usage --output-format json` probe across both Gemini slots, zero magpie calls
                self.assertEqual(len(calls), 1)
                argv0, env0 = calls[0]
                self.assertEqual(argv0, ["agy", "-p", "/usage", "--output-format", "json"])
                self.assertIsNotNone(env0)
                self.assertIsNone(env0.get("GEMINI_HOME"))
                self.assertIsNone(env0.get("AGY_ACP_FORCE_FILE_STORAGE"))
                self.assertIsNone(env0.get("ANTIGRAVITY_APP_DATA_DIR"))
                self.assertIsNone(env0.get("SSH_CONNECTION"))
                self.assertEqual(env0.get("BROWSER"), "true")

        # Real remote SSH_CONNECTION must NOT be stripped
        calls.clear()
        with mock.patch.dict(os.environ, {"SSH_CONNECTION": "10.0.0.2 51234 10.0.0.1 22"}, clear=False):
            os.environ.pop("DEV_LOOP_QUOTA_FILE", None)
            with mock.patch.object(loop, "run_cmd", side_effect=fake_run_cmd):
                gate2 = loop.eval_quota_gate(fake_state, ["orchestrator"])
                self.assertEqual(gate2["decision"], "PASS", gate2)
                _, env_ssh = calls[0]
                self.assertNotIn("SSH_CONNECTION", env_ssh)

    def test_mixed_quota_partial_failure_user_scope_guard_and_transient_retry(self) -> None:
        loop = _load_loop()
        self.assertTrue(hasattr(loop, "parse_agy_usage"), "loop.parse_agy_usage must exist")
        cfg = self._cfg()

        long_wait_iso = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=5)).isoformat()
        far_iso = "2099-01-08T00:00:00Z"
        magpie_payload = json.dumps([
            # Stale/bogus agy-cli entry in magpie must never shadow or short-circuit live `agy -p /usage`
            {"provider": "agy-cli", "kind": "subscription", "windows": [
                {"name": "5 hours", "pool": "Gemini", "remaining": 99.0, "resetsAt": far_iso},
                {"name": "7 days", "pool": "Gemini", "remaining": 99.0, "resetsAt": far_iso},
            ]},
            {"provider": "claude", "kind": "subscription", "user": "c1", "windows": [
                {"name": "5 hours", "remaining": 85.0, "resetsAt": far_iso},
                {"name": "7 days", "remaining": 85.0, "resetsAt": far_iso},
            ]},
            {"provider": "codex", "kind": "subscription", "user": "x1", "windows": [
                {"name": "5 hours", "remaining": 85.0, "resetsAt": far_iso},
                {"name": "7 days", "remaining": 1.0, "resetsAt": long_wait_iso},
            ]},
        ])

        # 1) Auth-required failure on `agy` does NOT retry, preserves healthy `claude` from `magpie` in roster selection,
        #    and halts specifically on the `gemini` slot in `eval_quota_gate`.
        auth_calls: list[list[str]] = []

        def fake_auth_fail(argv, *args, **kwargs):
            auth_calls.append(list(argv))
            if argv[0] == "magpie":
                return subprocess.CompletedProcess(argv, 0, magpie_payload, "")
            return subprocess.CompletedProcess(argv, 1, "Authentication required. Please visit the URL to log in:\n", "")

        base_roles = {
            "orchestrator": loop.make_slot("gemini", cfg, "orchestrator"),
            "implementer": loop.make_slot("gemini", cfg, "implementer"),
        }
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DEV_LOOP_QUOTA_FILE", None)
            with mock.patch.object(loop, "_QUOTA_RETRY_SLEEP_S", 0.0), mock.patch.object(loop, "run_cmd", side_effect=fake_auth_fail):
                pairs, meta = loop.select_task_roster(cfg, "gemini", "normal", base_roles, "self", ["gemini"])
                self.assertEqual(pairs, [("claude", False)])
                self.assertEqual(meta["tier"], "normal_single_cross_family")
                # Exactly 1 magpie call + 1 agy call (no magpie retry for agy-cli, no agy retry on auth prompt)
                self.assertEqual([c[0] for c in auth_calls], ["magpie", "agy"])

                full_roles = {**base_roles, "reviewer_1": loop.make_slot("claude", cfg, "reviewer_1")}
                fake_state = {"quota_policy": cfg["quota_policy"], "roles": full_roles, "pause": {"last_slot_resets": {}}}
                gate_halt = loop.eval_quota_gate(fake_state, ["reviewer_1", "orchestrator"])
                self.assertEqual((gate_halt["decision"], gate_halt["reason"]), ("HALT", "QUOTA_SLOT_HALT"))
                self.assertEqual([h["slot"] for h in gate_halt["halts"]], ["orchestrator"])

        # 2) Transient `agy` failure retries once and succeeds; missing binary (`ENOENT`) does not retry.
        transient_calls: list[list[str]] = []

        def fake_transient(argv, *args, **kwargs):
            transient_calls.append(list(argv))
            if len(transient_calls) == 1:
                return subprocess.CompletedProcess(argv, 1, "", "temporary rpc error")
            return subprocess.CompletedProcess(argv, 0, _make_agy_usage_json(), "")

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DEV_LOOP_QUOTA_FILE", None)
            with mock.patch.object(loop, "_QUOTA_RETRY_SLEEP_S", 0.0), mock.patch.object(loop, "run_cmd", side_effect=fake_transient):
                only_gem = {"quota_policy": cfg["quota_policy"], "roles": {"orchestrator": base_roles["orchestrator"]}, "pause": {"last_slot_resets": {}}}
                gate_ok = loop.eval_quota_gate(only_gem, ["orchestrator"])
                self.assertEqual(gate_ok["decision"], "PASS", gate_ok)
                self.assertEqual(len(transient_calls), 2)

        enoent_calls: list[list[str]] = []

        def fake_enoent(argv, *args, **kwargs):
            enoent_calls.append(list(argv))
            raise FileNotFoundError(errno.ENOENT, "No such file or directory", "agy")

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DEV_LOOP_QUOTA_FILE", None)
            with mock.patch.object(loop, "_QUOTA_RETRY_SLEEP_S", 0.0), mock.patch.object(loop, "run_cmd", side_effect=fake_enoent):
                only_gem = {"quota_policy": cfg["quota_policy"], "roles": {"orchestrator": base_roles["orchestrator"]}, "pause": {"last_slot_resets": {}}}
                gate_missing = loop.eval_quota_gate(only_gem, ["orchestrator"])
                self.assertEqual((gate_missing["decision"], gate_missing["reason"]), ("HALT", "QUOTA_FETCH_FAILED"))
                self.assertEqual(len(enoent_calls), 1)

        # 3) Live `agy` cannot verify per-user filter or multi-instance account pools without DEV_LOOP_QUOTA_FILE.
        scoped_slot = {
            **loop.make_slot("gemini", cfg, "orchestrator"),
            "quota_sources": [{"provider": "agy-cli", "kind": "subscription", "pool": "Gemini", "user": "alice@example.com"}],
        }
        multi_inst_slot = {
            **loop.make_slot("gemini", cfg, "orchestrator"),
            "instances": [
                {"providerInstanceId": "antigravity_a", "quota_sources": [{"provider": "agy-cli", "kind": "subscription", "pool": "Gemini"}]},
                {"providerInstanceId": "antigravity_b", "quota_sources": [{"provider": "agy-cli", "kind": "subscription", "pool": "Gemini"}]},
            ],
        }
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DEV_LOOP_QUOTA_FILE", None)
            with mock.patch.object(loop, "run_cmd", side_effect=lambda argv, *a, **kw: subprocess.CompletedProcess(argv, 0, _make_agy_usage_json(), "")):
                for bad_slot in (scoped_slot, multi_inst_slot):
                    st = {"quota_policy": cfg["quota_policy"], "roles": {"orchestrator": bad_slot}, "pause": {"last_slot_resets": {}}}
                    g = loop.eval_quota_gate(st, ["orchestrator"])
                    self.assertEqual((g["decision"], g["reason"]), ("HALT", "QUOTA_SLOT_HALT"))


if __name__ == "__main__":
    unittest.main()
