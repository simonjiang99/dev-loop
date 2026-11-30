from __future__ import annotations

import argparse
import importlib
import json
import os
import shutil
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


class TrustAutonomyEdgeTests(unittest.TestCase):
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
        _git(repo, "checkout", "-b", "feat/autonomy-edge")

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

    def test_p1_5_r3_recheck_withdrawal_never_triggers_auto_round(self) -> None:
        # P1-5: An R2 finding withdrawn via `recheck` in R3 has `close_source = reviewer:...@<tree>/r3`
        # without `closed_in_code_round`; it must NOT count as non-recheck P4 closure progress!
        recheck_only_fs = [
            {
                "id": "F2-1", "mode": "code", "round": 2, "severity": "blocker", "class": "correctness",
                "file": "app.py", "status": "withdrawn", "close_source": "reviewer:reviewer_1@cand3abcdef0/r3",
            },
            {
                "id": "F2-2", "mode": "code", "round": 2, "severity": "blocker", "class": "security",
                "file": "helper.py", "status": "open", "still_open_rounds": [3],
            },
        ]
        ok, why = policy.p4_auto_round_ok(recheck_only_fs, 3, {"2": 2}, candidate_tree="cand3abcdef01234567890123456789012345678")
        self.assertFalse(ok)
        self.assertEqual(why, "no_p4_reviewer_closure")

    def test_p2_1_and_p2_2_waiver_baseline_and_replay_waiver_reconstruction(self) -> None:
        # End-to-end verification of P2-1 (R3 partial waiver + extend -> R4 2->2 flat halts)
        # AND P2-2 (replay reconstructs human waivers from events.jsonl and degrades if event log is missing).
        tmp, repo, env = self._setup_repo()
        try:
            _, st = self._run_loop(
                repo, env, "start", "--goal", "Goal: verify waiver baseline and replay reconstruction",
                "--owner-thread", "th-edge", "--orchestrator-family", "gemini", expected_rc=0,
            )
            run_id = st["run_id"]
            state_p = repo / ".git" / "dev-loop" / "runs" / f"{run_id}.json"

            # R1: 3 findings
            (repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
            (repo / "helper.py").write_text("H = 10\n", encoding="utf-8")
            _, s1 = self._run_loop(repo, env, "snapshot", "--run", run_id, "--actor-family", "gemini", expected_rc=0)
            r1_new = [
                {"severity": "Important", "class": "correctness", "file": "app.py", "line": 1, "summary": "b1", "failure_scenario": "f1", "fix": "x1"},
                {"severity": "Important", "class": "test_gap", "file": "app.py", "line": 1, "summary": "b2", "failure_scenario": "f2", "fix": "x2"},
                {"severity": "Important", "class": "performance", "file": "helper.py", "line": 1, "summary": "b3", "failure_scenario": "f3", "fix": "x3"},
            ]
            Path(s1["jobs"][0]["reply_path"]).write_text(f"```json\n{json.dumps({'dispositions': {}, 'new': r1_new})}\n```\n", encoding="utf-8")
            Path(s1["jobs"][1]["reply_path"]).write_text('```json\n{"dispositions": {}, "new": []}\n```\n', encoding="utf-8")
            self._run_loop(repo, env, "ingest", "--run", run_id, expected_rc=0)

            # R2: keep all 3 open (3 open at end of R2)
            (repo / "app.py").write_text("VALUE = 3\n", encoding="utf-8")
            _, s2 = self._run_loop(repo, env, "snapshot", "--run", run_id, "--actor-family", "gemini", expected_rc=0)
            for j in s2["jobs"]:
                disp = {fid: {"status": "still_open", "evidence": "open"} for fid in j["required_ids"]}
                Path(j["reply_path"]).write_text(f"```json\n{json.dumps({'dispositions': disp, 'new': []})}\n```\n", encoding="utf-8")
            self._run_loop(repo, env, "ingest", "--run", run_id, expected_rc=0)
            self.assertEqual(json.loads(state_p.read_text(encoding="utf-8"))["task"]["p4_round_open_counts"]["2"], 3)

            # R3: close F1-1 & F1-2, fix F1-3 too, and open 3 new Blockers (3 -> 3 flat at R3!)
            (repo / "app.py").write_text("VALUE = 4\n", encoding="utf-8")
            (repo / "helper.py").write_text("H = 2\n", encoding="utf-8")
            _, s3 = self._run_loop(repo, env, "snapshot", "--run", run_id, "--actor-family", "gemini", expected_rc=0)
            for j in s3["jobs"]:
                if j["slot"] == "reviewer_1":
                    r3_body = {
                        "dispositions": {fid: {"status": "fixed", "evidence": "fixed"} for fid in j["required_ids"]},
                        "new": [
                            {"severity": "Blocker", "class": "security", "file": "app.py", "line": 1, "summary": "n1", "failure_scenario": "fn1", "fix": "fx1"},
                            {"severity": "Blocker", "class": "regression", "file": "helper.py", "line": 1, "summary": "n2", "failure_scenario": "fn2", "fix": "fx2"},
                            {"severity": "Blocker", "class": "correctness", "file": "helper.py", "line": 1, "summary": "n3", "failure_scenario": "fn3", "fix": "fx3"},
                        ],
                    }
                    Path(j["reply_path"]).write_text(f"```json\n{json.dumps(r3_body)}\n```\n", encoding="utf-8")
                else:
                    Path(j["reply_path"]).write_text('```json\n{"dispositions": {}, "new": []}\n```\n', encoding="utf-8")
            _, cap3 = self._run_loop(repo, env, "ingest", "--run", run_id, expected_rc=20)
            self.assertEqual(cap3["gate"], "TIER2_MAX_ROUNDS_EXCEEDED")

            # Human waives F3-3 at R3: still 2 open + 1 waived = 3 >= prev_cnt(3) -> stays at TIER2_MAX_ROUNDS_EXCEEDED!
            self._run_loop(repo, env, "approve", "--run", run_id, "--target", "dispute:F3-3", "--user-said", "waive F3-3", expected_rc=20)
            # P2-2: Replay at R3 with F3-3 waived must see p4_auto_extended_after == False!
            _, rep_r3 = self._run_loop(repo, env, "replay", "--runtime-dir", str(repo / ".git" / "dev-loop"), expected_rc=0)
            self.assertFalse(rep_r3["per_task"][0]["p4_auto_extended_after"])
            self.assertEqual(rep_r3["per_task"][0]["degraded"], [])

            # P2-1: R3 baseline stored in state must be actual remaining open count (2, NOT 3)!
            self.assertEqual(json.loads(state_p.read_text(encoding="utf-8"))["task"]["p4_round_open_counts"]["3"], 2)

            # Human extends into R4; R4 closes F3-1, keeps F3-2 open ([4]), and adds 1 new Blocker (2 -> 2 flat!).
            # Must halt at TIER2_MAX_ROUNDS_EXCEEDED instead of falsely comparing 2 < 3!
            self._run_loop(repo, env, "approve", "--run", run_id, "--target", f"extend:{s3['candidate_tree']}", "--user-said", "extend once", expected_rc=0)
            (repo / "app.py").write_text("VALUE = 5\n", encoding="utf-8")
            _, s4 = self._run_loop(repo, env, "snapshot", "--run", run_id, "--actor-family", "gemini", expected_rc=0)
            for j in s4["jobs"]:
                if j["slot"] == "reviewer_1":
                    r4_body = {
                        "dispositions": {
                            "F3-1": {"status": "fixed", "evidence": "ok"},
                            "F3-2": {"status": "still_open", "evidence": "still broken"},
                        },
                        "new": [
                            {"severity": "Blocker", "class": "performance", "file": "app.py", "line": 1, "summary": "n4", "failure_scenario": "fn4", "fix": "fx4"},
                        ],
                    }
                    Path(j["reply_path"]).write_text(f"```json\n{json.dumps(r4_body)}\n```\n", encoding="utf-8")
                else:
                    Path(j["reply_path"]).write_text('```json\n{"dispositions": {}, "new": []}\n```\n', encoding="utf-8")
            _, cap4 = self._run_loop(repo, env, "ingest", "--run", run_id, expected_rc=20)
            self.assertEqual(cap4["gate"], "TIER2_MAX_ROUNDS_EXCEEDED")

            # P2-2 fallback: if events.jsonl is missing on a task with accepted_dispute waivers, replay flags missing_event_log!
            ev_log = repo / ".git" / "dev-loop" / "runs" / f"{run_id}.events.jsonl"
            ev_backup = ev_log.read_bytes()
            ev_log.unlink()
            try:
                _, rep_deg = self._run_loop(repo, env, "replay", "--runtime-dir", str(repo / ".git" / "dev-loop"), expected_rc=0)
                self.assertIn("missing_event_log", rep_deg["per_task"][0]["degraded"])
            finally:
                ev_log.write_bytes(ev_backup)
        finally:
            tmp.cleanup()

    def test_carried_council_decide_and_p2_reentry_clears_carry(self) -> None:
        # Carried obligations never council-settle on `defer` votes
        self.assertEqual(policy.council_decide("important", "correctness", ["defer", "defer"], "code", carried=True), "upheld")
        self.assertEqual(policy.council_decide("important", "correctness", ["defer", "dismiss"], "code", carried=True), "split")

        # p2_reentry clears carry_to_p4 and populates required_ids on re-entered P2 R1!
        tmp, repo, env = self._setup_repo(claude_7d=1.0)
        try:
            cfg_q = json.loads((SCRIPTS_DIR.parent / "roles.json").read_text(encoding="utf-8"))
            cfg_q["review_policy"]["allow_same_family_distinct_model_fallback"] = False
            cfg_q["review_policy"]["allow_normal_single_reviewer_fallback"] = True
            cfg_qp = Path(tmp.name) / "single_rev.json"
            cfg_qp.write_text(json.dumps(cfg_q), encoding="utf-8")

            tq = repo / ".devloop" / "tasks" / "reentry-carry"
            tq.mkdir(parents=True)
            (tq / "prd.md").write_text("# PRD\nv1\n```acceptance\npass: true\n```\n", encoding="utf-8")
            (tq / "design.md").write_text("# Design\ncall app.py\n", encoding="utf-8")
            _, rq1 = self._run_loop(
                repo, env, "start", "--task-dir", ".devloop/tasks/reentry-carry",
                "--config", str(cfg_qp), "--goal", "Goal: reentry carry reset",
                "--owner-thread", "th-re", "--orchestrator-family", "gemini", expected_rc=0,
            )
            qid = rq1["run_id"]
            Path(rq1["jobs"][0]["reply_path"]).write_text(
                '```json\n{"dispositions": {}, "new": [{"severity": "Important", "class": "contract_conflict", "file": "design.md", "line": 2, "evidence_ref": "app.py:1", "summary": "mismatch", "failure_scenario": "fails", "fix": "fix"}]}\n```\n',
                encoding="utf-8",
            )
            self._run_loop(repo, env, "ingest", "--run", qid, expected_rc=0)
            (tq / "design.md").write_text("# Design\ncall app.py v2\n", encoding="utf-8")
            _, rq2 = self._run_loop(repo, env, "next", "--run", qid, expected_rc=0)
            Path(rq2["jobs"][0]["reply_path"]).write_text(
                '```json\n{"dispositions": {"P1-1": {"status": "still_open", "evidence": "check code"}}, "new": []}\n```\n',
                encoding="utf-8",
            )
            _, imp = self._run_loop(repo, env, "ingest", "--run", qid, expected_rc=0)
            self.assertEqual(imp["action"], "IMPLEMENT")

            # Modify design.md before snapshot -> triggers p2_reentry, clears carry_to_p4, and puts P1-1 in R1 required_ids!
            (tq / "design.md").write_text("# Design\ncall app.py v3\n", encoding="utf-8")
            _, re_r1 = self._run_loop(repo, env, "next", "--run", qid, expected_rc=0)
            self.assertEqual(re_r1["action"], "REVIEW")
            self.assertEqual(re_r1["jobs"][0]["required_ids"], ["P1-1"])
            st_re = json.loads((repo / ".git" / "dev-loop" / "runs" / f"{qid}.json").read_text(encoding="utf-8"))
            self.assertFalse(st_re["task"]["findings"][0].get("carry_to_p4"))
        finally:
            tmp.cleanup()

    def test_f1_1_f1_2_f1_3_f1_4_f1_5_p4_r1_regressions(self) -> None:
        # F1-5: fallback prev_cnt without round_open_counts uses waived_prior, never canceling same-round human waivers!
        fs_f1_5 = [
            {"id": "F2-1", "mode": "code", "round": 2, "severity": "blocker", "class": "correctness", "file": "app.py", "status": "closed", "closed_in_code_round": 3, "closed_on_tree": "c3"},
            {"id": "F2-2", "mode": "code", "round": 2, "severity": "blocker", "class": "test_gap", "file": "helper.py", "status": "closed", "closed_in_code_round": 3, "closed_on_tree": "c3"},
            {"id": "F3-1", "mode": "code", "round": 3, "severity": "blocker", "class": "security", "file": "app.py", "status": "open"},
            {"id": "F3-2", "mode": "code", "round": 3, "severity": "blocker", "class": "regression", "file": "helper.py", "status": "accepted_dispute", "waived_in_code_round": 3},
        ]
        self.assertEqual(policy.p4_auto_round_ok(fs_f1_5, 3, None, candidate_tree="c3"), (False, "non_decreasing_open_count"))

        # F1-1 & F1-3: configured max_code_review_rounds=2 + max_auto_blocker_rounds=3 grants R3 on 2->1 reduction,
        # whereas max_code_review_rounds=2 + max_auto_blocker_rounds=2 halts AND replay matches online review_policy!
        tmp, repo, env = self._setup_repo()
        try:
            cfg23 = json.loads((SCRIPTS_DIR.parent / "roles.json").read_text(encoding="utf-8"))
            cfg23["review_policy"]["max_code_review_rounds"] = 2
            cfg23["review_policy"]["max_auto_blocker_rounds"] = 3
            cfg23_p = Path(tmp.name) / "r2_auto3.json"
            cfg23_p.write_text(json.dumps(cfg23), encoding="utf-8")

            _, st1 = self._run_loop(
                repo, env, "start", "--goal", "Goal: F1-1 base_rounds=2 auto-extends to R3",
                "--config", str(cfg23_p), "--owner-thread", "th-f11", "--orchestrator-family", "gemini", expected_rc=0,
            )
            rid1 = st1["run_id"]
            (repo / "app.py").write_text("VALUE = 11\n", encoding="utf-8")
            (repo / "helper.py").write_text("H = 11\n", encoding="utf-8")
            _, s1 = self._run_loop(repo, env, "snapshot", "--run", rid1, "--actor-family", "gemini", expected_rc=0)
            r1_items = [
                {"severity": "Important", "class": "correctness", "file": "app.py", "line": 1, "summary": "a", "failure_scenario": "fa", "fix": "xa"},
                {"severity": "Blocker", "class": "security", "file": "helper.py", "line": 1, "summary": "b", "failure_scenario": "fb", "fix": "xb"},
            ]
            Path(s1["jobs"][0]["reply_path"]).write_text(f"```json\n{json.dumps({'dispositions': {}, 'new': r1_items})}\n```\n", encoding="utf-8")
            Path(s1["jobs"][1]["reply_path"]).write_text('```json\n{"dispositions": {}, "new": []}\n```\n', encoding="utf-8")
            self._run_loop(repo, env, "ingest", "--run", rid1, expected_rc=0)

            (repo / "app.py").write_text("VALUE = 12\n", encoding="utf-8")
            _, s2 = self._run_loop(repo, env, "snapshot", "--run", rid1, "--actor-family", "gemini", expected_rc=0)
            for j in s2["jobs"]:
                if j["slot"] == "reviewer_1":
                    r2_disp = {"F1-1": {"status": "fixed", "evidence": "ok"}, "F1-2": {"status": "still_open", "evidence": "open"}}
                    Path(j["reply_path"]).write_text(f"```json\n{json.dumps({'dispositions': r2_disp, 'new': []})}\n```\n", encoding="utf-8")
                else:
                    Path(j["reply_path"]).write_text('```json\n{"dispositions": {}, "new": []}\n```\n', encoding="utf-8")
            # F1-1: R2 auto-extends to REWORK (auto_rounds=1) instead of halting!
            _, rw2 = self._run_loop(repo, env, "ingest", "--run", rid1, expected_rc=0)
            self.assertEqual(rw2["action"], "REWORK")
            _, rep1 = self._run_loop(repo, env, "replay", "--runtime-dir", str(repo / ".git" / "dev-loop"), expected_rc=0)
            t1_rep = next(t for t in rep1["per_task"] if t["run_id"] == rid1)
            self.assertTrue(t1_rep["p4_auto_extended_after"])
            self.assertFalse(t1_rep["p4_halt_after"])
            self._run_loop(repo, env, "finish-run", "--run", rid1, "--abort", expected_rc=0)
            _git(repo, "checkout", "--", "app.py", "helper.py")

            # F1-3: max_code_review_rounds=3 + max_auto_blocker_rounds=3 -> online halts AND replay reports p4_auto_extended_after=False!
            cfg33 = json.loads((SCRIPTS_DIR.parent / "roles.json").read_text(encoding="utf-8"))
            cfg33["review_policy"]["max_code_review_rounds"] = 3
            cfg33["review_policy"]["max_auto_blocker_rounds"] = 3
            cfg33_p = Path(tmp.name) / "r3_auto3.json"
            cfg33_p.write_text(json.dumps(cfg33), encoding="utf-8")
            _, st3 = self._run_loop(
                repo, env, "start", "--goal", "Goal: F1-3 zero auto budget replay parity",
                "--config", str(cfg33_p), "--owner-thread", "th-f13", "--orchestrator-family", "gemini", expected_rc=0,
            )
            rid3 = st3["run_id"]
            (repo / "app.py").write_text("VALUE = 21\n", encoding="utf-8")
            (repo / "helper.py").write_text("H = 21\n", encoding="utf-8")
            _, c1 = self._run_loop(repo, env, "snapshot", "--run", rid3, "--actor-family", "gemini", expected_rc=0)
            Path(c1["jobs"][0]["reply_path"]).write_text(f"```json\n{json.dumps({'dispositions': {}, 'new': r1_items})}\n```\n", encoding="utf-8")
            Path(c1["jobs"][1]["reply_path"]).write_text('```json\n{"dispositions": {}, "new": []}\n```\n', encoding="utf-8")
            self._run_loop(repo, env, "ingest", "--run", rid3, expected_rc=0)
            (repo / "app.py").write_text("VALUE = 22\n", encoding="utf-8")
            _, c2 = self._run_loop(repo, env, "snapshot", "--run", rid3, "--actor-family", "gemini", expected_rc=0)
            for j in c2["jobs"]:
                disp = {fid: {"status": "still_open", "evidence": "open"} for fid in j["required_ids"]}
                Path(j["reply_path"]).write_text(f"```json\n{json.dumps({'dispositions': disp, 'new': []})}\n```\n", encoding="utf-8")
            self._run_loop(repo, env, "ingest", "--run", rid3, expected_rc=0)
            (repo / "app.py").write_text("VALUE = 23\n", encoding="utf-8")
            _, c3 = self._run_loop(repo, env, "snapshot", "--run", rid3, "--actor-family", "gemini", expected_rc=0)
            for j in c3["jobs"]:
                if j["slot"] == "reviewer_1":
                    Path(j["reply_path"]).write_text(
                        '```json\n{"dispositions": {"F1-1": {"status": "fixed", "evidence": "ok"}, "F1-2": {"status": "still_open", "evidence": "open"}}, "new": []}\n```\n',
                        encoding="utf-8",
                    )
                else:
                    Path(j["reply_path"]).write_text('```json\n{"dispositions": {}, "new": []}\n```\n', encoding="utf-8")
            _, halt3 = self._run_loop(repo, env, "ingest", "--run", rid3, expected_rc=20)
            self.assertEqual(halt3["gate"], "TIER2_MAX_ROUNDS_EXCEEDED")
            _, rep3 = self._run_loop(repo, env, "replay", "--runtime-dir", str(repo / ".git" / "dev-loop"), expected_rc=0)
            t3_rep = next(t for t in rep3["per_task"] if t["run_id"] == rid3)
            self.assertFalse(t3_rep["p4_auto_extended_after"])
            self.assertTrue(t3_rep["p4_halt_after"])
            self._run_loop(repo, env, "finish-run", "--run", rid3, "--abort", expected_rc=0)
            _git(repo, "checkout", "--", "app.py", "helper.py")

            # F1-2 & F1-4:
            # (a) Incomplete P2 council (only 1 of 2 seats ingested) is NOT counted as p2_carried_after in replay!
            # (b) Mixed P2 batch (P1-1 carryable after R3 + P1-2 irreversible stuck): waiving P1-2 while prd.md mutates during
            #     freeze_acceptance halts with PLAN_MODIFIED_DURING_WAIVE and zero persisted state changes!
            td = repo / ".devloop" / "tasks" / "f12-f14"
            td.mkdir(parents=True)
            mut_script = repo / "test_mutate_base.py"
            mut_script.write_text("def test_red() -> None:\n    assert False\n", encoding="utf-8")
            _git(repo, "add", "test_mutate_base.py")
            _git(repo, "commit", "-m", "add base red helper")
            (td / "prd.md").write_text("# PRD\nv1\n```acceptance\nred: test_mutate_base.py::test_red\n```\n", encoding="utf-8")
            (td / "design.md").write_text("# Design\ncall app.py\n", encoding="utf-8")
            _, sp1 = self._run_loop(
                repo, env, "start", "--task-dir", ".devloop/tasks/f12-f14",
                "--goal", "Goal: verify F1-2 incomplete council replay and F1-4 waive_guard TOCTOU",
                "--owner-thread", "th-f12", "--orchestrator-family", "gemini", expected_rc=0,
            )
            rid_p = sp1["run_id"]
            p_items = [
                {"severity": "Important", "class": "contract_conflict", "file": "design.md", "line": 2, "evidence_ref": "app.py:1", "summary": "tech", "failure_scenario": "f1", "fix": "x1"},
                {"severity": "Important", "class": "irreversible", "file": "design.md", "line": 2, "evidence_ref": "app.py:1", "summary": "irrev", "failure_scenario": "f2", "fix": "x2"},
            ]
            Path(sp1["jobs"][0]["reply_path"]).write_text(f"```json\n{json.dumps({'dispositions': {}, 'new': p_items})}\n```\n", encoding="utf-8")
            self._run_loop(repo, env, "ingest", "--run", rid_p, expected_rc=0)
            (td / "design.md").write_text("# Design\ncall app.py v2\n", encoding="utf-8")
            _, sp2 = self._run_loop(repo, env, "next", "--run", rid_p, expected_rc=0)
            Path(sp2["jobs"][0]["reply_path"]).write_text(
                '```json\n{"dispositions": {"P1-1": {"status": "still_open", "evidence": "open"}, "P1-2": {"status": "still_open", "evidence": "open"}}, "new": []}\n```\n',
                encoding="utf-8",
            )
            _, c_jobs = self._run_loop(repo, env, "ingest", "--run", rid_p, expected_rc=0)
            self.assertEqual(c_jobs["mode"], "council")
            # Ingest ONLY seat 1's vote (`--job`): seat 2 is still pending -> replay must NOT report p2_carried_after!
            Path(c_jobs["jobs"][0]["reply_path"]).write_text('```json\n{"votes": {"P1-1": "uphold", "P1-2": "uphold"}}\n```\n', encoding="utf-8")
            _, aw = self._run_loop(repo, env, "ingest", "--run", rid_p, "--job", c_jobs["jobs"][0]["job_id"], expected_rc=0)
            self.assertEqual(aw["action"], "AWAIT_REPLIES")
            _, rep_mid = self._run_loop(repo, env, "replay", "--runtime-dir", str(repo / ".git" / "dev-loop"), expected_rc=0)
            tp_mid = next(t for t in rep_mid["per_task"] if t["run_id"] == rid_p)
            self.assertEqual(tp_mid["p2_carried_after"], [])
            self.assertTrue(tp_mid["p2_halt_after"])

            # Complete seat 2 -> grants R3 delta -> keep both still_open at R3 -> PLAN_RISK_UNRESOLVED on stuck P1-2!
            Path(c_jobs["jobs"][1]["reply_path"]).write_text('```json\n{"votes": {"P1-1": "uphold", "P1-2": "uphold"}}\n```\n', encoding="utf-8")
            _, rev_r3 = self._run_loop(repo, env, "ingest", "--run", rid_p, expected_rc=0)
            self.assertEqual(rev_r3["action"], "REVISE_PLAN")
            (td / "design.md").write_text("# Design\ncall app.py v3\n", encoding="utf-8")
            _, sp3 = self._run_loop(repo, env, "next", "--run", rid_p, expected_rc=0)
            Path(sp3["jobs"][0]["reply_path"]).write_text(
                '```json\n{"dispositions": {"P1-1": {"status": "still_open", "evidence": "code"}, "P1-2": {"status": "still_open", "evidence": "irrev"}}, "new": []}\n```\n',
                encoding="utf-8",
            )
            _, nd_p = self._run_loop(repo, env, "ingest", "--run", rid_p, expected_rc=20)
            self.assertEqual(nd_p["gate"], "PLAN_RISK_UNRESOLVED")

            # F1-4: Verify in-process TOCTOU race during `freeze_acceptance` when waiving `dispute:P1-2` with `carryable=[P1-1]`!
            loop_mod = importlib.import_module("loop")
            orig_freeze = loop_mod.freeze_acceptance

            def racing_freeze(r_arg: Path, st_arg: dict, phase_arg: str):
                res = orig_freeze(r_arg, st_arg, phase_arg)
                (r_arg / ".devloop" / "tasks" / "f12-f14" / "design.md").write_text("# Design\ntampered during freeze!\n", encoding="utf-8")
                return res

            old_cwd = os.getcwd()
            os.chdir(repo)
            try:
                loop_mod.freeze_acceptance = racing_freeze
                ns = argparse.Namespace(run=rid_p, target=["dispute:P1-2"], user_said="waive irrev")
                with self.assertRaises(SystemExit) as cm:
                    loop_mod.cmd_approve(ns)
                self.assertEqual(cm.exception.code, 20)
            finally:
                loop_mod.freeze_acceptance = orig_freeze
                os.chdir(old_cwd)
                (td / "design.md").write_text("# Design\ncall app.py v3\n", encoding="utf-8")

            # Neither P1-2 waiver, P1-1 carry_to_p4, nor p2_credential was persisted on disk!
            st_after = json.loads((repo / ".git" / "dev-loop" / "runs" / f"{rid_p}.json").read_text(encoding="utf-8"))
            by_fid = {x["id"]: x for x in st_after["task"]["findings"]}
            self.assertEqual(by_fid["P1-2"]["status"], "open")
            self.assertFalse(by_fid["P1-1"].get("carry_to_p4"))
            self.assertIsNone(st_after["task"]["p2_credential"])
        finally:
            tmp.cleanup()

    def test_f2_1_f2_2_and_f2_3_p4_r2_regressions(self) -> None:
        # 1) F2-1: Carryable P2 finding hitting FIX_PREFLIGHT at credential freeze, then editing prd.md to fix it ->
        #    `next` routes cleanly through bounded `p2_reentry` (no PLAN_MODIFIED_DURING_WAIVE deadlock)!
        tmp_f21, repo_f21, env_f21 = self._setup_repo(claude_7d=1.0)
        try:
            cfg_s = json.loads((SCRIPTS_DIR.parent / "roles.json").read_text(encoding="utf-8"))
            cfg_s["review_policy"]["allow_same_family_distinct_model_fallback"] = False
            cfg_s["review_policy"]["allow_normal_single_reviewer_fallback"] = True
            cfg_sp = Path(tmp_f21.name) / "single_f21.json"
            cfg_sp.write_text(json.dumps(cfg_s), encoding="utf-8")

            t21 = repo_f21 / ".devloop" / "tasks" / "f21-reentry"
            t21.mkdir(parents=True)
            red_f = repo_f21 / "test_f21_red.py"
            red_f.write_text("def test_f21() -> None:\n    assert False\n", encoding="utf-8")
            _git(repo_f21, "add", "test_f21_red.py")
            _git(repo_f21, "commit", "-m", "add f21 red")
            (t21 / "prd.md").write_text("# PRD\nv1\n```acceptance\nred: test_f21_red.py::test_f21\n```\n", encoding="utf-8")
            (t21 / "design.md").write_text("# Design\ncall app.py\n", encoding="utf-8")

            _, r1 = self._run_loop(
                repo_f21, env_f21, "start", "--task-dir", ".devloop/tasks/f21-reentry",
                "--config", str(cfg_sp), "--goal", "Goal: F2-1 preflight fix after P2 carry",
                "--owner-thread", "th-f21", "--orchestrator-family", "gemini", expected_rc=0,
            )
            rid21 = r1["run_id"]
            Path(r1["jobs"][0]["reply_path"]).write_text(
                '```json\n{"dispositions": {}, "new": [{"severity": "Important", "class": "contract_conflict", "file": "design.md", "line": 2, "evidence_ref": "app.py:1", "summary": "sig", "failure_scenario": "fails", "fix": "fix"}]}\n```\n',
                encoding="utf-8",
            )
            self._run_loop(repo_f21, env_f21, "ingest", "--run", rid21, expected_rc=0)
            (t21 / "design.md").write_text("# Design\ncall app.py v2\n", encoding="utf-8")
            _, r2 = self._run_loop(repo_f21, env_f21, "next", "--run", rid21, expected_rc=0)
            Path(r2["jobs"][0]["reply_path"]).write_text(
                '```json\n{"dispositions": {"P1-1": {"status": "still_open", "evidence": "check code"}}, "new": []}\n```\n',
                encoding="utf-8",
            )
            # Trigger real FIX_PREFLIGHT at P2 credential freeze during R2 `ingest`, then edit prd.md and run `next`!
            loop_mod = importlib.import_module("loop")
            orig_freeze21 = loop_mod.freeze_acceptance
            old_cwd21 = os.getcwd()
            os.chdir(repo_f21)
            try:
                st21_p = repo_f21 / ".git" / "dev-loop" / "runs" / f"{rid21}.json"
                st21_obj = json.loads(st21_p.read_text(encoding="utf-8"))
                st21_obj["task"]["acceptance_pre"] = None
                st21_p.write_text(json.dumps(st21_obj), encoding="utf-8")
                loop_mod.freeze_acceptance = lambda *_: ("ACCEPTANCE_NOT_RED_AT_BASE", {"mock": True})
                with self.assertRaises(SystemExit) as cm_ing:
                    loop_mod.cmd_ingest(argparse.Namespace(run=rid21, job=None, file=None))
                self.assertEqual(cm_ing.exception.code, 0)
            finally:
                loop_mod.freeze_acceptance = orig_freeze21
                os.chdir(old_cwd21)

            (t21 / "prd.md").write_text("# PRD\nv2 fixed acceptance\n```acceptance\nred: test_f21_red.py::test_f21\npass: true\n```\n", encoding="utf-8")

            # `next` must NOT deadlock on PLAN_RISK_UNRESOLVED; it routes through bounded p2_reentry -> REVIEW!
            _, re21 = self._run_loop(repo_f21, env_f21, "next", "--run", rid21, expected_rc=0)
            self.assertEqual((re21["action"], re21["mode"]), ("REVIEW", "plan"))
            self.assertEqual(re21["jobs"][0]["required_ids"], ["P1-1"])
            Path(re21["jobs"][0]["reply_path"]).write_text(
                '```json\n{"dispositions": {"P1-1": {"status": "fixed", "evidence": "resolved in v2"}}, "new": []}\n```\n',
                encoding="utf-8",
            )
            _, imp21 = self._run_loop(repo_f21, env_f21, "ingest", "--run", rid21, expected_rc=0)
            self.assertEqual(imp21["action"], "IMPLEMENT")
        finally:
            tmp_f21.cleanup()

        # 2) F2-2: Active task that carried P1-1 into P4 and later opened a P4 council (1 seat pending)
        #    must STILL report `p2_carried_after == ["P1-1"]` in `replay`!
        tmp_f22, repo_f22, env_f22 = self._setup_repo()
        try:
            t22 = repo_f22 / ".devloop" / "tasks" / "f22-p4-council"
            t22.mkdir(parents=True)
            (t22 / "prd.md").write_text("# PRD\nv1\n```acceptance\npass: true\n```\n", encoding="utf-8")
            (t22 / "design.md").write_text("# Design\ncall app.py\n", encoding="utf-8")
            _, p1 = self._run_loop(
                repo_f22, env_f22, "start", "--task-dir", ".devloop/tasks/f22-p4-council",
                "--goal", "Goal: F2-2 P4 pending council does not erase P2 carry in replay",
                "--owner-thread", "th-f22", "--orchestrator-family", "gemini", expected_rc=0,
            )
            rid22 = p1["run_id"]
            Path(p1["jobs"][0]["reply_path"]).write_text(
                '```json\n{"dispositions": {}, "new": [{"severity": "Important", "class": "contract_conflict", "file": "design.md", "line": 2, "evidence_ref": "app.py:1", "summary": "sig", "failure_scenario": "fails", "fix": "fix"}]}\n```\n',
                encoding="utf-8",
            )
            self._run_loop(repo_f22, env_f22, "ingest", "--run", rid22, expected_rc=0)
            (t22 / "design.md").write_text("# Design\ncall app.py v2\n", encoding="utf-8")
            _, p2 = self._run_loop(repo_f22, env_f22, "next", "--run", rid22, expected_rc=0)
            Path(p2["jobs"][0]["reply_path"]).write_text(
                '```json\n{"dispositions": {"P1-1": {"status": "still_open", "evidence": "open"}}, "new": []}\n```\n',
                encoding="utf-8",
            )
            _, pc = self._run_loop(repo_f22, env_f22, "ingest", "--run", rid22, expected_rc=0)
            for j in pc["jobs"]:
                Path(j["reply_path"]).write_text('```json\n{"votes": {"P1-1": "uphold"}}\n```\n', encoding="utf-8")
            self._run_loop(repo_f22, env_f22, "ingest", "--run", rid22, expected_rc=0)
            (t22 / "design.md").write_text("# Design\ncall app.py v3\n", encoding="utf-8")
            _, p3 = self._run_loop(repo_f22, env_f22, "next", "--run", rid22, expected_rc=0)
            Path(p3["jobs"][0]["reply_path"]).write_text(
                '```json\n{"dispositions": {"P1-1": {"status": "still_open", "evidence": "code"}}, "new": []}\n```\n',
                encoding="utf-8",
            )
            _, imp22 = self._run_loop(repo_f22, env_f22, "ingest", "--run", rid22, expected_rc=0)
            self.assertEqual(imp22["action"], "IMPLEMENT")

            # Enter P4 R1, keep P1-1 open + raise F1-1 Important, then dispute F1-1 to open a P4 council!
            (repo_f22 / "app.py").write_text("VALUE = 77\n", encoding="utf-8")
            _, sn22 = self._run_loop(repo_f22, env_f22, "snapshot", "--run", rid22, "--actor-family", "gemini", expected_rc=0)
            for j in sn22["jobs"]:
                if j["slot"] == "reviewer_1":
                    body22 = {
                        "dispositions": {"P1-1": {"status": "still_open", "evidence": "still open"}},
                        "new": [{"severity": "Important", "class": "correctness", "file": "app.py", "line": 1, "summary": "c", "failure_scenario": "fc", "fix": "xc"}],
                    }
                    Path(j["reply_path"]).write_text(f"```json\n{json.dumps(body22)}\n```\n", encoding="utf-8")
                else:
                    Path(j["reply_path"]).write_text('```json\n{"dispositions": {}, "new": []}\n```\n', encoding="utf-8")
            self._run_loop(repo_f22, env_f22, "ingest", "--run", rid22, expected_rc=0)
            _, c_p4 = self._run_loop(repo_f22, env_f22, "dispute", "--run", rid22, "--id", "F1-1", "--evidence", "dispute f1", "--cite", "app.py:1", expected_rc=0)
            self.assertEqual(c_p4["mode"], "council")
            # While P4 council is pending, replay MUST still preserve p2_carried_after == ["P1-1"]!
            _, rep22 = self._run_loop(repo_f22, env_f22, "replay", "--runtime-dir", str(repo_f22 / ".git" / "dev-loop"), expected_rc=0)
            self.assertEqual(rep22["per_task"][0]["p2_carried_after"], ["P1-1"])

            # 3) F2-3: Multi-step auto-rounds (base=2, auto_cap=4): R1(3) -> R2(2, auto #1) -> R3(1, auto #2 -> R4 REWORK):
            #    Replay after R3 (before R4 replies) must report p4_auto_extended_after=True AND p4_halt_after=False!
            self._run_loop(repo_f22, env_f22, "finish-run", "--run", rid22, "--abort", expected_rc=0)
            _git(repo_f22, "checkout", "--", "app.py")
            shutil.rmtree(t22)
            cfg24 = json.loads((SCRIPTS_DIR.parent / "roles.json").read_text(encoding="utf-8"))
            cfg24["review_policy"]["max_code_review_rounds"] = 2
            cfg24["review_policy"]["max_auto_blocker_rounds"] = 4
            cfg24_p = Path(tmp_f22.name) / "r2_auto4.json"
            cfg24_p.write_text(json.dumps(cfg24), encoding="utf-8")
            _, st24 = self._run_loop(
                repo_f22, env_f22, "start", "--goal", "Goal: F2-3 second consecutive auto-round replay parity",
                "--config", str(cfg24_p), "--owner-thread", "th-f23", "--orchestrator-family", "gemini", expected_rc=0,
            )
            rid24 = st24["run_id"]
            (repo_f22 / "app.py").write_text("VALUE = 31\n", encoding="utf-8")
            (repo_f22 / "helper.py").write_text("H = 31\n", encoding="utf-8")
            _, m1 = self._run_loop(repo_f22, env_f22, "snapshot", "--run", rid24, "--actor-family", "gemini", expected_rc=0)
            m1_new = [
                {"severity": "Important", "class": "correctness", "file": "app.py", "line": 1, "summary": "m1", "failure_scenario": "fm1", "fix": "xm1"},
                {"severity": "Important", "class": "test_gap", "file": "app.py", "line": 1, "summary": "m2", "failure_scenario": "fm2", "fix": "xm2"},
                {"severity": "Important", "class": "performance", "file": "helper.py", "line": 1, "summary": "m3", "failure_scenario": "fm3", "fix": "xm3"},
            ]
            Path(m1["jobs"][0]["reply_path"]).write_text(f"```json\n{json.dumps({'dispositions': {}, 'new': m1_new})}\n```\n", encoding="utf-8")
            Path(m1["jobs"][1]["reply_path"]).write_text('```json\n{"dispositions": {}, "new": []}\n```\n', encoding="utf-8")
            self._run_loop(repo_f22, env_f22, "ingest", "--run", rid24, expected_rc=0)

            # R2: close F1-1 & F1-2, keep F1-3 open ([2]), add 1 Blocker F2-1 -> 3 -> 2 -> grants auto round #1 (R3)!
            (repo_f22 / "app.py").write_text("VALUE = 32\n", encoding="utf-8")
            _, m2 = self._run_loop(repo_f22, env_f22, "snapshot", "--run", rid24, "--actor-family", "gemini", expected_rc=0)
            for j in m2["jobs"]:
                if j["slot"] == "reviewer_1":
                    m2_body = {
                        "dispositions": {
                            "F1-1": {"status": "fixed", "evidence": "ok"},
                            "F1-2": {"status": "fixed", "evidence": "ok"},
                            "F1-3": {"status": "still_open", "evidence": "open"},
                        },
                        "new": [{"severity": "Blocker", "class": "security", "file": "helper.py", "line": 1, "summary": "sec", "failure_scenario": "fsec", "fix": "xsec"}],
                    }
                    Path(j["reply_path"]).write_text(f"```json\n{json.dumps(m2_body)}\n```\n", encoding="utf-8")
                else:
                    Path(j["reply_path"]).write_text('```json\n{"dispositions": {}, "new": []}\n```\n', encoding="utf-8")
            self.assertEqual(self._run_loop(repo_f22, env_f22, "ingest", "--run", rid24, expected_rc=0)[1]["action"], "REWORK")

            # R3: close F1-3, keep F2-1 still_open for the FIRST time ([3]) -> 2 -> 1 -> grants auto round #2 (R4)!
            (repo_f22 / "helper.py").write_text("H = 33\n", encoding="utf-8")
            _, m3 = self._run_loop(repo_f22, env_f22, "snapshot", "--run", rid24, "--actor-family", "gemini", expected_rc=0)
            for j in m3["jobs"]:
                if j["slot"] == "reviewer_1":
                    m3_body = {
                        "dispositions": {
                            "F1-3": {"status": "fixed", "evidence": "ok"},
                            "F2-1": {"status": "still_open", "evidence": "first still_open"},
                        },
                        "new": [],
                    }
                    Path(j["reply_path"]).write_text(f"```json\n{json.dumps(m3_body)}\n```\n", encoding="utf-8")
                else:
                    Path(j["reply_path"]).write_text('```json\n{"dispositions": {}, "new": []}\n```\n', encoding="utf-8")
            self.assertEqual(self._run_loop(repo_f22, env_f22, "ingest", "--run", rid24, expected_rc=0)[1]["action"], "REWORK")

            _, rep24 = self._run_loop(repo_f22, env_f22, "replay", "--runtime-dir", str(repo_f22 / ".git" / "dev-loop"), expected_rc=0)
            t24_rep = next(t for t in rep24["per_task"] if t["run_id"] == rid24)
            self.assertTrue(t24_rep["p4_auto_extended_after"])
            self.assertFalse(t24_rep["p4_halt_after"])
        finally:
            tmp_f22.cleanup()

    def test_f3_1_and_f3_2_p4_r3_regressions(self) -> None:
        # F3-2: Extensionless repo script entrypoints passed to interpreters (`python3 -m trace --trace bin/check`,
        # `node bin/runner`, `jest --globalSetup ./bin/setup src/`) fail closed, while directory args on known
        # test/lint tools (`vitest run src/`, `eslint src/ && jest packages/core`) remain allowed!
        for opaque_cmd in (
            "python3 -m trace --trace bin/check",
            "node bin/runner",
            "jest --globalSetup ./bin/setup src/",
            "vitest --config=./tools/cfg run src/",
        ):
            b_op = json.dumps({"name": "w", "scripts": {"test": opaque_cmd}}).encode("utf-8")
            c_op = json.dumps({"name": "w", "scripts": {"test": opaque_cmd, "extra": "node x.js"}}).encode("utf-8")
            self.assertFalse(policy.package_json_harness_equal(b_op, c_op, ["npm test"]), msg=opaque_cmd)

        for benign_cmd in ("vitest run src/", "eslint src/ && jest packages/core"):
            b_ok = json.dumps({"name": "w", "scripts": {"test": benign_cmd}}).encode("utf-8")
            c_ok = json.dumps({"name": "w", "scripts": {"test": benign_cmd, "extra": "echo ok"}}).encode("utf-8")
            self.assertTrue(policy.package_json_harness_equal(b_ok, c_ok, ["npm test"]), msg=benign_cmd)

        # F3-1:
        # (a) `council_rework_budget: null` in review_policy never raises TypeError on max_rounds council uphold in replay;
        # (b) User-initiated `dispute` council uphold at the round cap when an open Blocker also exists does NOT fabricate
        #     `council_rework` budget, so replay still reports `p4_halt_after == True`!
        tmp, repo, env = self._setup_repo()
        try:
            cfg_null = json.loads((SCRIPTS_DIR.parent / "roles.json").read_text(encoding="utf-8"))
            cfg_null["review_policy"]["max_code_review_rounds"] = 1
            cfg_null["review_policy"]["council_rework_budget"] = None
            cfg_null_p = Path(tmp.name) / "null_crw.json"
            cfg_null_p.write_text(json.dumps(cfg_null), encoding="utf-8")

            # Case (a): max_rounds council uphold with council_rework_budget=null consumes budget via kernel event and enters REWORK
            _, st_a = self._run_loop(
                repo, env, "start", "--goal", "Goal: F3-1a null council_rework_budget replay",
                "--config", str(cfg_null_p), "--owner-thread", "th-f31a", "--orchestrator-family", "gemini", expected_rc=0,
            )
            rid_a = st_a["run_id"]
            (repo / "app.py").write_text("VALUE = 51\n", encoding="utf-8")
            _, sa1 = self._run_loop(repo, env, "snapshot", "--run", rid_a, "--actor-family", "gemini", expected_rc=0)
            Path(sa1["jobs"][0]["reply_path"]).write_text(
                '```json\n{"dispositions": {}, "new": [{"severity": "Important", "class": "correctness", "file": "app.py", "line": 1, "summary": "imp", "failure_scenario": "f", "fix": "x"}]}\n```\n',
                encoding="utf-8",
            )
            Path(sa1["jobs"][1]["reply_path"]).write_text('```json\n{"dispositions": {}, "new": []}\n```\n', encoding="utf-8")
            _, ca = self._run_loop(repo, env, "ingest", "--run", rid_a, expected_rc=0)
            self.assertEqual(ca["mode"], "council")
            for j in ca["jobs"]:
                Path(j["reply_path"]).write_text('```json\n{"votes": {"F1-1": "uphold"}}\n```\n', encoding="utf-8")
            _, rwa = self._run_loop(repo, env, "ingest", "--run", rid_a, expected_rc=0)
            self.assertEqual(rwa["action"], "REWORK")
            self._run_loop(repo, env, "finish-run", "--run", rid_a, "--abort", expected_rc=0)
            _git(repo, "checkout", "--", "app.py")

            # Case (b): R1 (at max_code_review_rounds=1) has 1 Blocker + 1 Important; disputing Important triggers a `dispute`
            # council that votes uphold -> online halts at TIER2_MAX_ROUNDS_EXCEEDED (no council_rework consumed!),
            # and replay with council_rework_budget=null succeeds and reports p4_halt_after == True!
            _, st_b = self._run_loop(
                repo, env, "start", "--goal", "Goal: F3-1b dispute council at cap does not inflate rework cap",
                "--config", str(cfg_null_p), "--owner-thread", "th-f31b", "--orchestrator-family", "gemini", expected_rc=0,
            )
            rid_b = st_b["run_id"]
            (repo / "app.py").write_text("VALUE = 52\n", encoding="utf-8")
            _, sb1 = self._run_loop(repo, env, "snapshot", "--run", rid_b, "--actor-family", "gemini", expected_rc=0)
            b_items = [
                {"severity": "Blocker", "class": "security", "file": "app.py", "line": 1, "summary": "blk", "failure_scenario": "fb", "fix": "xb"},
                {"severity": "Important", "class": "correctness", "file": "app.py", "line": 1, "summary": "imp2", "failure_scenario": "fi", "fix": "xi"},
            ]
            Path(sb1["jobs"][0]["reply_path"]).write_text(f"```json\n{json.dumps({'dispositions': {}, 'new': b_items})}\n```\n", encoding="utf-8")
            Path(sb1["jobs"][1]["reply_path"]).write_text('```json\n{"dispositions": {}, "new": []}\n```\n', encoding="utf-8")
            self.assertEqual(self._run_loop(repo, env, "ingest", "--run", rid_b, expected_rc=20)[1]["gate"], "TIER2_MAX_ROUNDS_EXCEEDED")
            _, cb = self._run_loop(repo, env, "dispute", "--run", rid_b, "--id", "F1-2", "--evidence", "check imp2", "--cite", "app.py:1", expected_rc=0)
            self.assertEqual(cb["mode"], "council")
            for j in cb["jobs"]:
                Path(j["reply_path"]).write_text('```json\n{"votes": {"F1-2": "uphold"}}\n```\n', encoding="utf-8")
            self.assertEqual(self._run_loop(repo, env, "ingest", "--run", rid_b, expected_rc=20)[1]["gate"], "TIER2_MAX_ROUNDS_EXCEEDED")

            _, rep_f31 = self._run_loop(repo, env, "replay", "--runtime-dir", str(repo / ".git" / "dev-loop"), expected_rc=0)
            ta = next(t for t in rep_f31["per_task"] if t["run_id"] == rid_a)
            tb = next(t for t in rep_f31["per_task"] if t["run_id"] == rid_b)
            self.assertFalse(ta["p4_halt_after"])
            self.assertTrue(tb["p4_halt_after"])
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
