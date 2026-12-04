#!/usr/bin/env python3
"""Edge-case regression tests covering P1-1..P1-4 and P2-1..P2-3 for gate friction fixes."""

from __future__ import annotations

import argparse
import datetime as dt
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

policy = importlib.import_module("devloop.policy")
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


class GateFrictionEdgeTests(_V4Harness):
    def test_p1_1_and_p2_1_executable_test_and_node_test_non_test_script_watching(self) -> None:
        # Unit check on policy.harness_command_paths for P1-1 (./tests/test_smoke.py) and P2-1 (node --test scripts/smoke.js)
        self.assertEqual(policy.harness_command_paths(["./tests/test_smoke.py"], include_tests=True), {"tests/test_smoke.py"})
        self.assertEqual(policy.harness_command_paths(["./tests/test_smoke.py"], include_tests=False), set())
        self.assertEqual(policy.harness_command_paths(["pytest -c tests/custom.ini tests/test_smoke.py"], include_tests=False), {"tests/custom.ini"})
        self.assertEqual(policy.harness_command_paths(["node --test scripts/smoke.js"], include_tests=True), {"scripts/smoke.js"})
        self.assertEqual(policy.harness_command_paths(["node --test scripts/smoke.js"], include_tests=False), {"scripts/smoke.js"})
        self.assertEqual(policy.harness_command_paths(["tsx --test src/a.test.ts scripts/smoke.ts"], include_tests=False), {"scripts/smoke.ts"})

        # End-to-end check: executable ./tests/test_smoke.py in `pass:` vs `manifest.gate`, and `node --test scripts/smoke.js`
        self.commit({
            "tests/test_smoke.py": "#!/usr/bin/env python3\nassert True\n",
            "scripts/smoke.js": "// non-test smoke entry\n",
        })
        os.chmod(self.repo / "tests/test_smoke.py", 0o755)
        run_git(self.repo, "add", "-A")
        run_git(self.repo, "commit", "-m", "chmod executable test")

        tdir = self.create_task("11-26-exec-pass")
        (self.repo / tdir / "prd.md").write_text(
            "# PRD\n```acceptance\n"
            "pass: ./tests/test_smoke.py && python3 -c 'import app' || node --test scripts/smoke.js\n"
            "```\n",
            encoding="utf-8",
        )
        run_id = self.start(tdir)["run_id"]
        (self.repo / "app.py").write_text("k = 1\n", encoding="utf-8")
        (self.repo / "tests/test_smoke.py").write_text("#!/usr/bin/env python3\nassert 1 == 1\n", encoding="utf-8")
        snap = self.snapshot(run_id)
        self.assertEqual(snap["action"], "REVIEW")
        for j in snap["jobs"]:
            self.write_reply(j, PASS)
        self.assertEqual(self.ingest(run_id)["action"], "FINISH_TASK")

        # Modifying non-test `scripts/smoke.js` behind `node --test scripts/smoke.js` in `pass:` MUST still report harness drift.
        (self.repo / "scripts/smoke.js").write_text("// modified smoke entry\n", encoding="utf-8")
        fc = self.snapshot(run_id)
        self.assertEqual(
            (fc["action"], fc["reason"], [d["path"] for d in fc["harness"]["drift"]]),
            ("FIX_CHECKS", "UNAPPROVED_SUPPRESSION_OR_HARNESS", ["scripts/smoke.js"]),
        )
        self.loop("finish-run", "--run", run_id, "--abort", expected_rc=0)
        run_git(self.repo, "checkout", "--", "app.py", "tests/test_smoke.py", "scripts/smoke.js")
        import shutil
        shutil.rmtree(self.repo / tdir)

        # Same `./tests/test_smoke.py` referenced in `manifest.gate` MUST still report harness drift.
        self.commit({
            ".devloop/manifest.json": json.dumps({
                "schema": 1,
                "gate": [{"name": "exec-test", "cmd": "./tests/test_smoke.py"}],
            }),
        })
        run_id2 = self.start(self.create_task("11-26-exec-gate"))["run_id"]
        (self.repo / "app.py").write_text("k = 2\n", encoding="utf-8")
        (self.repo / "tests/test_smoke.py").write_text("#!/usr/bin/env python3\nassert 2 == 2\n", encoding="utf-8")
        fc2 = self.snapshot(run_id2)
        self.assertEqual(
            (fc2["action"], fc2["reason"], [d["path"] for d in fc2["harness"]["drift"]]),
            ("FIX_CHECKS", "UNAPPROVED_SUPPRESSION_OR_HARNESS", ["tests/test_smoke.py"]),
        )

    def test_p1_2_inflight_legacy_whole_digest_approval_backfills_items_on_upgrade(self) -> None:
        self.commit({
            "tools/helper.py": "import sys\nsys.exit(0)\n",
            "server/admin.test.ts": "// base test\n",
        })
        tdir = self.create_task("11-26-upgrade")
        (self.repo / tdir / "prd.md").write_text(
            "# PRD\n```acceptance\npass: grep -q 'ok_case' server/admin.test.ts && python3 tools/helper.py\n```\n",
            encoding="utf-8",
        )
        run_id = self.start(tdir)["run_id"]
        (self.repo / "app.py").write_text("u = 1\n", encoding="utf-8")
        (self.repo / "tools/helper.py").write_text("import sys\n# helper v2\nsys.exit(0)\n", encoding="utf-8")
        (self.repo / "server/admin.test.ts").write_text("// base test\n// ok_case\n", encoding="utf-8")

        nd = self.snapshot(run_id, "--request-approval", expected_rc=20)
        rev1 = self.loop("approve", "--run", run_id, "--target", nd["decision_card"]["approve_targets"][0],
                         "--user-said", "legacy whole-set quote", expected_rc=0)[1]
        self.assertEqual(rev1["action"], "REVIEW")

        # Simulate pre-upgrade persisted state: drift had BOTH helper.py + admin.test.ts and ONLY `harness:<old_digest>` existed.
        st_p = self.state_path(run_id)
        st = json.loads(st_p.read_text(encoding="utf-8"))
        cand = st["task"]["candidate_tree"]
        helper_blob = run_git(self.repo, "rev-parse", f"{cand}:tools/helper.py").stdout.strip()
        test_blob = run_git(self.repo, "rev-parse", f"{cand}:server/admin.test.ts").stdout.strip()
        old_items = [
            {"path": "server/admin.test.ts", "kind": "file", "candidate": test_blob},
            {"path": "tools/helper.py", "kind": "file", "candidate": helper_blob},
        ]
        import hashlib
        old_digest = hashlib.sha256(json.dumps(sorted([d["path"], d["candidate"]] for d in old_items)).encode()).hexdigest()[:12]
        st["task"]["harness"] = {"drift": old_items, "digest": old_digest}
        st["task"]["approvals"] = {
            f"harness:{old_digest}": {"user_said": "legacy whole-set quote", "approved_at": "2026-11-26T20:00:00+08:00"}
        }
        st_p.write_text(json.dumps(st), encoding="utf-8")

        # Re-running snapshot on the exact same candidate drops admin.test.ts -> new digest, yet helper.py stays approved!
        snap2 = self.snapshot(run_id)
        self.assertEqual(snap2["action"], "AWAIT_REPLIES")
        for j in rev1["jobs"]:
            self.write_reply(j, PASS)
        self.assertEqual(self.ingest(run_id)["action"], "FINISH_TASK")
        fin = self.loop("finish-task", "--run", run_id, "--title", "feat: upgraded", "--summary", "ok", expected_rc=0)[1]
        self.assertEqual(fin["action"], "FINISH_RUN")
        ev_md = (self.rt() / run_id / "t1" / "evidence.md").read_text(encoding="utf-8")
        self.assertIn("legacy whole-set quote", ev_md)

    def test_p1_3_mixed_uphold_and_split_in_p2_residual_keeps_decision_card_and_rework_targets(self) -> None:
        tdir = self.create_task("11-26-mixed-council", with_design=True, accept=True)
        prd = self.repo / tdir / "prd.md"
        prd.write_text("# PRD\nv1\n```acceptance\npass: true\n```\n", encoding="utf-8")
        r1 = self.start(tdir, "--risk", "high", "--goal", "Ship feature")
        run_id = r1["run_id"]
        self.write_reply(r1["jobs"][0], _reply([_f("Important", "prd.md", "contract_conflict", line=2)]))
        for j in r1["jobs"][1:]:
            self.write_reply(j, PASS)
        self.assertEqual(self.ingest(run_id)["action"], "REVISE_PLAN")

        prd.write_text("# PRD\nv2\n```acceptance\npass: true\n```\n", encoding="utf-8")
        r2 = self.loop("next", "--run", run_id, expected_rc=0)[1]
        self.write_reply(
            r2["jobs"][0],
            _reply([
                _f("Important", "prd.md", "irreversible", line=2),
                _f("Important", "prd.md", "contract_conflict", line=2),
            ], {"P1-1": {"status": "fixed"}}),
        )
        for j in r2["jobs"][1:]:
            self.write_reply(j, PASS)
        c2 = self.ingest(run_id)
        self.assertEqual(c2["mode"], "council")
        self.write_reply(c2["jobs"][0], json.dumps({"votes": {"P2-1": "uphold", "P2-2": "uphold"}}))
        self.write_reply(c2["jobs"][1], json.dumps({"votes": {"P2-1": "uphold", "P2-2": "dismiss"}}))

        # Mixed batch (P2-1 unanimous uphold, P2-2 split) MUST surface PLAN_RISK_UNRESOLVED without pre-spending p2_split_rework_used.
        nd = self.ingest(run_id, 20)
        self.assertEqual(nd["gate"], "PLAN_RISK_UNRESOLVED")
        self.assertEqual(self.state(run_id)["task"]["p2_split_rework_used"], 0)
        self.assertIn(["rework:P2-1", "rework:P2-2"], [o["targets"] for o in nd["decision_card"]["options"]])

        # Human can waive the split P2-2 and rework the upheld P2-1 in one atomic batch, spending p2_split_rework_used=1.
        rev = self.loop("approve", "--run", run_id, "--target", "dispute:P2-2,rework:P2-1", "--user-said", "fix P2-1, waive P2-2", expected_rc=0)[1]
        self.assertEqual(rev["action"], "REVISE_PLAN")
        self.assertEqual(self.state(run_id)["task"]["p2_split_rework_used"], 1)

    def test_p1_4_and_p2_3_explicit_plan_kind_and_duplicate_anonymous_relay_balances(self) -> None:
        loop = load_loop_module()
        cfg = self.base_cfg()
        roles = {
            "orchestrator": loop.make_slot("gemini", cfg, "orchestrator"),
            "reviewer_1": {
                **loop.make_slot("claude", cfg, "reviewer"),
                "quota_sources": [{"provider": "claude", "kind": "plan"}],
            },
            "reviewer_2": {
                **loop.make_slot("gpt", cfg, "reviewer"),
                "quota_sources": [{"provider": "relay1", "kind": "balance"}],
            },
        }
        reset_iso = "2099-01-01T00:00:00+00:00"
        agy_sub = {"provider": "agy-cli", "kind": "subscription", "user": "a1", "windows": [
            {"name": "5 hours", "pool": "Gemini", "remaining": 80.0, "resetsAt": reset_iso},
            {"name": "7 days", "pool": "Gemini", "remaining": 80.0, "resetsAt": reset_iso},
        ]}
        claude_sub_only = {"provider": "claude", "kind": "subscription", "user": "c1", "windows": [
            {"name": "5 hours", "remaining": 80.0, "resetsAt": reset_iso},
            {"name": "7 days", "remaining": 80.0, "resetsAt": reset_iso},
        ]}
        claude_plan = {"provider": "claude", "kind": "plan", "user": "c1", "windows": [
            {"name": "5 hours", "remaining": 80.0, "resetsAt": reset_iso},
            {"name": "7 days", "remaining": 80.0, "resetsAt": reset_iso},
        ]}
        relay_ok = {"provider": "relay1", "kind": "balance", "balance": "$12.50"}
        relay_err = {"provider": "relay1", "kind": "balance", "error": "timeout"}

        agy_usage_ok = json.dumps({
            "status": "SUCCESS",
            "command": {
                "name": "usage",
                "data": {
                    "groups": [{
                        "name": "Gemini Models",
                        "buckets": [
                            {"id": "gemini-weekly", "name": "Weekly Limit Remaining", "window": "weekly", "remaining_fraction": 0.8, "reset_time": reset_iso},
                            {"id": "gemini-5h", "name": "Five Hour Limit Remaining", "window": "5h", "remaining_fraction": 0.8, "reset_time": reset_iso},
                        ],
                    }],
                },
            },
        })
        orig_run = loop.run_cmd
        orig_env = os.environ.pop("DEV_LOOP_QUOTA_FILE", None)
        orig_sleep = getattr(loop, "_QUOTA_RETRY_SLEEP_S", None)
        try:
            loop._QUOTA_RETRY_SLEEP_S = 0.0
            for relay_pair in ([relay_ok, relay_err], [relay_err, relay_ok]):
                calls: list[list[str]] = []

                def fake_run_cmd(argv, *args, _pair=relay_pair, **kwargs):
                    if argv[0] == "agy":
                        return subprocess.CompletedProcess(argv, 0, agy_usage_ok, "")
                    calls.append(list(argv))
                    if argv == ["magpie", "quota", "--json"]:
                        # Only claude subscription (NOT plan!) + anonymous relay pair in given order
                        return subprocess.CompletedProcess(argv, 0, json.dumps([agy_sub, claude_sub_only, *_pair]), "")
                    return subprocess.CompletedProcess(argv, 0, json.dumps([claude_sub_only, claude_plan]), "")

                loop.run_cmd = fake_run_cmd
                fake_state = {"quota_policy": cfg["quota_policy"], "roles": roles, "pause": {"last_slot_resets": {}}}
                gate = loop.eval_quota_gate(fake_state, ["reviewer_1", "reviewer_2", "orchestrator"])
                self.assertEqual(gate["decision"], "PASS", f"Failed for relay order {relay_pair}: {gate}")
                self.assertEqual(calls[2], ["magpie", "quota", "claude", "--json"])
        finally:
            loop.run_cmd = orig_run
            if orig_sleep is not None:
                loop._QUOTA_RETRY_SLEEP_S = orig_sleep
            if orig_env is not None:
                os.environ["DEV_LOOP_QUOTA_FILE"] = orig_env

    def test_f1_1_pass_glob_retains_conftest_in_authorized_task_dir_while_excluding_product_tests(self) -> None:
        blobs = [
            ".devloop/tasks/example/tests/conftest.py",
            ".devloop/tasks/example/tests/test_smoke.py",
            ".devloop/tasks/example/conftest.py",
            ".devloop/tasks/example/test_root.py",
        ]
        self.assertEqual(
            policy.expand_harness_globs(["pytest .devloop/tasks/example/tests/*.py"], blobs, include_tests=True),
            {".devloop/tasks/example/tests/conftest.py", ".devloop/tasks/example/tests/test_smoke.py"},
        )
        self.assertEqual(
            policy.expand_harness_globs(["pytest .devloop/tasks/example/tests/*.py"], blobs, include_tests=False),
            {".devloop/tasks/example/tests/conftest.py"},
        )
        self.assertEqual(
            policy.expand_harness_globs(["pytest .devloop/tasks/example/*.py"], blobs, include_tests=False),
            {".devloop/tasks/example/conftest.py"},
        )

        # End-to-end: authorized task dir contains tracked tests/conftest.py + tests/test_smoke.py referenced via *.py glob in pass:
        tdir = self.create_task("11-26-task-glob")
        (self.repo / tdir / "prd.md").write_text(
            f"# PRD\n```acceptance\npass: python3 -m pytest -q {tdir}/tests/*.py\n```\n",
            encoding="utf-8",
        )
        self.commit({
            f"{tdir}/prd.md": (self.repo / tdir / "prd.md").read_text(encoding="utf-8"),
            f"{tdir}/tests/conftest.py": "# base task conftest\n",
            f"{tdir}/tests/test_smoke.py": "def test_ok():\n    assert 1 == 1\n",
        })
        run_id = self.start(tdir)["run_id"]
        (self.repo / "app.py").write_text("v = 1\n", encoding="utf-8")
        (self.repo / tdir / "tests/test_smoke.py").write_text("def test_ok():\n    assert 2 == 2\n", encoding="utf-8")
        snap = self.snapshot(run_id)
        self.assertEqual(snap["action"], "REVIEW")
        for j in snap["jobs"]:
            self.write_reply(j, PASS)
        self.assertEqual(self.ingest(run_id)["action"], "FINISH_TASK")

        # Editing conftest.py inside the authorized task dir MUST still report harness drift.
        (self.repo / tdir / "tests/conftest.py").write_text("# modified task conftest\n", encoding="utf-8")
        fc = self.snapshot(run_id)
        self.assertEqual(
            (fc["action"], fc["reason"], [d["path"] for d in fc["harness"]["drift"]]),
            ("FIX_CHECKS", "UNAPPROVED_SUPPRESSION_OR_HARNESS", [f"{tdir}/tests/conftest.py"]),
        )

    def test_f1_2_waive_rechecks_plan_fp_in_transition_before_saving_or_burning_reentry(self) -> None:
        tdir = self.create_task("11-26-waive-toctou", with_design=True, accept=True)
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

        loop = load_loop_module()
        reviewed_fp = self.state(run_id)["task"]["slots"]["reviewer_1"]["p2_fp"]
        edited_fp = "0" * 64
        fp_seq = iter([reviewed_fp, edited_fp])
        saves: list[str] = []
        orig_fp = loop.state_plan_fp
        orig_save = loop.save_state
        orig_cwd = os.getcwd()
        try:
            os.chdir(self.repo)
            loop.state_plan_fp = lambda _repo, _st: next(fp_seq)
            loop.save_state = lambda repo, st: (saves.append(st["run_id"]), orig_save(repo, st))[1]
            with self.assertRaises(SystemExit) as cm:
                loop.cmd_approve(argparse.Namespace(run=run_id, target=["dispute:P1-1"], user_said="waive"))
            self.assertEqual(cm.exception.code, 20)
            self.assertEqual(saves, [])
            st_after = self.state(run_id)["task"]
            self.assertEqual(st_after["budgets"].get("p2_reentry", 0), 0)
            self.assertEqual(self.finding(run_id, "P1-1")["status"], "open")
            self.assertIsNone(st_after["p2_credential"])

            # Sequential unchanged reads issue p2_credential cleanly in one save without burning p2_reentry.
            fp_seq_ok = iter([reviewed_fp, reviewed_fp, reviewed_fp])
            loop.state_plan_fp = lambda _repo, _st: next(fp_seq_ok)
            with self.assertRaises(SystemExit) as cm_ok:
                loop.cmd_approve(argparse.Namespace(run=run_id, target=["dispute:P1-1"], user_said="waive"))
            self.assertEqual(cm_ok.exception.code, 0)
            self.assertEqual(len(saves), 1)
            st_ok = self.state(run_id)["task"]
            self.assertEqual(st_ok["budgets"].get("p2_reentry", 0), 0)
            self.assertEqual(self.finding(run_id, "P1-1")["status"], "accepted_dispute")
            self.assertEqual(st_ok["p2_credential"]["plan_fp"], reviewed_fp)
        finally:
            os.chdir(orig_cwd)
            loop.state_plan_fp = orig_fp
            loop.save_state = orig_save

    def test_f2_1_plan_edit_during_freeze_acceptance_aborts_waive_on_credential_and_fix_preflight_paths(self) -> None:
        tdir = self.create_task("11-26-waive-freeze-race", with_design=True, accept=True)
        prd = self.repo / tdir / "prd.md"
        orig_prd = "# PRD\nv2 text\n```acceptance\npass: true\n```\n"
        prd.write_text("# PRD\nv1 text\n```acceptance\npass: true\n```\n", encoding="utf-8")
        r1 = self.start(tdir, "--risk", "high", "--goal", "Ship feature", "--config", self.cfg_file(max_council_runs=0))
        run_id = r1["run_id"]
        self.write_reply(r1["jobs"][0], _reply([_f("Important", "prd.md", "irreversible", line=2)]))
        self.assertEqual(self.ingest(run_id)["action"], "REVISE_PLAN")
        prd.write_text(orig_prd, encoding="utf-8")
        r2 = self.loop("next", "--run", run_id, expected_rc=0)[1]
        self.write_reply(r2["jobs"][0], _reply(disp={"P1-1": {"status": "still_open"}}))
        self.assertEqual(self.ingest(run_id, 20)["gate"], "PLAN_RISK_UNRESOLVED")

        loop = load_loop_module()
        saves: list[str] = []
        orig_freeze = loop.freeze_acceptance
        orig_save = loop.save_state
        orig_cwd = os.getcwd()
        try:
            os.chdir(self.repo)
            loop.save_state = lambda repo, st: (saves.append(st["run_id"]), orig_save(repo, st))[1]

            # Path A: freeze_acceptance succeeds, while prd.md is edited concurrently during freeze_acceptance.
            def freeze_ok_with_edit(_repo, _st, _phase):
                prd.write_text("# PRD\nedited during freeze_acceptance ok\n", encoding="utf-8")
                return None, None

            loop.freeze_acceptance = freeze_ok_with_edit
            with self.assertRaises(SystemExit) as cm_a:
                loop.cmd_approve(argparse.Namespace(run=run_id, target=["dispute:P1-1"], user_said="waive"))
            self.assertEqual(cm_a.exception.code, 20)
            self.assertEqual(saves, [])
            self.assertEqual(self.finding(run_id, "P1-1")["status"], "open")
            self.assertIsNone(self.state(run_id)["task"]["p2_credential"])
            self.assertEqual(self.state(run_id)["task"]["budgets"].get("p2_reentry", 0), 0)

            # Path B: freeze_acceptance fails (FIX_PREFLIGHT), while prd.md is edited concurrently during freeze_acceptance.
            prd.write_text(orig_prd, encoding="utf-8")

            def freeze_fail_with_edit(_repo, _st, _phase):
                prd.write_text("# PRD\nedited during freeze_acceptance fail\n", encoding="utf-8")
                return "ACCEPTANCE_NOT_RED_AT_BASE", "not red"

            loop.freeze_acceptance = freeze_fail_with_edit
            with self.assertRaises(SystemExit) as cm_b:
                loop.cmd_approve(argparse.Namespace(run=run_id, target=["dispute:P1-1"], user_said="waive"))
            self.assertEqual(cm_b.exception.code, 20)
            self.assertEqual(saves, [])
            self.assertEqual(self.finding(run_id, "P1-1")["status"], "open")
            self.assertIsNone(self.state(run_id)["task"]["p2_credential"])
            self.assertEqual(self.state(run_id)["task"]["budgets"].get("p2_reentry", 0), 0)
        finally:
            os.chdir(orig_cwd)
            loop.freeze_acceptance = orig_freeze
            loop.save_state = orig_save

    def test_f2_2_quota_retry_ignores_empty_windows_and_accepts_valid_low_quota_wait(self) -> None:
        loop = load_loop_module()
        cfg = self.base_cfg()
        roles = {
            "orchestrator": loop.make_slot("gemini", cfg, "orchestrator"),
            "reviewer_1": loop.make_slot("gpt", cfg, "reviewer"),
            "reviewer_2": loop.make_slot("claude", cfg, "reviewer"),
        }
        reset_iso = "2099-01-01T00:00:00+00:00"
        agy_ok = {"provider": "agy-cli", "kind": "subscription", "user": "a1", "windows": [
            {"name": "5 hours", "pool": "Gemini", "remaining": 80.0, "resetsAt": reset_iso},
            {"name": "7 days", "pool": "Gemini", "remaining": 80.0, "resetsAt": reset_iso},
        ]}
        codex_ok = {"provider": "codex", "kind": "subscription", "user": "x1", "windows": [
            {"name": "5 hours", "remaining": 80.0, "resetsAt": reset_iso},
            {"name": "7 days", "remaining": 80.0, "resetsAt": reset_iso},
        ]}
        codex_empty_win = {"provider": "codex", "kind": "subscription", "user": "x1", "windows": []}
        soon_reset_iso = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1)).isoformat()
        codex_low_wait = {"provider": "codex", "kind": "subscription", "user": "x1", "windows": [
            {"name": "5 hours", "remaining": 2.0, "resetsAt": soon_reset_iso},
            {"name": "7 days", "remaining": 80.0, "resetsAt": reset_iso},
        ]}
        claude_ok = {"provider": "claude", "kind": "subscription", "user": "c1", "windows": [
            {"name": "5 hours", "remaining": 80.0, "resetsAt": reset_iso},
            {"name": "7 days", "remaining": 80.0, "resetsAt": reset_iso},
        ]}

        orig_run = loop.run_cmd
        orig_env = os.environ.pop("DEV_LOOP_QUOTA_FILE", None)
        orig_sleep = getattr(loop, "_QUOTA_RETRY_SLEEP_S", None)
        try:
            loop._QUOTA_RETRY_SLEEP_S = 0.0
            fake_state = {"quota_policy": cfg["quota_policy"], "roles": roles, "pause": {"last_slot_resets": {}}}

            agy_usage_ok = json.dumps({
                "status": "SUCCESS",
                "command": {
                    "name": "usage",
                    "data": {
                        "groups": [{
                            "name": "Gemini Models",
                            "buckets": [
                                {"id": "gemini-weekly", "name": "Weekly Limit Remaining", "window": "weekly", "remaining_fraction": 0.8, "reset_time": reset_iso},
                                {"id": "gemini-5h", "name": "Five Hour Limit Remaining", "window": "5h", "remaining_fraction": 0.8, "reset_time": reset_iso},
                            ],
                        }],
                    },
                },
            })

            # Empty windows on retry must NOT overwrite Call 1's healthy Codex reading.
            calls_empty: list[list[str]] = []

            def fake_empty(argv, *args, **kwargs):
                if argv[0] == "agy":
                    return subprocess.CompletedProcess(argv, 0, agy_usage_ok, "")
                calls_empty.append(list(argv))
                if len(calls_empty) == 1:
                    return subprocess.CompletedProcess(argv, 0, json.dumps([agy_ok, codex_ok]), "")
                return subprocess.CompletedProcess(argv, 0, json.dumps([agy_ok, codex_empty_win, claude_ok]), "")

            loop.run_cmd = fake_empty
            gate_empty = loop.eval_quota_gate(fake_state, ["reviewer_1", "reviewer_2", "orchestrator"])
            self.assertEqual(gate_empty["decision"], "PASS", gate_empty)
            self.assertEqual(len(calls_empty), 2)

            # Legitimate low-quota reading with valid resetsAt MUST update the account entry to WAIT.
            calls_low: list[list[str]] = []

            def fake_low(argv, *args, **kwargs):
                if argv[0] == "agy":
                    return subprocess.CompletedProcess(argv, 0, agy_usage_ok, "")
                calls_low.append(list(argv))
                if len(calls_low) == 1:
                    return subprocess.CompletedProcess(argv, 0, json.dumps([agy_ok, codex_ok]), "")
                return subprocess.CompletedProcess(argv, 0, json.dumps([agy_ok, codex_low_wait, claude_ok]), "")

            loop.run_cmd = fake_low
            gate_low = loop.eval_quota_gate(fake_state, ["reviewer_1", "reviewer_2", "orchestrator"])
            self.assertEqual(gate_low["decision"], "SLEEP", gate_low)
            self.assertIn("reviewer_1", gate_low["slot_resets"])
        finally:
            loop.run_cmd = orig_run
            if orig_sleep is not None:
                loop._QUOTA_RETRY_SLEEP_S = orig_sleep
            if orig_env is not None:
                os.environ["DEV_LOOP_QUOTA_FILE"] = orig_env

    def test_f1_3_and_f1_4_quota_retry_updates_errored_account_and_survives_timeouts(self) -> None:
        loop = load_loop_module()
        cfg = self.base_cfg()
        roles = {
            "orchestrator": loop.make_slot("gemini", cfg, "orchestrator"),
            "reviewer_1": loop.make_slot("gpt", cfg, "reviewer"),
            "reviewer_2": loop.make_slot("claude", cfg, "reviewer"),
        }
        reset_iso = "2099-01-01T00:00:00+00:00"
        agy_ok = {"provider": "agy-cli", "kind": "subscription", "user": "a1", "windows": [
            {"name": "5 hours", "pool": "Gemini", "remaining": 80.0, "resetsAt": reset_iso},
            {"name": "7 days", "pool": "Gemini", "remaining": 80.0, "resetsAt": reset_iso},
        ]}
        codex_err = {"provider": "codex", "kind": "subscription", "user": "x1", "error": "transient 502"}
        codex_ok = {"provider": "codex", "kind": "subscription", "user": "x1", "windows": [
            {"name": "5 hours", "remaining": 80.0, "resetsAt": reset_iso},
            {"name": "7 days", "remaining": 80.0, "resetsAt": reset_iso},
        ]}
        claude_ok = {"provider": "claude", "kind": "subscription", "user": "c1", "windows": [
            {"name": "5 hours", "remaining": 80.0, "resetsAt": reset_iso},
            {"name": "7 days", "remaining": 80.0, "resetsAt": reset_iso},
        ]}

        orig_run = loop.run_cmd
        orig_env = os.environ.pop("DEV_LOOP_QUOTA_FILE", None)
        orig_sleep = getattr(loop, "_QUOTA_RETRY_SLEEP_S", None)
        try:
            loop._QUOTA_RETRY_SLEEP_S = 0.0
            fake_state = {"quota_policy": cfg["quota_policy"], "roles": roles, "pause": {"last_slot_resets": {}}}

            agy_usage_ok = json.dumps({
                "status": "SUCCESS",
                "command": {
                    "name": "usage",
                    "data": {
                        "groups": [{
                            "name": "Gemini Models",
                            "buckets": [
                                {"id": "gemini-weekly", "name": "Weekly Limit Remaining", "window": "weekly", "remaining_fraction": 0.8, "reset_time": reset_iso},
                                {"id": "gemini-5h", "name": "Five Hour Limit Remaining", "window": "5h", "remaining_fraction": 0.8, "reset_time": reset_iso},
                            ],
                        }],
                    },
                },
            })

            # F1-3: Call 1 has codex with transient error + claude missing; Call 2 returns valid codex + claude.
            calls_a: list[list[str]] = []

            def fake_a(argv, *args, **kwargs):
                if argv[0] == "agy":
                    return subprocess.CompletedProcess(argv, 0, agy_usage_ok, "")
                calls_a.append(list(argv))
                if len(calls_a) == 1:
                    return subprocess.CompletedProcess(argv, 0, json.dumps([agy_ok, codex_err]), "")
                return subprocess.CompletedProcess(argv, 0, json.dumps([agy_ok, codex_ok, claude_ok]), "")

            loop.run_cmd = fake_a
            gate_a = loop.eval_quota_gate(fake_state, ["reviewer_1", "reviewer_2", "orchestrator"])
            self.assertEqual(gate_a["decision"], "PASS", gate_a)
            self.assertEqual(len(calls_a), 2)

            # F1-4a: Full retry times out -> falls through to targeted `magpie quota codex --json` and recovers.
            calls_b: list[list[str]] = []

            def fake_b(argv, *args, **kwargs):
                if argv[0] == "agy":
                    return subprocess.CompletedProcess(argv, 0, agy_usage_ok, "")
                calls_b.append(list(argv))
                if len(calls_b) == 1:
                    return subprocess.CompletedProcess(argv, 0, json.dumps([agy_ok, claude_ok]), "")
                if len(calls_b) == 2:
                    raise subprocess.TimeoutExpired(argv, 30)
                return subprocess.CompletedProcess(argv, 0, json.dumps([codex_ok]), "")

            loop.run_cmd = fake_b
            gate_b = loop.eval_quota_gate(fake_state, ["reviewer_1", "reviewer_2", "orchestrator"])
            self.assertEqual(gate_b["decision"], "PASS", gate_b)
            self.assertEqual(calls_b[2], ["magpie", "quota", "codex", "--json"])

            # F1-4b: Both recovery calls time out -> preserves Call 1 entries and returns structured QUOTA_SLOT_HALT.
            calls_c: list[list[str]] = []

            def fake_c(argv, *args, **kwargs):
                if argv[0] == "agy":
                    return subprocess.CompletedProcess(argv, 0, agy_usage_ok, "")
                calls_c.append(list(argv))
                if len(calls_c) == 1:
                    return subprocess.CompletedProcess(argv, 0, json.dumps([agy_ok, claude_ok]), "")
                raise subprocess.TimeoutExpired(argv, 30)

            loop.run_cmd = fake_c
            gate_c = loop.eval_quota_gate(fake_state, ["reviewer_1", "reviewer_2", "orchestrator"])
            self.assertEqual((gate_c["decision"], gate_c["reason"]), ("HALT", "QUOTA_SLOT_HALT"))
            self.assertEqual(len(calls_c), 3)
            self.assertEqual([h["slot"] for h in gate_c["halts"]], ["reviewer_1"])
        finally:
            loop.run_cmd = orig_run
            if orig_sleep is not None:
                loop._QUOTA_RETRY_SLEEP_S = orig_sleep
            if orig_env is not None:
                os.environ["DEV_LOOP_QUOTA_FILE"] = orig_env


if __name__ == "__main__":
    unittest.main()
