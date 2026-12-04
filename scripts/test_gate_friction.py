#!/usr/bin/env python3
"""Acceptance and regression tests for Dev-Loop v4 gate friction fixes."""

from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

_test_loop = importlib.import_module("test_loop")
PASS = _test_loop.PASS
_V4Harness = _test_loop._V4Harness
load_loop_module = _test_loop.load_loop_module
make_quota_json = _test_loop.make_quota_json
run_git = _test_loop.run_git


def _f(severity: str, file: str, cls: str = "correctness", line: int = 1) -> dict:
    return {
        "severity": severity,
        "class": cls,
        "file": file,
        "line": line,
        "summary": f"{cls} issue on {file}:{line}",
        "failure_scenario": f"Concrete failure when {file}:{line} is executed as written.",
        "fix": f"Update {file}:{line}.",
    }


def _reply(new: list | None = None, disp: dict | None = None) -> str:
    return json.dumps({"dispositions": disp or {}, "new": new or []})


class GateFrictionTests(_V4Harness):
    def test_acc_pass_test_files_not_flagged_as_harness_while_gate_tests_stay_watched(self) -> None:
        self.commit({
            ".devloop/manifest.json": json.dumps({
                "schema": 1,
                "gate": [{"name": "gate-tests", "cmd": "python3 -m pytest -q tests/test_gate.py"}],
            }),
            "tests/test_gate.py": "def test_gate_ok():\n    assert True\n",
            "server/admin.test.ts": "// existing product tests\n",
            "tools/verify_helper.py": "import sys\nsys.exit(0)\n",
        })
        tdir = self.create_task("11-26-har-pass")
        (self.repo / tdir / "prd.md").write_text(
            "# PRD\n```acceptance\n"
            "pass: grep -q 'new_admin_case' server/admin.test.ts && python3 tools/verify_helper.py\n"
            "```\n",
            encoding="utf-8",
        )
        run_id = self.start(tdir)["run_id"]
        (self.repo / "app.py").write_text("x = 2\n", encoding="utf-8")
        (self.repo / "server/admin.test.ts").write_text("// existing product tests\n// new_admin_case\n", encoding="utf-8")

        snap = self.snapshot(run_id)
        self.assertEqual(snap["action"], "REVIEW")

        for j in snap["jobs"]:
            self.write_reply(j, PASS)
        self.assertEqual(self.ingest(run_id)["action"], "FINISH_TASK")

        # Non-test helper scripts in `pass:` and test files in `manifest.gate` MUST still trigger harness drift.
        (self.repo / "tools/verify_helper.py").write_text("import sys\n# drifted\nsys.exit(0)\n", encoding="utf-8")
        fc_helper = self.snapshot(run_id)
        self.assertEqual(
            (fc_helper["action"], fc_helper["reason"], [d["path"] for d in fc_helper["harness"]["drift"]]),
            ("FIX_CHECKS", "UNAPPROVED_SUPPRESSION_OR_HARNESS", ["tools/verify_helper.py"]),
        )
        run_git(self.repo, "checkout", "--", "tools/verify_helper.py")

        (self.repo / "tests/test_gate.py").write_text("def test_gate_ok():\n    assert 1 == 1\n", encoding="utf-8")
        fc_gate = self.snapshot(run_id)
        self.assertEqual(
            (fc_gate["action"], fc_gate["reason"], [d["path"] for d in fc_gate["harness"]["drift"]]),
            ("FIX_CHECKS", "UNAPPROVED_SUPPRESSION_OR_HARNESS", ["tests/test_gate.py"]),
        )

    def test_per_item_harness_approval_survives_subset_rework_and_flags_only_new_item(self) -> None:
        self.commit({
            ".devloop/manifest.json": json.dumps({
                "schema": 1,
                "gate": [{"name": "g", "cmd": "true || npm run test || make check"}],
            }),
            "package.json": '{"name": "srv", "dependencies": {}}\n',
            "Makefile": "check:\n\ttrue\n",
            "tsconfig.json": '{"compilerOptions": {"strict": true}}\n',
        })
        run_id = self.start(self.create_task("11-26-har-item"))["run_id"]
        (self.repo / "app.py").write_text("v = 1\n", encoding="utf-8")
        (self.repo / "package.json").write_text('{"name": "srv", "dependencies": {"opencc-js": "1.0.5"}}\n', encoding="utf-8")
        (self.repo / "Makefile").write_text("check:\n\t@true\n", encoding="utf-8")

        nd1 = self.snapshot(run_id, "--request-approval", expected_rc=20)
        self.assertEqual(nd1["gate"], "TIER2_HARNESS_DRIFT")
        rev1 = self.loop("approve", "--run", run_id, "--target", nd1["decision_card"]["approve_targets"][0],
                         "--user-said", "approve opencc-js and Makefile", expected_rc=0)[1]
        self.assertEqual(rev1["action"], "REVIEW")
        self.write_reply(rev1["jobs"][0], _reply([_f("Important", "app.py")]))
        for j in rev1["jobs"][1:]:
            self.write_reply(j, PASS)
        self.assertEqual(self.ingest(run_id)["action"], "REWORK")

        # Rework reverts Makefile to base while keeping package.json at the exact approved blob: no second human gate!
        run_git(self.repo, "checkout", "--", "Makefile")
        (self.repo / "app.py").write_text("v = 2\n", encoding="utf-8")
        rev2 = self.snapshot(run_id)
        self.assertEqual(rev2["action"], "REVIEW")

        # Touching a new unapproved harness file (tsconfig.json) must still gate and name only tsconfig.json as unapproved.
        (self.repo / "tsconfig.json").write_text('{"compilerOptions": {"strict": false}}\n', encoding="utf-8")
        nd2 = self.snapshot(run_id, "--request-approval", expected_rc=20)
        self.assertEqual(nd2["gate"], "TIER2_HARNESS_DRIFT")
        self.assertIn("tsconfig.json", nd2["decision_card"]["reasons"][0])
        self.assertNotIn("package.json", nd2["decision_card"]["reasons"][0])

        # Revert tsconfig.json, complete R2 review, and verify close_guard + evidence.md preserve the user quote on subset drift.
        run_git(self.repo, "checkout", "--", "tsconfig.json")
        rev2b = self.snapshot(run_id)
        self.assertEqual(rev2b["action"], "REVIEW")
        self.write_reply(rev2b["jobs"][0], _reply(disp={"F1-1": {"status": "fixed"}}))
        for j in rev2b["jobs"][1:]:
            self.write_reply(j, PASS)
        self.assertEqual(self.ingest(run_id)["action"], "FINISH_TASK")
        fin = self.loop("finish-task", "--run", run_id, "--title", "feat: subset har", "--summary", "done", expected_rc=0)[1]
        self.assertEqual(fin["action"], "FINISH_RUN")
        ev_md = (self.rt() / run_id / "t1" / "evidence.md").read_text(encoding="utf-8")
        self.assertIn("approve opencc-js and Makefile", ev_md)

    def test_p2_r2_council_uphold_grants_one_bounded_r3_delta_revision(self) -> None:
        tdir = self.create_task("11-26-p2-uphold", with_design=True, accept=True)
        prd = self.repo / tdir / "prd.md"
        prd.write_text("# PRD\nv1 contract\n```acceptance\npass: true\n```\n", encoding="utf-8")
        r1 = self.start(tdir, "--risk", "high", "--goal", "Ship questionnaire admin copy safely")
        run_id = r1["run_id"]
        self.write_reply(r1["jobs"][0], _reply([_f("Important", "prd.md", "contract_conflict", line=2)]))
        for j in r1["jobs"][1:]:
            self.write_reply(j, PASS)
        self.assertEqual(self.ingest(run_id)["action"], "REVISE_PLAN")

        prd.write_text("# PRD\nv2 contract\n```acceptance\npass: true\n```\n", encoding="utf-8")
        r2 = self.loop("next", "--run", run_id, expected_rc=0)[1]
        self.write_reply(r2["jobs"][0], _reply([_f("Blocker", "prd.md", "irreversible", line=2)], {"P1-1": {"status": "fixed"}}))
        for j in r2["jobs"][1:]:
            self.write_reply(j, PASS)
        c2 = self.ingest(run_id)
        self.assertEqual(c2["mode"], "council")
        for j in c2["jobs"]:
            self.write_reply(j, json.dumps({"votes": {"P2-1": "uphold"}}))

        # Unanimous uphold grants 1 bounded R3 delta plan revision automatically instead of PLAN_RISK_UNRESOLVED.
        after_c = self.ingest(run_id)
        self.assertEqual(after_c["action"], "REVISE_PLAN")

        # Author can safely update both contract prose and the acceptance block before P2 credential freeze, without burning p2_reentry.
        prd.write_text("# PRD\nv3 locked retireDraft\n```acceptance\npass: python3 -c 'import app'\n```\n", encoding="utf-8")
        r3 = self.loop("next", "--run", run_id, expected_rc=0)[1]
        self.assertEqual(r3["action"], "REVIEW")
        self.assertTrue(any("-r3-" in j["job_id"] and j["scope"] == "delta" for j in r3["jobs"]), [j["job_id"] for j in r3["jobs"]])
        self.write_reply(r3["jobs"][0], _reply(disp={"P2-1": {"status": "fixed"}}))
        for j in r3["jobs"][1:]:
            self.write_reply(j, PASS)
        imp = self.ingest(run_id)
        self.assertEqual(imp["action"], "IMPLEMENT")
        st = self.state(run_id)["task"]
        self.assertIsNotNone(st["p2_credential"])
        self.assertEqual(st["budgets"].get("p2_reentry", 0), 0)

    def test_p2_dispute_waive_rejects_concurrent_plan_edit_without_burning_reentry(self) -> None:
        tdir = self.create_task("11-26-waive-guard", with_design=True, accept=True)
        prd = self.repo / tdir / "prd.md"
        prd.write_text("# PRD\nv1 text\n```acceptance\npass: true\n```\n", encoding="utf-8")
        r1 = self.start(tdir, "--risk", "high", "--goal", "Ship feature", "--config", self.cfg_file(max_council_runs=0))
        run_id = r1["run_id"]
        self.write_reply(r1["jobs"][0], _reply([_f("Important", "prd.md", "irreversible", line=2)]))
        self.assertEqual(self.ingest(run_id)["action"], "REVISE_PLAN")
        prd.write_text("# PRD\nv2 text\n```acceptance\npass: true\n```\n", encoding="utf-8")
        r2 = self.loop("next", "--run", run_id, expected_rc=0)[1]
        self.write_reply(r2["jobs"][0], _reply(disp={"P1-1": {"status": "still_open"}}))
        nd = self.ingest(run_id, 20)
        self.assertEqual(nd["gate"], "PLAN_RISK_UNRESOLVED")

        # Editing prd.md during the human gate and then waiving (`dispute:P1-1`) must halt cleanly without mutating state or burning p2_reentry.
        prd.write_text("# PRD\nsilent unreviewed edit during waive\n```acceptance\npass: true\n```\n", encoding="utf-8")
        rc, out = self.loop("approve", "--run", run_id, "--target", "dispute:P1-1", "--user-said", "waive")
        self.assertEqual((rc, out.get("reason")), (20, "PLAN_MODIFIED_DURING_WAIVE"))
        st = self.state(run_id)["task"]
        self.assertEqual(st["budgets"].get("p2_reentry", 0), 0)
        self.assertEqual(self.finding(run_id, "P1-1")["status"], "open")

        # Reverting the unreviewed edit allows waiving cleanly into IMPLEMENT.
        prd.write_text("# PRD\nv2 text\n```acceptance\npass: true\n```\n", encoding="utf-8")
        ok = self.loop("approve", "--run", run_id, "--target", "dispute:P1-1", "--user-said", "waive", expected_rc=0)[1]
        self.assertEqual(ok["action"], "IMPLEMENT")

    def test_fetch_quota_retries_and_queries_missing_subscription_providers(self) -> None:
        loop = load_loop_module()
        cfg = self.base_cfg()
        roles = {
            "orchestrator": loop.make_slot("gemini", cfg, "orchestrator"),
            "reviewer_1": loop.make_slot("gpt", cfg, "reviewer"),
            "reviewer_2": loop.make_slot("claude", cfg, "reviewer"),
        }
        fake_state = {"quota_policy": cfg["quota_policy"], "roles": roles, "pause": {"last_slot_resets": {}}}
        balance_only = json.dumps([{"provider": "openrouter", "kind": "balance", "balance": "$25.00"}])
        full_subs = make_quota_json()
        agy_usage_ok = json.dumps({
            "status": "SUCCESS",
            "command": {
                "name": "usage",
                "data": {
                    "groups": [{
                        "name": "Gemini Models",
                        "buckets": [
                            {"id": "gemini-weekly", "name": "Weekly Limit Remaining", "window": "weekly", "remaining_fraction": 0.8, "reset_time": "2099-01-01T00:00:00Z"},
                            {"id": "gemini-5h", "name": "Five Hour Limit Remaining", "window": "5h", "remaining_fraction": 0.8, "reset_time": "2099-01-01T00:00:00Z"},
                        ],
                    }],
                },
            },
        })
        calls: list[list[str]] = []

        def fake_run_cmd(argv, *args, **kwargs):
            calls.append(list(argv))
            if argv[0] == "agy":
                return subprocess.CompletedProcess(argv, 0, agy_usage_ok, "")
            # First two plain `magpie quota --json` calls drop subscriptions; provider-targeted call returns them.
            if argv == ["magpie", "quota", "--json"]:
                return subprocess.CompletedProcess(argv, 0, balance_only, "")
            return subprocess.CompletedProcess(argv, 0, full_subs, "")

        orig_run = loop.run_cmd
        orig_env = os.environ.pop("DEV_LOOP_QUOTA_FILE", None)
        orig_sleep = getattr(loop, "_QUOTA_RETRY_SLEEP_S", None)
        try:
            loop.run_cmd = fake_run_cmd
            loop._QUOTA_RETRY_SLEEP_S = 0.0
            gate = loop.eval_quota_gate(fake_state, ["reviewer_1", "reviewer_2", "orchestrator"])
            self.assertEqual(gate["decision"], "PASS")
            magpie_calls = [c for c in calls if c[0] == "magpie"]
            agy_calls = [c for c in calls if c[0] == "agy"]
            self.assertEqual(len(magpie_calls), 3)
            self.assertEqual(magpie_calls[0], ["magpie", "quota", "--json"])
            self.assertEqual(magpie_calls[1], ["magpie", "quota", "--json"])
            self.assertTrue({"codex", "claude"} <= set(magpie_calls[2]))
            self.assertNotIn("agy-cli", magpie_calls[2])
            self.assertEqual(agy_calls, [["agy", "-p", "/usage", "--output-format", "json"]])
        finally:
            loop.run_cmd = orig_run
            if orig_sleep is not None:
                loop._QUOTA_RETRY_SLEEP_S = orig_sleep
            if orig_env is not None:
                os.environ["DEV_LOOP_QUOTA_FILE"] = orig_env


if __name__ == "__main__":
    unittest.main()
