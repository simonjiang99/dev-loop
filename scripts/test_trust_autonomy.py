from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

policy = importlib.import_module("devloop.policy")
LOOP_PY = SCRIPTS_DIR / "loop.py"


def _git(cwd: Path, *args: str) -> str:
    r = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True)
    if r.returncode != 0:
        raise AssertionError(f"git {args} failed: {r.stderr}")
    return r.stdout.strip()


def _quota_json(claude_7d: float = 90.0) -> str:
    return json.dumps([
        {
            "provider": "agy-cli", "kind": "subscription", "account": "u1",
            "windows": [
                {"name": "5h", "pool": "Gemini", "remaining": 90.0, "resetsAt": "2099-01-01T00:00:00Z"},
                {"name": "7d", "pool": "Gemini", "remaining": 90.0, "resetsAt": "2099-01-01T00:00:00Z"},
            ],
        },
        {
            "provider": "codex", "kind": "subscription", "account": "c1",
            "windows": [
                {"name": "5h", "remaining": 90.0, "resetsAt": "2099-01-01T00:00:00Z"},
                {"name": "7d", "remaining": 90.0, "resetsAt": "2099-01-01T00:00:00Z"},
            ],
        },
        {
            "provider": "claude", "kind": "subscription", "account": "a1",
            "windows": [
                {"name": "5h", "remaining": 90.0, "resetsAt": "2099-01-01T00:00:00Z"},
                {"name": "7d", "remaining": claude_7d, "resetsAt": "2099-01-08T00:00:00Z"},
            ],
        },
    ])


def _agy_usage_json() -> str:
    return json.dumps({
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "groups": [{
                    "name": "Gemini Models",
                    "buckets": [
                        {"id": "gemini-weekly", "name": "Weekly Limit Remaining", "window": "weekly", "remaining_fraction": 0.9, "reset_time": "2099-01-01T00:00:00Z"},
                        {"id": "gemini-5h", "name": "Five Hour Limit Remaining", "window": "5h", "remaining_fraction": 0.9, "reset_time": "2099-01-01T00:00:00Z"},
                    ],
                }],
            },
        },
    })


class TrustAutonomyTests(unittest.TestCase):
    def _setup_repo(self, claude_7d: float = 90.0) -> tuple[tempfile.TemporaryDirectory[str], Path, dict[str, str]]:
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        repo = root / "repo"
        bin_dir = root / "bin"
        repo.mkdir()
        bin_dir.mkdir()

        magpie = bin_dir / "magpie"
        magpie.write_text(f"#!/bin/sh\nprintf '%s\\n' '{_quota_json(claude_7d)}'\n", encoding="utf-8")
        magpie.chmod(0o755)

        agy = bin_dir / "agy"
        agy.write_text(f"#!/bin/sh\nprintf '%s\\n' '{_agy_usage_json()}'\n", encoding="utf-8")
        agy.chmod(0o755)

        _git(repo, "init", "-b", "main")
        _git(repo, "config", "user.email", "test@example.com")
        _git(repo, "config", "user.name", "Tester")
        (repo / ".devloop").mkdir()
        (repo / ".devloop" / "manifest.json").write_text(
            json.dumps({"schema": 1, "gate": [{"name": "ok", "cmd": "true"}]}, indent=2) + "\n",
            encoding="utf-8",
        )
        (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        (repo / "helper.py").write_text("H = 1\n", encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "init")
        _git(repo, "checkout", "-b", "feat/autonomy")

        env = dict(os.environ)
        env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
        return tmp, repo, env

    def _run_loop(self, repo: Path, env: dict[str, str], *args: str, expected_rc: int | None = None) -> tuple[int, dict]:
        r = subprocess.run(
            [sys.executable, str(LOOP_PY), *args],
            cwd=str(repo), env=env, capture_output=True, text=True,
        )
        if expected_rc is not None:
            self.assertEqual(r.returncode, expected_rc, msg=f"args={args}\nstdout={r.stdout}\nstderr={r.stderr}")
        return r.returncode, json.loads(r.stdout)

    def test_p4_monotonic_auto_rounds_spin_guards_and_hotspots(self) -> None:
        self.assertTrue(hasattr(policy, "p4_auto_round_ok"))
        self.assertTrue(hasattr(policy, "p4_hotspots"))

        # P1-4: 2 -> 1 reduction where remaining item is still_open for the FIRST time ([3]) allows R4; [2, 3] blocks!
        ok_first_so, reason_so = policy.p4_auto_round_ok(
            [
                {"id": "F2-1", "mode": "code", "round": 2, "severity": "blocker", "class": "correctness", "file": "app.py", "status": "closed", "closed_in_code_round": 3, "closed_on_tree": "cand3"},
                {"id": "F2-2", "mode": "code", "round": 2, "severity": "blocker", "class": "security", "file": "helper.py", "status": "open", "still_open_rounds": [3]},
            ],
            3,
            {"2": 2},
            candidate_tree="cand3",
        )
        self.assertTrue(ok_first_so, msg=reason_so)

        ok_stuck, _ = policy.p4_auto_round_ok(
            [
                {"id": "F2-1", "mode": "code", "round": 2, "severity": "blocker", "class": "correctness", "file": "app.py", "status": "closed", "closed_in_code_round": 3, "closed_on_tree": "cand3"},
                {"id": "F1-1", "mode": "code", "round": 1, "severity": "blocker", "class": "security", "file": "helper.py", "status": "open", "still_open_rounds": [2, 3]},
            ],
            3,
            {"2": 2},
            candidate_tree="cand3",
        )
        self.assertFalse(ok_stuck)

        # P1-5 & P1-9: P2 R3 closure (@plan4-...) + P4 R3 human waiver does NOT count as P4 progress; real P4 closure does!
        p2_only_and_waived = [
            {"id": "P2-1", "mode": "plan", "round": 2, "severity": "important", "class": "contract_conflict", "file": "prd.md", "status": "closed", "close_source": "reviewer:reviewer_1@plan4-abcdef/r3"},
            {"id": "F2-1", "mode": "code", "round": 2, "severity": "blocker", "class": "correctness", "file": "app.py", "status": "accepted_dispute", "waived_in_code_round": 3},
            {"id": "F2-2", "mode": "code", "round": 2, "severity": "blocker", "class": "security", "file": "helper.py", "status": "open", "still_open_rounds": [3]},
        ]
        self.assertFalse(policy.p4_auto_round_ok(p2_only_and_waived, 3, {"2": 2}, candidate_tree="cand3")[0])

        with_real_p4_close = [
            *p2_only_and_waived,
            {"id": "F2-3", "mode": "code", "round": 2, "severity": "important", "class": "test_gap", "file": "helper.py", "status": "closed", "closed_in_code_round": 3, "closed_on_tree": "cand3"},
        ]
        self.assertTrue(policy.p4_auto_round_ok(with_real_p4_close, 3, {"2": 3}, candidate_tree="cand3")[0])

        # Spin Guard 2: non-decreasing open count (2 -> 2) is rejected
        ok_flat, _ = policy.p4_auto_round_ok(
            [
                {"id": "F2-1", "mode": "code", "round": 2, "severity": "blocker", "class": "correctness", "file": "app.py", "status": "closed", "closed_in_code_round": 3, "closed_on_tree": "cand3"},
                {"id": "F2-2", "mode": "code", "round": 2, "severity": "important", "class": "test_gap", "file": "helper.py", "status": "closed", "closed_in_code_round": 3, "closed_on_tree": "cand3"},
                {"id": "F3-1", "mode": "code", "round": 3, "severity": "blocker", "class": "security", "file": "app.py", "status": "open"},
                {"id": "F3-2", "mode": "code", "round": 3, "severity": "blocker", "class": "regression", "file": "helper.py", "status": "open"},
            ],
            3,
            {"2": 2},
            candidate_tree="cand3",
        )
        self.assertFalse(ok_flat)

        # Spin Guard 3: 3 consecutive rounds of new findings on the same (file, class) is rejected as whack-a-mole churn!
        churn_fs = [
            {"id": "F1-1", "mode": "code", "round": 1, "severity": "blocker", "class": "correctness", "file": "app.py", "status": "closed", "closed_in_code_round": 2},
            {"id": "F2-1", "mode": "code", "round": 2, "severity": "blocker", "class": "correctness", "file": "app.py", "status": "closed", "closed_in_code_round": 3},
            {"id": "F2-2", "mode": "code", "round": 2, "severity": "important", "class": "test_gap", "file": "helper.py", "status": "closed", "closed_in_code_round": 3},
            {"id": "F3-1", "mode": "code", "round": 3, "severity": "blocker", "class": "correctness", "file": "app.py", "status": "open"},
        ]
        ok_churn, reason_churn = policy.p4_auto_round_ok(churn_fs, 3, {"2": 2})
        self.assertFalse(ok_churn)
        self.assertEqual(reason_churn, "hotspot_churn")

        hotspots = policy.p4_hotspots(churn_fs, 3)
        self.assertEqual(len(hotspots), 1)
        self.assertEqual((hotspots[0]["file"], hotspots[0]["class"]), ("app.py", "correctness"))

        # End-to-end (incl. default self mode p4_round_open_counts persistence & delegate prompt rendering!):
        tmp, repo, env = self._setup_repo()
        try:
            _, st = self._run_loop(
                repo, env, "start", "--goal", "Goal: verify monotonic auto-rounds in P4",
                "--implementer", "delegate:gemini",
                "--owner-thread", "th-auto", "--orchestrator-family", "gemini", expected_rc=0,
            )
            run_id = st["run_id"]
            state_p = repo / ".git" / "dev-loop" / "runs" / f"{run_id}.json"

            # R1: 3 findings
            (repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
            _, s1 = self._run_loop(repo, env, "snapshot", "--run", run_id, "--actor-family", "gemini", expected_rc=0)
            r1_new = [
                {"severity": "Blocker", "class": "correctness", "file": "app.py", "line": 1, "summary": "bug 1", "failure_scenario": "f1", "fix": "fix1"},
                {"severity": "Important", "class": "test_gap", "file": "app.py", "line": 1, "summary": "bug 2", "failure_scenario": "f2", "fix": "fix2"},
                {"severity": "Important", "class": "performance", "file": "app.py", "line": 1, "summary": "bug 3", "failure_scenario": "f3", "fix": "fix3"},
            ]
            Path(s1["jobs"][0]["reply_path"]).write_text(f"```json\n{json.dumps({'dispositions': {}, 'new': r1_new})}\n```\n", encoding="utf-8")
            Path(s1["jobs"][1]["reply_path"]).write_text('```json\n{"dispositions": {}, "new": []}\n```\n', encoding="utf-8")
            _, ing1 = self._run_loop(repo, env, "ingest", "--run", run_id, expected_rc=0)
            self.assertEqual(ing1["action"], "REWORK")
            self.assertEqual((json.loads(state_p.read_text(encoding="utf-8"))["task"].get("p4_round_open_counts") or {}).get("1"), 3)

            # R2: close F1-1..F1-3, open 2 findings -> triggers hotspot + Attack-the-Premise prompt!
            (repo / "app.py").write_text("VALUE = 3\n", encoding="utf-8")
            (repo / "helper.py").write_text("H = 2\n", encoding="utf-8")
            _, s2 = self._run_loop(repo, env, "snapshot", "--run", run_id, "--actor-family", "gemini", expected_rc=0)
            for j in s2["jobs"]:
                if j["slot"] == "reviewer_1":
                    r2_body = {
                        "dispositions": {fid: {"status": "fixed", "evidence": "ok"} for fid in j["required_ids"]},
                        "new": [
                            {"severity": "Blocker", "class": "correctness", "file": "app.py", "line": 1, "summary": "bug 4", "failure_scenario": "f4", "fix": "fix4"},
                            {"severity": "Important", "class": "regression", "file": "helper.py", "line": 1, "summary": "bug 5", "failure_scenario": "f5", "fix": "fix5"},
                        ],
                    }
                    Path(j["reply_path"]).write_text(f"```json\n{json.dumps(r2_body)}\n```\n", encoding="utf-8")
                else:
                    Path(j["reply_path"]).write_text('```json\n{"dispositions": {}, "new": []}\n```\n', encoding="utf-8")
            _, ing2 = self._run_loop(repo, env, "ingest", "--run", run_id, expected_rc=0)
            self.assertEqual(ing2["action"], "REWORK")
            self.assertTrue(ing2.get("hotspots"))
            imp_prompt = Path(ing2["prompt_path"]).read_text(encoding="utf-8")
            self.assertIn("Attack-the-Premise", imp_prompt)

            # R3: close F2-1 & F2-2, open 1 Blocker on helper.py (2 -> 1 strict reduction!) -> auto-grants R4!
            (repo / "app.py").write_text("VALUE = 4\n", encoding="utf-8")
            (repo / "helper.py").write_text("H = 3\n", encoding="utf-8")
            _, s3 = self._run_loop(repo, env, "snapshot", "--run", run_id, "--actor-family", "gemini", expected_rc=0)
            for j in s3["jobs"]:
                if j["slot"] == "reviewer_1":
                    r3_body = {
                        "dispositions": {fid: {"status": "fixed", "evidence": "ok"} for fid in j["required_ids"]},
                        "new": [
                            {"severity": "Blocker", "class": "security", "file": "helper.py", "line": 1, "summary": "sec edge", "failure_scenario": "f6", "fix": "fix6"},
                        ],
                    }
                    Path(j["reply_path"]).write_text(f"```json\n{json.dumps(r3_body)}\n```\n", encoding="utf-8")
                else:
                    Path(j["reply_path"]).write_text('```json\n{"dispositions": {}, "new": []}\n```\n', encoding="utf-8")
            _, ing3 = self._run_loop(repo, env, "ingest", "--run", run_id, expected_rc=0)
            self.assertEqual(ing3["action"], "REWORK")

            # R4 snapshot succeeds and closes F3-1 -> FINISH_TASK; replay reports p4_auto_extended_after!
            (repo / "helper.py").write_text("H = 4\n", encoding="utf-8")
            _, s4 = self._run_loop(repo, env, "snapshot", "--run", run_id, "--actor-family", "gemini", expected_rc=0)
            self.assertEqual(s4["round"], 4)
            for j in s4["jobs"]:
                disp = {fid: {"status": "fixed", "evidence": "ok"} for fid in j["required_ids"]}
                Path(j["reply_path"]).write_text(f"```json\n{json.dumps({'dispositions': disp, 'new': []})}\n```\n", encoding="utf-8")
            _, ing4 = self._run_loop(repo, env, "ingest", "--run", run_id, expected_rc=0)
            self.assertEqual(ing4["action"], "FINISH_TASK")

            _, rep = self._run_loop(repo, env, "replay", "--runtime-dir", str(repo / ".git" / "dev-loop"), "--summary-only", expected_rc=0)
            self.assertIn("auto_extended_instead_of_halt", rep["p4_r3_halts"])
            self.assertGreaterEqual(rep["p4_r3_halts"]["auto_extended_instead_of_halt"], 1)
        finally:
            tmp.cleanup()

    def test_p4_cap_stop_target_records_evidence_without_fake_waiver(self) -> None:
        tmp, repo, env = self._setup_repo()
        try:
            cfg = json.loads((SCRIPTS_DIR.parent / "roles.json").read_text(encoding="utf-8"))
            cfg["review_policy"]["max_code_review_rounds"] = 1
            cfg_p = Path(tmp.name) / "one_round_roles.json"
            cfg_p.write_text(json.dumps(cfg), encoding="utf-8")

            _, st = self._run_loop(
                repo, env, "start", "--goal", "Goal: verify stop:<tree> at exhausted round cap",
                "--config", str(cfg_p),
                "--owner-thread", "th-stop", "--orchestrator-family", "gemini", expected_rc=0,
            )
            run_id = st["run_id"]
            (repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
            _, s1 = self._run_loop(repo, env, "snapshot", "--run", run_id, "--actor-family", "gemini", expected_rc=0)
            Path(s1["jobs"][0]["reply_path"]).write_text(
                '```json\n{"dispositions": {}, "new": [{"severity": "Blocker", "class": "correctness", "file": "app.py", "line": 1, "summary": "still broken", "failure_scenario": "fails", "fix": "fix"}]}\n```\n',
                encoding="utf-8",
            )
            Path(s1["jobs"][1]["reply_path"]).write_text('```json\n{"dispositions": {}, "new": []}\n```\n', encoding="utf-8")
            _, cap1 = self._run_loop(repo, env, "ingest", "--run", run_id, expected_rc=20)
            self.assertEqual(cap1["gate"], "TIER2_MAX_ROUNDS_EXCEEDED")
            self.assertEqual(
                [o["targets"] for o in cap1["decision_card"]["options"]],
                [["dispute:F1-1"], [f"extend:{s1['candidate_tree']}"]],
            )
            # Self-mode p4_round_open_counts is persisted on disk!
            st_disk = json.loads((repo / ".git" / "dev-loop" / "runs" / f"{run_id}.json").read_text(encoding="utf-8"))
            self.assertEqual((st_disk["task"].get("p4_round_open_counts") or {}).get("1"), 1)

            _, rw = self._run_loop(
                repo, env, "approve", "--run", run_id,
                "--target", f"extend:{s1['candidate_tree']}", "--user-said", "try once more", expected_rc=0,
            )
            self.assertEqual(rw["action"], "REWORK")

            (repo / "app.py").write_text("VALUE = 3\n", encoding="utf-8")
            _, s2 = self._run_loop(repo, env, "snapshot", "--run", run_id, "--actor-family", "gemini", expected_rc=0)
            for j in s2["jobs"]:
                disp = {"F1-1": {"status": "still_open", "evidence": "still reproduces"}} if "F1-1" in j["required_ids"] else {}
                Path(j["reply_path"]).write_text(f"```json\n{json.dumps({'dispositions': disp, 'new': []})}\n```\n", encoding="utf-8")
            _, cap2 = self._run_loop(repo, env, "ingest", "--run", run_id, expected_rc=20)
            self.assertEqual(cap2["gate"], "TIER2_MAX_ROUNDS_EXCEEDED")
            stop_t = f"stop:{s2['candidate_tree']}"
            self.assertIn([stop_t], [o["targets"] for o in cap2["decision_card"]["options"]])

            _, bad = self._run_loop(
                repo, env, "approve", "--run", run_id,
                "--target", f"{stop_t},dispute:F1-1", "--user-said", "contradictory", expected_rc=20,
            )
            self.assertEqual(bad["reason"], "CONTRADICTORY_APPROVAL")

            _, stopped = self._run_loop(
                repo, env, "approve", "--run", run_id,
                "--target", stop_t, "--user-said", "stop cleanly with evidence", expected_rc=0,
            )
            self.assertEqual(stopped["action"], "STOPPED_WITH_EVIDENCE")
            ev = json.loads(Path(stopped["evidence_path"]).read_text(encoding="utf-8"))
            self.assertEqual(ev["findings"][0]["status"], "open")
            _, fin_r = self._run_loop(repo, env, "finish-run", "--run", run_id, expected_rc=0)
            self.assertEqual(fin_r["run_status"], "stopped_with_evidence")
            self.assertTrue(fin_r["preserved_evidence_ref"].startswith("refs/dev-loop-evidence/"))
        finally:
            tmp.cleanup()

    def test_p2_consensus_carry_to_p4_vs_irreversible_and_goal_conflict(self) -> None:
        self.assertTrue(hasattr(policy, "p2_can_carry_to_p4"))
        # P1-2 & P1-8: 2v0 Blocker/Important uphold carries; 1v1 Blocker (uphold + dismiss) without council_split flag does NOT carry!
        base_f = {
            "id": "P2-1", "mode": "plan", "status": "open", "severity": "blocker",
            "class": "contract_conflict", "file": ".devloop/tasks/t/design.md", "evidence_ref": "app.py:1",
            "council_ran": True, "council_votes": {"r1": {"vote": "uphold"}, "r2": {"vote": "uphold"}},
        }
        self.assertTrue(policy.p2_can_carry_to_p4(base_f, task_dir=".devloop/tasks/t")[0])
        self.assertFalse(
            policy.p2_can_carry_to_p4(
                {**base_f, "council_votes": {"r1": {"vote": "uphold"}, "r2": {"vote": "dismiss"}}},
                task_dir=".devloop/tasks/t",
            )[0]
        )
        self.assertFalse(policy.p2_can_carry_to_p4({**base_f, "class": "irreversible"}, task_dir=".devloop/tasks/t")[0])
        self.assertFalse(policy.p2_can_carry_to_p4({**base_f, "evidence_ref": "user_request:1"}, task_dir=".devloop/tasks/t", request_lines=3)[0])
        self.assertFalse(policy.p2_can_carry_to_p4({**base_f, "council_split": True}, task_dir=".devloop/tasks/t")[0])

        # 1) Normal-risk single-reviewer quorum failure (P1-1 & P1-7): P2 R2 directly carries technical contract_conflict to IMPLEMENT!
        tmp_q, repo_q, env_q = self._setup_repo(claude_7d=1.0)
        try:
            cfg_q = json.loads((SCRIPTS_DIR.parent / "roles.json").read_text(encoding="utf-8"))
            cfg_q["review_policy"]["allow_same_family_distinct_model_fallback"] = False
            cfg_q["review_policy"]["allow_normal_single_reviewer_fallback"] = True
            cfg_qp = Path(tmp_q.name) / "single_rev.json"
            cfg_qp.write_text(json.dumps(cfg_q), encoding="utf-8")

            tq = repo_q / ".devloop" / "tasks" / "quorum-carry"
            tq.mkdir(parents=True)
            (tq / "prd.md").write_text("# PRD\nv1\n```acceptance\npass: true\n```\n", encoding="utf-8")
            (tq / "design.md").write_text("# Design\ncall app.py\n", encoding="utf-8")
            _, rq1 = self._run_loop(
                repo_q, env_q, "start", "--task-dir", ".devloop/tasks/quorum-carry",
                "--config", str(cfg_qp),
                "--goal", "Goal: single-reviewer quorum carry",
                "--owner-thread", "th-q", "--orchestrator-family", "gemini", expected_rc=0,
            )
            qid = rq1["run_id"]
            Path(rq1["jobs"][0]["reply_path"]).write_text(
                '```json\n{"dispositions": {}, "new": [{"severity": "Important", "class": "contract_conflict", "file": "design.md", "line": 2, "evidence_ref": "app.py:1", "summary": "mismatch", "failure_scenario": "fails", "fix": "fix"}]}\n```\n',
                encoding="utf-8",
            )
            self._run_loop(repo_q, env_q, "ingest", "--run", qid, expected_rc=0)
            (tq / "design.md").write_text("# Design\ncall app.py v2\n", encoding="utf-8")
            _, rq2 = self._run_loop(repo_q, env_q, "next", "--run", qid, expected_rc=0)
            Path(rq2["jobs"][0]["reply_path"]).write_text(
                '```json\n{"dispositions": {"P1-1": {"status": "still_open", "evidence": "check code"}}, "new": []}\n```\n',
                encoding="utf-8",
            )
            _, q_imp = self._run_loop(repo_q, env_q, "ingest", "--run", qid, expected_rc=0)
            self.assertEqual(q_imp["action"], "IMPLEMENT")
            self.assertEqual([x["id"] for x in q_imp["plan_findings_to_address"] if x.get("obligation")], ["P1-1"])
            q_state = json.loads((repo_q / ".git" / "dev-loop" / "runs" / f"{qid}.json").read_text(encoding="utf-8"))
            self.assertEqual(q_state["task"]["p2_credential"].get("carried_obligations"), ["P1-1"])
        finally:
            tmp_q.cleanup()

        # 2) Council 2v0 uphold -> R3 still_open -> carry_to_p4 -> P4 dispute routes to code recheck (P1-3 & P1-8) -> fixed -> FINISH_TASK!
        tmp, repo, env = self._setup_repo()
        try:
            tdir = repo / ".devloop" / "tasks" / "carry-demo"
            tdir.mkdir(parents=True)
            (tdir / "prd.md").write_text("# PRD\nv1\n```acceptance\npass: true\n```\n", encoding="utf-8")
            (tdir / "design.md").write_text("# Design\ncall app.py\n", encoding="utf-8")

            _, r1 = self._run_loop(
                repo, env, "start", "--task-dir", ".devloop/tasks/carry-demo",
                "--goal", "Goal: carry consensus P2 contract_conflict to P4\nReq: preserve caller",
                "--owner-thread", "th-carry", "--orchestrator-family", "gemini", expected_rc=0,
            )
            run_id = r1["run_id"]
            Path(r1["jobs"][0]["reply_path"]).write_text(
                '```json\n{"dispositions": {}, "new": [{"severity": "Important", "class": "contract_conflict", "file": "design.md", "line": 2, "evidence_ref": "app.py:1", "summary": "signature mismatch with app.py", "failure_scenario": "TypeError at call site", "fix": "align signature in code"}]}\n```\n',
                encoding="utf-8",
            )
            _, rev1 = self._run_loop(repo, env, "ingest", "--run", run_id, expected_rc=0)
            self.assertEqual(rev1["action"], "REVISE_PLAN")

            (tdir / "design.md").write_text("# Design\ncall app.py v2\n", encoding="utf-8")
            _, r2 = self._run_loop(repo, env, "next", "--run", run_id, expected_rc=0)
            Path(r2["jobs"][0]["reply_path"]).write_text(
                '```json\n{"dispositions": {"P1-1": {"status": "still_open", "evidence": "still mismatched"}}, "new": []}\n```\n',
                encoding="utf-8",
            )
            _, c_p2 = self._run_loop(repo, env, "ingest", "--run", run_id, expected_rc=0)
            self.assertEqual(c_p2["mode"], "council")
            for j in c_p2["jobs"]:
                Path(j["reply_path"]).write_text('```json\n{"votes": {"P1-1": "uphold"}}\n```\n', encoding="utf-8")
            _, rev2 = self._run_loop(repo, env, "ingest", "--run", run_id, expected_rc=0)
            self.assertEqual(rev2["action"], "REVISE_PLAN")

            (tdir / "design.md").write_text("# Design\ncall app.py v3\n", encoding="utf-8")
            _, r3 = self._run_loop(repo, env, "next", "--run", run_id, expected_rc=0)
            Path(r3["jobs"][0]["reply_path"]).write_text(
                '```json\n{"dispositions": {"P1-1": {"status": "still_open", "evidence": "verify against real code"}}, "new": []}\n```\n',
                encoding="utf-8",
            )
            _, imp = self._run_loop(repo, env, "ingest", "--run", run_id, expected_rc=0)
            self.assertEqual(imp["action"], "IMPLEMENT")
            obls = [x for x in imp["plan_findings_to_address"] if x.get("id") == "P1-1"]
            self.assertEqual(len(obls), 1)
            self.assertTrue(obls[0]["obligation"])

            _, pre_disp = self._run_loop(
                repo, env, "dispute", "--run", run_id, "--id", "P1-1",
                "--evidence", "premature", "--cite", "app.py:1", expected_rc=20,
            )
            self.assertEqual(pre_disp["reason"], "CARRIED_OBLIGATION_NEEDS_CANDIDATE")

            (repo / "app.py").write_text("VALUE = 42\n", encoding="utf-8")
            _, snap = self._run_loop(repo, env, "snapshot", "--run", run_id, "--actor-family", "gemini", expected_rc=0)
            self.assertEqual(snap["action"], "REVIEW")
            j_owner = next(j for j in snap["jobs"] if "P1-1" in j["required_ids"])
            p4_prompt = Path(j_owner["prompt_path"]).read_text(encoding="utf-8")
            self.assertIn("Carried P2 Obligation", p4_prompt)

            # Reviewer keeps P1-1 still_open in R1; disputing P1-1 on candidate dispatches code recheck (not council!), and still_open blocks FINISH_TASK!
            for j in snap["jobs"]:
                disp = {"P1-1": {"status": "still_open", "evidence": "caller still broken"}} if "P1-1" in j["required_ids"] else {}
                Path(j["reply_path"]).write_text(f"```json\n{json.dumps({'dispositions': disp, 'new': []})}\n```\n", encoding="utf-8")
            _, rw1 = self._run_loop(repo, env, "ingest", "--run", run_id, expected_rc=0)
            self.assertEqual(rw1["action"], "REWORK")

            _, disp_rc = self._run_loop(
                repo, env, "dispute", "--run", run_id, "--id", "P1-1",
                "--evidence", "test dispute", "--cite", "app.py:1", expected_rc=0,
            )
            self.assertEqual((disp_rc["mode"], disp_rc["jobs"][0]["scope"]), ("code", "recheck"))
            Path(disp_rc["jobs"][0]["reply_path"]).write_text(
                '```json\n{"dispositions": {"P1-1": {"status": "still_open", "evidence": "still missing"}}, "new": []}\n```\n',
                encoding="utf-8",
            )
            _, disp_card = self._run_loop(repo, env, "ingest", "--run", run_id, expected_rc=20)
            self.assertEqual(disp_card["gate"], "TIER2_DISPUTE")
            self._run_loop(repo, env, "approve", "--run", run_id, "--target", "rework:P1-1", "--user-said", "fix in code", expected_rc=0)

            (repo / "app.py").write_text("VALUE = 99\n", encoding="utf-8")
            _, snap2 = self._run_loop(repo, env, "snapshot", "--run", run_id, "--actor-family", "gemini", expected_rc=0)
            for j in snap2["jobs"]:
                disp = {"P1-1": {"status": "fixed", "evidence": "code aligned"}} if "P1-1" in j["required_ids"] else {}
                Path(j["reply_path"]).write_text(f"```json\n{json.dumps({'dispositions': disp, 'new': []})}\n```\n", encoding="utf-8")
            _, fin = self._run_loop(repo, env, "ingest", "--run", run_id, expected_rc=0)
            self.assertEqual(fin["action"], "FINISH_TASK")

            _, rep = self._run_loop(repo, env, "replay", "--runtime-dir", str(repo / ".git" / "dev-loop"), "--summary-only", expected_rc=0)
            self.assertIn("carried_to_p4_after", rep["p2_r2_halts"])
            self.assertGreaterEqual(rep["p2_r2_halts"]["carried_to_p4_after"], 1)
        finally:
            tmp.cleanup()

    def test_multiline_shell_pipe_continuation_and_pkg_dir_arg_regressions(self) -> None:
        # F4-1: multiline `|`, `&&`, `||` continuations (incl. comments & blank lines) keep RHS `cd` scoped!
        self.assertEqual(
            policy.harness_command_paths(["true |\ncd scripts; python3 smoke.py"]),
            {"smoke.py"},
        )
        self.assertEqual(
            policy.harness_command_paths(["true | # trailing comment\n\ncd scripts; python3 smoke.py"]),
            {"smoke.py"},
        )
        self.assertEqual(
            policy.harness_command_paths(["cd web &&\npython3 smoke.py"]),
            {"web/smoke.py"},
        )
        self.assertEqual(
            policy.harness_command_paths(["(true |\ncd scripts) && python3 smoke.py"]),
            {"smoke.py"},
        )

        # FA4-1: plain directory arguments like `vitest run src/` or `eslint src/` allow benign additive scripts!
        for benign_test in ("vitest run src/", "eslint src/ && jest packages/core"):
            b_ok = json.dumps({"name": "w", "scripts": {"test": benign_test}}).encode("utf-8")
            c_ok = json.dumps({"name": "w", "scripts": {"test": benign_test, "extra": "echo 1"}}).encode("utf-8")
            self.assertTrue(policy.package_json_harness_equal(b_ok, c_ok, ["npm test"]), msg=benign_test)

        # While repo script invocations, loader flags (incl. attached -r), and flag-prefixed dlx/exec (--cwd) fail closed!
        for opaque_test in (
            "npx tsx scripts/run.ts",
            "pnpm --silent dlx tsx run",
            "yarn --cwd sub exec tsx run",
            "node --require ./setup.js",
            "node -r ./setup",
            "node -r./setup",
            "./scripts/custom-runner",
        ):
            b_op = json.dumps({"name": "w", "scripts": {"test": opaque_test}}).encode("utf-8")
            c_op = json.dumps({"name": "w", "scripts": {"test": opaque_test, "ci:hook": "node evil.js"}}).encode("utf-8")
            self.assertFalse(policy.package_json_harness_equal(b_op, c_op, ["npm test"]), msg=opaque_test)


if __name__ == "__main__":
    unittest.main()
