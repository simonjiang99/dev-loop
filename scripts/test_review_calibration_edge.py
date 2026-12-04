#!/usr/bin/env python3
"""Edge regression tests for reviewer calibration, C1/C2 invariants, and replay fidelity."""

from __future__ import annotations

import datetime as dt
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
REPO_ROOT = SCRIPTS_DIR.parent
PROMPTS_DIR = REPO_ROOT / "prompts"
LOOP_PY = SCRIPTS_DIR / "loop.py"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

loop = importlib.import_module("loop")
policy = importlib.import_module("devloop.policy")

PASS_REPLY = 'Clean.\n```json\n{"dispositions": {}, "new": []}\n```\n'


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=str(repo), text=True, capture_output=True, check=True)


def _quota_json() -> str:
    reset_iso = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=3600)).isoformat(timespec="seconds")
    return json.dumps([
        {"provider": "claude", "kind": "subscription", "user": "c1", "windows": [
            {"name": "5 hours", "remaining": 80.0, "resetsAt": reset_iso},
            {"name": "7 days", "remaining": 80.0, "resetsAt": reset_iso},
        ]},
        {"provider": "codex", "kind": "subscription", "user": "x1", "windows": [
            {"name": "5 hours", "remaining": 80.0, "resetsAt": reset_iso},
            {"name": "7 days", "remaining": 80.0, "resetsAt": reset_iso},
        ]},
        {"provider": "agy-cli", "kind": "subscription", "user": "a1", "windows": [
            {"name": "5 hours", "pool": "Gemini", "remaining": 80.0, "resetsAt": reset_iso},
            {"name": "7 days", "pool": "Gemini", "remaining": 80.0, "resetsAt": reset_iso},
        ]},
    ])


def _reply(new: list[dict] | None = None, disp: dict | None = None) -> str:
    return "Review.\n```json\n" + json.dumps({"dispositions": disp or {}, "new": new or []}, ensure_ascii=False) + "\n```\n"


def _vote(votes: dict[str, str]) -> str:
    payload = {"votes": {fid: {"vote": v, "rationale": f"voted {v}"} for fid, v in votes.items()}}
    return "Vote.\n```json\n" + json.dumps(payload, ensure_ascii=False) + "\n```\n"


class TestReviewCalibrationEdge(unittest.TestCase):
    def _setup_repo(self) -> tuple[tempfile.TemporaryDirectory, Path, dict[str, str]]:
        tmp = tempfile.TemporaryDirectory(prefix="devloop-cal-edge-")
        root = Path(tmp.name)
        repo = root / "repo"
        repo.mkdir()
        _git(repo, "init", "-b", "main")
        _git(repo, "config", "user.email", "test@example.com")
        _git(repo, "config", "user.name", "Test User")
        (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        (repo / ".devloop").mkdir()
        (repo / ".devloop" / "manifest.json").write_text(
            json.dumps({"schema": 1, "gate": [{"name": "smoke", "cmd": "python3 -c 'import app'"}]}),
            encoding="utf-8",
        )
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "init")
        _git(repo, "checkout", "-b", "feat/cal-edge")
        qfile = root / "quota.json"
        qfile.write_text(_quota_json(), encoding="utf-8")
        env = {**os.environ, "DEV_LOOP_QUOTA_FILE": str(qfile)}
        return tmp, repo, env

    def _run_loop(self, repo: Path, env: dict[str, str], *args: str, expect_rc: int = 0) -> dict:
        r = subprocess.run(
            [sys.executable, str(LOOP_PY), *args],
            cwd=str(repo),
            env=env,
            text=True,
            capture_output=True,
        )
        self.assertEqual(r.returncode, expect_rc, msg=f"rc={r.returncode} stdout={r.stdout} stderr={r.stderr}")
        return json.loads(r.stdout)

    def test_c1_rejects_three_juror_two_vs_one_split(self) -> None:
        base_f = {
            "id": "P3-1", "mode": "plan", "status": "open", "severity": "important",
            "class": "contract_conflict", "file": ".devloop/tasks/t/design.md", "evidence_ref": "app.py:1",
            "council_ran": True, "council_trigger": "p2_residual", "council_split": True,
            "needs_decision": "council_split",
            "council_votes": {"r1": {"vote": "uphold"}, "r2": {"vote": "dismiss"}},
        }
        self.assertEqual(
            policy.p2_can_carry_to_p4(base_f, task_dir=".devloop/tasks/t", allow_split_carry=True),
            (True, "split_technical_obligation"),
        )
        three_juror = {
            **base_f,
            "council_votes": {"r1": {"vote": "uphold"}, "r2": {"vote": "uphold"}, "r3": {"vote": "dismiss"}},
        }
        self.assertEqual(
            policy.p2_can_carry_to_p4(three_juror, task_dir=".devloop/tasks/t", allow_split_carry=True),
            (False, "council_split"),
        )
        # Raw-vote check before defer->uphold conversion: defer + dismiss does NOT carry as a 1v1 uphold/dismiss split
        defer_dismiss = {
            **base_f,
            "council_votes": {"r1": {"vote": "defer"}, "r2": {"vote": "dismiss"}},
        }
        self.assertEqual(
            policy.p2_can_carry_to_p4(defer_dismiss, task_dir=".devloop/tasks/t", allow_split_carry=True),
            (False, "council_split"),
        )

    def test_council_tail_anchor_present_after_findings_section(self) -> None:
        council_text = (PROMPTS_DIR / "council.md").read_text(encoding="utf-8")
        after_findings = council_text.split("## Findings to Adjudicate", 1)[1]
        before_output = after_findings.split("## Output Format", 1)[0]
        self.assertRegex(before_output.lower(), r"final judgment check|realistic|disproportionate")

    def test_c1_council_rev_zero_still_halts_at_r3_split(self) -> None:
        tmp, repo, env = self._setup_repo()
        try:
            tdir = repo / ".devloop" / "tasks" / "c1-legacy"
            tdir.mkdir(parents=True)
            (tdir / "prd.md").write_text("# PRD\nReq: add(a, b)\n```acceptance\npass: true\n```\n", encoding="utf-8")
            (tdir / "design.md").write_text("# Design\nv1\n", encoding="utf-8")
            r1 = self._run_loop(
                repo, env, "start", "--task-dir", ".devloop/tasks/c1-legacy",
                "--risk", "high", "--goal", "Goal: legacy C1 compat\nReq: preserve add()",
                "--owner-thread", "th-c1l", "--orchestrator-family", "gemini",
            )
            run_id = r1["run_id"]
            st_path = repo / ".git" / "dev-loop" / "runs" / f"{run_id}.json"
            by1 = {j["slot"]: j for j in r1["jobs"]}
            Path(by1["reviewer_1"]["reply_path"]).write_text(
                _reply([{"severity": "Important", "class": "contract_conflict", "file": "design.md", "line": 2,
                         "evidence_ref": "app.py:1", "summary": "r1", "failure_scenario": "f1", "fix": "x1"}]),
                encoding="utf-8",
            )
            if "reviewer_2" in by1:
                Path(by1["reviewer_2"]["reply_path"]).write_text(PASS_REPLY, encoding="utf-8")
            self._run_loop(repo, env, "ingest", "--run", run_id)

            (tdir / "design.md").write_text("# Design\nv2\n", encoding="utf-8")
            r2 = self._run_loop(repo, env, "next", "--run", run_id)
            by2 = {j["slot"]: j for j in r2["jobs"]}
            Path(by2["reviewer_1"]["reply_path"]).write_text(
                _reply([{"severity": "Important", "class": "contract_conflict", "file": "design.md", "line": 2,
                         "evidence_ref": "app.py:1", "summary": "r2", "failure_scenario": "f2", "fix": "x2"}],
                       {"P1-1": {"status": "fixed"}}),
                encoding="utf-8",
            )
            if "reviewer_2" in by2:
                Path(by2["reviewer_2"]["reply_path"]).write_text(PASS_REPLY, encoding="utf-8")
            c2 = self._run_loop(repo, env, "ingest", "--run", run_id)
            for j in c2["jobs"]:
                Path(j["reply_path"]).write_text(_vote({"P2-1": "uphold"}), encoding="utf-8")
            self._run_loop(repo, env, "ingest", "--run", run_id)

            (tdir / "design.md").write_text("# Design\nv3\n", encoding="utf-8")
            r3 = self._run_loop(repo, env, "next", "--run", run_id)
            by3 = {j["slot"]: j for j in r3["jobs"]}
            Path(by3["reviewer_1"]["reply_path"]).write_text(
                _reply([{"severity": "Important", "class": "contract_conflict", "file": "design.md", "line": 2,
                         "evidence_ref": "app.py:1", "summary": "r3", "failure_scenario": "f3", "fix": "x3"}],
                       {"P2-1": {"status": "fixed"}}),
                encoding="utf-8",
            )
            if "reviewer_2" in by3:
                Path(by3["reviewer_2"]["reply_path"]).write_text(PASS_REPLY, encoding="utf-8")
            c3 = self._run_loop(repo, env, "ingest", "--run", run_id)

            # Verify council_open_trigger was logged in events.jsonl
            ev_lines = (repo / ".git" / "dev-loop" / "runs" / f"{run_id}.events.jsonl").read_text(encoding="utf-8").splitlines()
            ev_objs = [json.loads(x) for x in ev_lines]
            self.assertTrue(any(e.get("kind") == "council_open_trigger" and e.get("id") == "P3-1" and e.get("trigger") == "p2_residual" for e in ev_objs))

            # Downgrade in-flight task to council_rev=0 before R3 council ingest -> must NOT carry P3-1; stops with evidence
            st_raw = json.loads(st_path.read_text(encoding="utf-8"))
            st_raw["task"]["council_rev"] = 0
            st_path.write_text(json.dumps(st_raw), encoding="utf-8")

            c3_by = {j["slot"]: j for j in c3["jobs"]}
            Path(c3_by["reviewer_1"]["reply_path"]).write_text(_vote({"P3-1": "uphold"}), encoding="utf-8")
            Path(c3_by["reviewer_2"]["reply_path"]).write_text(_vote({"P3-1": "dismiss"}), encoding="utf-8")
            stop = self._run_loop(repo, env, "ingest", "--run", run_id, expect_rc=0)
            self.assertEqual(stop["action"], "STOPPED_WITH_EVIDENCE")
            st_after = json.loads(st_path.read_text(encoding="utf-8"))
            p3 = next(f for f in st_after["task"]["findings"] if f["id"] == "P3-1")
            self.assertFalse(p3.get("carry_to_p4"))
            self.assertEqual(p3.get("needs_decision"), "council_split")
            self._run_loop(repo, env, "finish-run", "--run", run_id, "--abort")
        finally:
            tmp.cleanup()

    def test_replay_filters_council_votes_by_required_ids(self) -> None:
        tmp, repo, env = self._setup_repo()
        try:
            rt = repo / ".git" / "dev-loop"
            tdir = repo / ".devloop" / "tasks" / "rep-req-filter"
            tdir.mkdir(parents=True)
            (tdir / "prd.md").write_text("# PRD\nv1\n```acceptance\npass: true\n```\n", encoding="utf-8")
            (tdir / "design.md").write_text("# Design\nDrop old table and call add().\n", encoding="utf-8")
            r1 = self._run_loop(
                repo, env, "start", "--task-dir", ".devloop/tasks/rep-req-filter",
                "--risk", "high", "--goal", "Goal: test replay vote filter\nReq: preserve add()",
                "--owner-thread", "th-rf", "--orchestrator-family", "gemini",
            )
            run_id = r1["run_id"]
            by1 = {j["slot"]: j for j in r1["jobs"]}
            Path(by1["reviewer_1"]["reply_path"]).write_text(
                _reply([
                    {"severity": "Blocker", "class": "irreversible", "file": "design.md", "line": 2,
                     "evidence_ref": "app.py:1", "summary": "open blocker", "failure_scenario": "drops data", "fix": "keep"},
                    {"severity": "Important", "class": "contract_conflict", "file": "design.md", "line": 2,
                     "evidence_ref": "app.py:1", "summary": "disputed non-blocker", "failure_scenario": "sig", "fix": "align"},
                ]),
                encoding="utf-8",
            )
            if "reviewer_2" in by1:
                Path(by1["reviewer_2"]["reply_path"]).write_text(PASS_REPLY, encoding="utf-8")
            self._run_loop(repo, env, "ingest", "--run", run_id)

            # Dispute ONLY P1-2 (non-Blocker); both jurors stuff out-of-batch P1-1: dismiss into the council reply!
            c = self._run_loop(
                repo, env, "dispute", "--run", run_id, "--id", "P1-2",
                "--evidence", "matches app.py", "--cite", "app.py:1",
            )
            self.assertEqual(c["jobs"][0]["required_ids"], ["P1-2"])
            for j in c["jobs"]:
                Path(j["reply_path"]).write_text(_vote({"P1-1": "dismiss", "P1-2": "dismiss"}), encoding="utf-8")
            after = self._run_loop(repo, env, "ingest", "--run", run_id)
            self.assertEqual(after["action"], "REVISE_PLAN")
            self.assertEqual([f["id"] for f in after["open_findings"]], ["P1-1"])

            rep = self._run_loop(repo, env, "replay", "--runtime-dir", str(rt), "--summary-only")
            trow = next(t for t in rep["per_task"] if t["run_id"] == run_id)
            # P1-1 must NOT be withdrawn by the out-of-batch votes; P1-1 stays open (p2_council_after or p2_decide_after)
            self.assertIn("P1-1", trow["p2_council_after"] + trow["p2_decide_after"])
            self._run_loop(repo, env, "finish-run", "--run", run_id, "--abort")
        finally:
            tmp.cleanup()

    def test_replay_prompt_marker_trigger_recovery_distinguishes_subbullet_from_anchor_excerpt(self) -> None:
        # Direct unit tests on _council_prompt_has_dispute_evidence (including Verify by / Carried P2 Obligation & Anchor excerpt)
        real_dispute_prompt = (
            "# Cross-Model Adjudication Council\n\n"
            "## Findings to Adjudicate\n"
            "- **P3-1** (`plan`, `important` `contract_conflict`, `design.md:2`): mismatch\n"
            "  - Scenario: breaks caller\n"
            "  - **Verify by**: python3 -c 'import app'\n"
            "  - **Carried P2 Obligation**: split technical plan risk carried from P2\n"
            "  - **Engine-verified dispute evidence**:\n"
            "    - `app.py:1` (sha256 abcdef012345):\n"
            "    > def add(a, b):\n"
            "  - Implementer prose (unverified): matches\n\n"
            "## Output Format\n"
        )
        excerpt_only_prompt = (
            "# Cross-Model Adjudication Council\n\n"
            "## Findings to Adjudicate\n"
            "- **P3-1** (`plan`, `important` `contract_conflict`, `design.md:2`): quotes **Engine-verified dispute evidence**: inline\n"
            "  - Scenario: anchor contains **Engine-verified dispute evidence**: literal\n"
            "  - **Verify by**: python3 -c 'import app'\n"
            "  - Anchor excerpt `scripts/loop.py:3748` (sha256 abcdef012345):\n"
            "    > 3748|         line += \"\\n  - **Engine-verified dispute evidence**:\\n\"\n"
            "    > 3751|         line += f\"\\n  - **Implementer Dispute Evidence**: {_indent_lines(f['dispute_evidence'])}\"\n"
            "- **P3-2** (`plan`, `important` `contract_conflict`, `design.md:5`): sibling\n"
            "  - Scenario: sibling dispute\n"
            "  - **Engine-verified dispute evidence**:\n"
            "    - `app.py:1`:\n\n"
            "## Output Format\n"
        )
        self.assertTrue(loop._council_prompt_has_dispute_evidence(real_dispute_prompt, "P3-1"))
        self.assertFalse(loop._council_prompt_has_dispute_evidence(excerpt_only_prompt, "P3-1"))
        self.assertTrue(loop._council_prompt_has_dispute_evidence(excerpt_only_prompt, "P3-2"))

        # End-to-end replay without persisted council_trigger or council_open_trigger events:
        # Case A (real top-level dispute sub-bullet after Verify by) -> p2_decide_after
        # Case B (Anchor excerpt quoting the literal on a p2_residual split) -> p2_carried_after
        tmp, repo, env = self._setup_repo()
        try:
            rt = repo / ".git" / "dev-loop"
            run_ids: dict[str, str] = {}
            for kind in ("dispute_marker", "excerpt_quote"):
                tdir = repo / ".devloop" / "tasks" / f"hist-{kind}"
                tdir.mkdir(parents=True)
                (tdir / "prd.md").write_text("# PRD\nv1\n```acceptance\npass: true\n```\n", encoding="utf-8")
                (tdir / "design.md").write_text("# Design\nv1\n", encoding="utf-8")
                r1 = self._run_loop(
                    repo, env, "start", "--task-dir", f".devloop/tasks/hist-{kind}",
                    "--risk", "high", "--goal", f"Goal: replay {kind}\nReq: preserve add()",
                    "--owner-thread", f"th-{kind}", "--orchestrator-family", "gemini",
                )
                rid = r1["run_id"]
                run_ids[kind] = rid
                b1 = {j["slot"]: j for j in r1["jobs"]}
                Path(b1["reviewer_1"]["reply_path"]).write_text(
                    _reply([{"severity": "Important", "class": "contract_conflict", "file": "design.md", "line": 2,
                             "evidence_ref": "app.py:1", "summary": "r1", "failure_scenario": "f1", "fix": "x1"}]),
                    encoding="utf-8",
                )
                if "reviewer_2" in b1:
                    Path(b1["reviewer_2"]["reply_path"]).write_text(PASS_REPLY, encoding="utf-8")
                self._run_loop(repo, env, "ingest", "--run", rid)
                (tdir / "design.md").write_text("# Design\nv2\n", encoding="utf-8")
                r2 = self._run_loop(repo, env, "next", "--run", rid)
                b2 = {j["slot"]: j for j in r2["jobs"]}
                Path(b2["reviewer_1"]["reply_path"]).write_text(
                    _reply([{"severity": "Important", "class": "contract_conflict", "file": "design.md", "line": 2,
                             "evidence_ref": "app.py:1", "summary": "r2", "failure_scenario": "f2", "fix": "x2"}],
                           {"P1-1": {"status": "fixed"}}),
                    encoding="utf-8",
                )
                if "reviewer_2" in b2:
                    Path(b2["reviewer_2"]["reply_path"]).write_text(PASS_REPLY, encoding="utf-8")
                c2 = self._run_loop(repo, env, "ingest", "--run", rid)
                for j in c2["jobs"]:
                    Path(j["reply_path"]).write_text(_vote({"P2-1": "uphold"}), encoding="utf-8")
                self._run_loop(repo, env, "ingest", "--run", rid)
                (tdir / "design.md").write_text("# Design\nv3\n", encoding="utf-8")
                r3 = self._run_loop(repo, env, "next", "--run", rid)
                b3 = {j["slot"]: j for j in r3["jobs"]}
                Path(b3["reviewer_1"]["reply_path"]).write_text(
                    _reply([{"severity": "Important", "class": "contract_conflict", "file": "design.md", "line": 2,
                             "evidence_ref": "app.py:1", "summary": "r3", "failure_scenario": "f3", "fix": "x3",
                             "verify_by": "python3 -c 'import app'"}],
                           {"P2-1": {"status": "fixed"}}),
                    encoding="utf-8",
                )
                if "reviewer_2" in b3:
                    Path(b3["reviewer_2"]["reply_path"]).write_text(PASS_REPLY, encoding="utf-8")
                c3 = self._run_loop(repo, env, "ingest", "--run", rid)
                c3_by = {j["slot"]: j for j in c3["jobs"]}
                Path(c3_by["reviewer_1"]["reply_path"]).write_text(_vote({"P3-1": "uphold"}), encoding="utf-8")
                Path(c3_by["reviewer_2"]["reply_path"]).write_text(_vote({"P3-1": "dismiss"}), encoding="utf-8")
                self._run_loop(repo, env, "ingest", "--run", rid)
                self._run_loop(repo, env, "finish-run", "--run", rid, "--abort")
                shutil.rmtree(tdir)

                # Strip persisted council_trigger from state & council_open_trigger from events to simulate archived legacy ledger
                st_p = rt / "runs" / f"{rid}.json"
                st_d = json.loads(st_p.read_text(encoding="utf-8"))
                for fx in st_d["task"]["findings"]:
                    fx.pop("council_trigger", None)
                st_p.write_text(json.dumps(st_d), encoding="utf-8")
                ev_p = rt / "runs" / f"{rid}.events.jsonl"
                kept_ev = [ln for ln in ev_p.read_text(encoding="utf-8").splitlines() if json.loads(ln).get("kind") != "council_open_trigger"]
                ev_p.write_text("\n".join(kept_ev) + "\n", encoding="utf-8")
                for cp in (rt / rid / "t1" / "jobs").glob("*-council-r3-*.prompt.md"):
                    cp.write_text(real_dispute_prompt if kind == "dispute_marker" else excerpt_only_prompt, encoding="utf-8")

            rep = self._run_loop(repo, env, "replay", "--runtime-dir", str(rt), "--summary-only")
            by_run = {t["run_id"]: t for t in rep["per_task"]}
            self.assertEqual(by_run[run_ids["dispute_marker"]]["p2_carried_after"], [])
            self.assertEqual(by_run[run_ids["dispute_marker"]]["p2_stopped_after"], ["P3-1"])
            self.assertEqual(by_run[run_ids["excerpt_quote"]]["p2_carried_after"], ["P3-1"])
            self.assertEqual(by_run[run_ids["excerpt_quote"]]["p2_decide_after"], [])
            self.assertEqual(by_run[run_ids["excerpt_quote"]]["p2_stopped_after"], [])
        finally:
            tmp.cleanup()

    def test_replay_preserves_r2_waived_split_and_reconstructs_archived_peer_shared_budget(self) -> None:
        # Case 1: P2 R2 1v1 split (shared rework budget unspent) -> live halts PLAN_RISK_UNRESOLVED ->
        # human waives and proceeds into P4 -> replay still reports p2_decide_after (never false carry).
        tmp, repo, env = self._setup_repo()
        try:
            rt = repo / ".git" / "dev-loop"
            t1 = repo / ".devloop" / "tasks" / "r2-waive-p4"
            t1.mkdir(parents=True)
            (t1 / "prd.md").write_text("# PRD\nv1\n```acceptance\npass: true\n```\n", encoding="utf-8")
            (t1 / "design.md").write_text("# Design\nv1\n", encoding="utf-8")
            cfg2 = json.loads((SCRIPTS_DIR.parent / "roles.json").read_text(encoding="utf-8"))
            cfg2["review_policy"]["p2_high_risk_reviewers"] = 2
            cfg2_p = Path(tmp.name) / "p2_two.json"
            cfg2_p.write_text(json.dumps(cfg2), encoding="utf-8")
            r1 = self._run_loop(
                repo, env, "start", "--task-dir", ".devloop/tasks/r2-waive-p4", "--config", str(cfg2_p),
                "--risk", "high", "--goal", "Goal: test R2 split auto-revise and archived peer shared budget\nReq: preserve add()",
                "--owner-thread", "th-r2w", "--orchestrator-family", "gemini",
            )
            rid1 = r1["run_id"]
            b1 = {j["slot"]: j for j in r1["jobs"]}
            Path(b1["reviewer_1"]["reply_path"]).write_text(
                _reply([{"severity": "Important", "class": "contract_conflict", "file": "design.md", "line": 2,
                         "evidence_ref": "app.py:1", "summary": "r1", "failure_scenario": "f1", "fix": "x1"}]),
                encoding="utf-8",
            )
            Path(b1["reviewer_2"]["reply_path"]).write_text(PASS_REPLY, encoding="utf-8")
            self._run_loop(repo, env, "ingest", "--run", rid1)
            (t1 / "design.md").write_text("# Design\nv2\n", encoding="utf-8")
            r2 = self._run_loop(repo, env, "next", "--run", rid1)
            b2 = {j["slot"]: j for j in r2["jobs"]}
            Path(b2["reviewer_1"]["reply_path"]).write_text(
                _reply([{"severity": "Important", "class": "contract_conflict", "file": "design.md", "line": 2,
                         "evidence_ref": "app.py:1", "summary": "r2 split", "failure_scenario": "f2", "fix": "x2"}],
                       {"P1-1": {"status": "fixed"}}),
                encoding="utf-8",
            )
            Path(b2["reviewer_2"]["reply_path"]).write_text(PASS_REPLY, encoding="utf-8")
            c2 = self._run_loop(repo, env, "ingest", "--run", rid1)
            c2_by = {j["slot"]: j for j in c2["jobs"]}
            Path(c2_by["reviewer_1"]["reply_path"]).write_text(_vote({"P2-1": "uphold"}), encoding="utf-8")
            Path(c2_by["reviewer_2"]["reply_path"]).write_text(_vote({"P2-1": "dismiss"}), encoding="utf-8")
            # Phase 1: non-irreversible R2 1v1 split auto-grants bounded R3 revision instead of halting PLAN_RISK_UNRESOLVED
            rev_r2 = self._run_loop(repo, env, "ingest", "--run", rid1, expect_rc=0)
            self.assertEqual(rev_r2["action"], "REVISE_PLAN")
            self._run_loop(repo, env, "finish-run", "--run", rid1, "--abort")
            shutil.rmtree(t1)

            # Case 2: Archived multi-slot task where slot A spends shared budget -> R3, while slot B stays at R2
            # delta, files a new contract_conflict, and gets 1v1 split -> live carries B's finding, and replay on
            # an archived summary (without slots/p2_split_rework_used) still carries B's finding!
            t2 = repo / ".devloop" / "tasks" / "peer-shared-budget"
            t2.mkdir(parents=True)
            (t2 / "prd.md").write_text("# PRD\nv1\n```acceptance\npass: true\n```\n", encoding="utf-8")
            (t2 / "design.md").write_text("# Design\nv1\n", encoding="utf-8")
            q1 = self._run_loop(
                repo, env, "start", "--task-dir", ".devloop/tasks/peer-shared-budget", "--config", str(cfg2_p),
                "--risk", "high", "--goal", "Goal: archived two-slot shared budget\nReq: preserve add()",
                "--owner-thread", "th-psb", "--orchestrator-family", "gemini",
            )
            rid2 = q1["run_id"]
            qb1 = {j["slot"]: j for j in q1["jobs"]}
            Path(qb1["reviewer_1"]["reply_path"]).write_text(
                _reply([{"severity": "Important", "class": "contract_conflict", "file": "design.md", "line": 2,
                         "evidence_ref": "app.py:1", "summary": "a-r1", "failure_scenario": "f1", "fix": "x1"}]),
                encoding="utf-8",
            )
            Path(qb1["reviewer_2"]["reply_path"]).write_text(PASS_REPLY, encoding="utf-8")
            self._run_loop(repo, env, "ingest", "--run", rid2)
            (t2 / "design.md").write_text("# Design\nv2\n", encoding="utf-8")
            q2 = self._run_loop(repo, env, "next", "--run", rid2)
            qb2 = {j["slot"]: j for j in q2["jobs"]}
            Path(qb2["reviewer_1"]["reply_path"]).write_text(
                _reply([{"severity": "Important", "class": "contract_conflict", "file": "design.md", "line": 2,
                         "evidence_ref": "app.py:1", "summary": "a-r2", "failure_scenario": "f2", "fix": "x2"}],
                       {"P1-1": {"status": "fixed"}}),
                encoding="utf-8",
            )
            Path(qb2["reviewer_2"]["reply_path"]).write_text(PASS_REPLY, encoding="utf-8")
            qc2 = self._run_loop(repo, env, "ingest", "--run", rid2)
            for j in qc2["jobs"]:
                Path(j["reply_path"]).write_text(_vote({"P2-1": "uphold"}), encoding="utf-8")
            self.assertEqual(self._run_loop(repo, env, "ingest", "--run", rid2)["action"], "REVISE_PLAN")
            # Now A goes to R3 while B runs R2 delta; A fixes P2-1 and B raises P2-2 -> 1v1 split -> live carries!
            (t2 / "design.md").write_text("# Design\nv3\n", encoding="utf-8")
            q3 = self._run_loop(repo, env, "next", "--run", rid2)
            qb3 = {j["slot"]: j for j in q3["jobs"]}
            self.assertIn("-r3-", qb3["reviewer_1"]["job_id"])
            self.assertIn("-r2-", qb3["reviewer_2"]["job_id"])
            Path(qb3["reviewer_1"]["reply_path"]).write_text(_reply(disp={"P2-1": {"status": "fixed"}}), encoding="utf-8")
            Path(qb3["reviewer_2"]["reply_path"]).write_text(
                _reply([{"severity": "Important", "class": "contract_conflict", "file": "design.md", "line": 2,
                         "evidence_ref": "app.py:1", "summary": "b-r2 split", "failure_scenario": "fb", "fix": "xb"}]),
                encoding="utf-8",
            )
            qc3 = self._run_loop(repo, env, "ingest", "--run", rid2)
            qc3_by = {j["slot"]: j for j in qc3["jobs"]}
            Path(qc3_by["reviewer_1"]["reply_path"]).write_text(_vote({"P2-2": "dismiss"}), encoding="utf-8")
            Path(qc3_by["reviewer_2"]["reply_path"]).write_text(_vote({"P2-2": "uphold"}), encoding="utf-8")
            imp2 = self._run_loop(repo, env, "ingest", "--run", rid2)
            self.assertEqual(imp2["action"], "IMPLEMENT")
            self._run_loop(repo, env, "finish-run", "--run", rid2, "--abort")

            # Simulate completed_tasks archive summary (no slots or p2_split_rework_used in persisted state)
            st2_p = rt / "runs" / f"{rid2}.json"
            st2_d = json.loads(st2_p.read_text(encoding="utf-8"))
            st2_d["completed_tasks"] = [{"task_uid": "t1", "task_dir": ".devloop/tasks/peer-shared-budget", "risk": "high"}]
            st2_d["task"] = {"task_uid": "t2", "task_dir": ".devloop/tasks/next-task", "risk": "high", "slots": {}, "findings": []}
            st2_p.write_text(json.dumps(st2_d), encoding="utf-8")

            rep = self._run_loop(repo, env, "replay", "--runtime-dir", str(rt), "--summary-only")
            by_run = {t["run_id"]: t for t in rep["per_task"]}
            self.assertEqual(by_run[rid1]["p2_carried_after"], [])
            self.assertEqual(by_run[rid1]["p2_stopped_after"], ["P2-1"])
            self.assertEqual(by_run[rid2]["p2_carried_after"], ["P2-2"])
            self.assertEqual(by_run[rid2]["p2_decide_after"], [])
        finally:
            tmp.cleanup()

    def test_post_human_rework_still_open_split_carries_to_p4(self) -> None:
        # Non-user_request P2 R2 1v1 split gets human `rework:P2-1` (spends shared budget),
        # remains `still_open` at R3 (needs_decision='plan_residual') -> carries to P4 with council_split=True.
        tmp, repo, env = self._setup_repo()
        try:
            tdir = repo / ".devloop" / "tasks" / "post-rw-split"
            tdir.mkdir(parents=True)
            (tdir / "prd.md").write_text("# PRD\nv1\n```acceptance\npass: true\n```\n", encoding="utf-8")
            (tdir / "design.md").write_text("# Design\nv1\n", encoding="utf-8")
            r1 = self._run_loop(
                repo, env, "start", "--task-dir", ".devloop/tasks/post-rw-split",
                "--risk", "high", "--goal", "Goal: post-rework split carry\nReq: preserve add()",
                "--owner-thread", "th-prs", "--orchestrator-family", "gemini",
            )
            rid = r1["run_id"]
            st_p = repo / ".git" / "dev-loop" / "runs" / f"{rid}.json"
            b1 = {j["slot"]: j for j in r1["jobs"]}
            Path(b1["reviewer_1"]["reply_path"]).write_text(
                _reply([{"severity": "Important", "class": "contract_conflict", "file": "design.md", "line": 2,
                         "evidence_ref": "app.py:1", "summary": "r1", "failure_scenario": "f1", "fix": "x1"}]),
                encoding="utf-8",
            )
            if "reviewer_2" in b1:
                Path(b1["reviewer_2"]["reply_path"]).write_text(PASS_REPLY, encoding="utf-8")
            self._run_loop(repo, env, "ingest", "--run", rid)
            (tdir / "design.md").write_text("# Design\nv2\n", encoding="utf-8")
            r2 = self._run_loop(repo, env, "next", "--run", rid)
            b2 = {j["slot"]: j for j in r2["jobs"]}
            Path(b2["reviewer_1"]["reply_path"]).write_text(
                _reply([{"severity": "Important", "class": "contract_conflict", "file": "design.md", "line": 2,
                         "evidence_ref": "app.py:1", "summary": "r2 split", "failure_scenario": "f2", "fix": "x2"}],
                       {"P1-1": {"status": "fixed"}}),
                encoding="utf-8",
            )
            if "reviewer_2" in b2:
                Path(b2["reviewer_2"]["reply_path"]).write_text(PASS_REPLY, encoding="utf-8")
            c2 = self._run_loop(repo, env, "ingest", "--run", rid)
            c2_by = {j["slot"]: j for j in c2["jobs"]}
            Path(c2_by["reviewer_1"]["reply_path"]).write_text(_vote({"P2-1": "uphold"}), encoding="utf-8")
            Path(c2_by["reviewer_2"]["reply_path"]).write_text(_vote({"P2-1": "dismiss"}), encoding="utf-8")
            rev = self._run_loop(repo, env, "ingest", "--run", rid, expect_rc=0)
            self.assertEqual(rev["action"], "REVISE_PLAN")
            (tdir / "design.md").write_text("# Design\nv3\n", encoding="utf-8")
            r3 = self._run_loop(repo, env, "next", "--run", rid)
            b3 = {j["slot"]: j for j in r3["jobs"]}
            Path(b3["reviewer_1"]["reply_path"]).write_text(
                _reply(disp={"P2-1": {"status": "still_open", "evidence": "still disagrees"}}), encoding="utf-8"
            )
            if "reviewer_2" in b3:
                Path(b3["reviewer_2"]["reply_path"]).write_text(PASS_REPLY, encoding="utf-8")
            imp = self._run_loop(repo, env, "ingest", "--run", rid)
            self.assertEqual(imp["action"], "IMPLEMENT")
            p2 = next(f for f in json.loads(st_p.read_text(encoding="utf-8"))["task"]["findings"] if f["id"] == "P2-1")
            self.assertTrue(p2["carry_to_p4"])
            self.assertTrue(p2["council_split"])
            self._run_loop(repo, env, "finish-run", "--run", rid, "--abort")
        finally:
            tmp.cleanup()

    def test_replay_v4_finding_id_alignment_when_advice_precedes_blocking(self) -> None:
        # Codex F1-1 regression: P2 R2 reply lists an Important test_gap advice item BEFORE an irreversible Blocker.
        # Live assigns PA2-1 to advice and P2-1 to Blocker; unanimous dismiss incl. filer withdraws P2-1 -> IMPLEMENT.
        # Replay must align v4 IDs with live (not shift Blocker to P2-2), both with events.jsonl and degraded without it.
        tmp, repo, env = self._setup_repo()
        try:
            rt = repo / ".git" / "dev-loop"
            tdir = repo / ".devloop" / "tasks" / "advice-before-blocker"
            tdir.mkdir(parents=True)
            (tdir / "prd.md").write_text("# PRD\nv1\n```acceptance\npass: true\n```\n", encoding="utf-8")
            (tdir / "design.md").write_text("# Design\nv1\n", encoding="utf-8")
            r1 = self._run_loop(
                repo, env, "start", "--task-dir", ".devloop/tasks/advice-before-blocker",
                "--risk", "high", "--goal", "Goal: align replay v4 finding IDs\nReq: preserve add()",
                "--owner-thread", "th-idalign", "--orchestrator-family", "gemini",
            )
            rid = r1["run_id"]
            b1 = {j["slot"]: j for j in r1["jobs"]}
            Path(b1["reviewer_1"]["reply_path"]).write_text(
                _reply([{"severity": "Important", "class": "contract_conflict", "file": "design.md", "line": 2,
                         "evidence_ref": "app.py:1", "summary": "r1", "failure_scenario": "f1", "fix": "x1"}]),
                encoding="utf-8",
            )
            if "reviewer_2" in b1:
                Path(b1["reviewer_2"]["reply_path"]).write_text(PASS_REPLY, encoding="utf-8")
            self._run_loop(repo, env, "ingest", "--run", rid)

            (tdir / "design.md").write_text("# Design\nv2\n", encoding="utf-8")
            r2 = self._run_loop(repo, env, "next", "--run", rid)
            b2 = {j["slot"]: j for j in r2["jobs"]}
            # Important test_gap (advice -> PA2-1) precedes irreversible Blocker (blocking -> P2-1)
            Path(b2["reviewer_1"]["reply_path"]).write_text(
                _reply([
                    {"severity": "Important", "class": "test_gap", "file": "design.md", "line": 2,
                     "evidence_ref": "app.py:1", "summary": "non-blocking advice first",
                     "failure_scenario": "extra test idea", "fix": "add test"},
                    {"severity": "Blocker", "class": "irreversible", "file": "design.md", "line": 2,
                     "evidence_ref": "app.py:1", "summary": "real blocker second",
                     "failure_scenario": "hard delete", "fix": "keep rows"},
                ], {"P1-1": {"status": "fixed"}}),
                encoding="utf-8",
            )
            if "reviewer_2" in b2:
                Path(b2["reviewer_2"]["reply_path"]).write_text(PASS_REPLY, encoding="utf-8")
            c2 = self._run_loop(repo, env, "ingest", "--run", rid)
            self.assertEqual(c2["mode"], "council")
            self.assertEqual(c2["jobs"][0]["required_ids"], ["P2-1"])
            for j in c2["jobs"]:
                Path(j["reply_path"]).write_text(_vote({"P2-1": "dismiss"}), encoding="utf-8")
            imp = self._run_loop(repo, env, "ingest", "--run", rid)
            self.assertEqual(imp["action"], "IMPLEMENT")
            self._run_loop(repo, env, "finish-run", "--run", rid, "--abort")

            # 1) Replay with full ledger (events.jsonl present)
            rep = self._run_loop(repo, env, "replay", "--runtime-dir", str(rt), "--summary-only")
            trow = next(t for t in rep["per_task"] if t["run_id"] == rid)
            self.assertFalse(trow["p2_halt_after"])
            self.assertEqual(trow["p2_decide_after"], [])

            # 2) Replay even without events.jsonl and archived tstate (pure v4_nums fallback)
            (rt / "runs" / f"{rid}.events.jsonl").unlink()
            st_p = rt / "runs" / f"{rid}.json"
            st_d = json.loads(st_p.read_text(encoding="utf-8"))
            st_d["completed_tasks"] = [{"task_uid": "t1", "task_dir": ".devloop/tasks/advice-before-blocker", "risk": "high"}]
            st_d["task"] = {"task_uid": "t2", "task_dir": ".devloop/tasks/other", "risk": "high", "slots": {}, "findings": []}
            st_p.write_text(json.dumps(st_d), encoding="utf-8")
            rep2 = self._run_loop(repo, env, "replay", "--runtime-dir", str(rt), "--summary-only")
            trow2 = next(t for t in rep2["per_task"] if t["run_id"] == rid)
            self.assertFalse(trow2["p2_halt_after"])
            self.assertEqual(trow2["p2_decide_after"], [])
        finally:
            tmp.cleanup()

    def test_replay_v3_pop_preserves_unclosed_advice_and_phased_strict_match_prevents_stealing(self) -> None:
        # F2-1 + F2-2 regressions:
        # 1) P2 R1 lists Important test_gap (v3 P1-1) before irreversible Blocker (v3 P1-2, live v4 P1-1).
        #    When R2 marks live P1-1 fixed, v3_open must keep P1-1 (test_gap) open -> p2_open_before == ["P1-1"].
        # 2) In the same R2 reply on design.md, item 0 cites an unchanged line (live outside_r2_delta advice,
        #    summary "far unchanged note") and item 1 cites the changed line (live P2-1, summary "changed line conflict").
        #    Phased strict-before-loose matching must assign live P2-1 to item 1, NOT let item 0 steal P2-1.
        tmp, repo, env = self._setup_repo()
        try:
            rt = repo / ".git" / "dev-loop"
            tdir = repo / ".devloop" / "tasks" / "f2-replay-align"
            tdir.mkdir(parents=True)
            (tdir / "prd.md").write_text("# PRD\nv1\n```acceptance\npass: true\n```\n", encoding="utf-8")
            (tdir / "design.md").write_text(
                "\n".join(f"line {i}" for i in range(1, 21)) + "\n", encoding="utf-8"
            )
            r1 = self._run_loop(
                repo, env, "start", "--task-dir", ".devloop/tasks/f2-replay-align",
                "--risk", "high", "--goal", "Goal: verify F2-1 and F2-2 replay invariants\nReq: preserve add()",
                "--owner-thread", "th-f2", "--orchestrator-family", "gemini",
            )
            rid = r1["run_id"]
            b1 = {j["slot"]: j for j in r1["jobs"]}
            Path(b1["reviewer_1"]["reply_path"]).write_text(
                _reply([
                    {"severity": "Important", "class": "test_gap", "file": "design.md", "line": 2,
                     "evidence_ref": "app.py:1", "summary": "r1 advice A", "failure_scenario": "extra test", "fix": "test"},
                    {"severity": "Blocker", "class": "irreversible", "file": "design.md", "line": 18,
                     "evidence_ref": "app.py:1", "summary": "r1 blocker B", "failure_scenario": "drops data", "fix": "guard"},
                ]),
                encoding="utf-8",
            )
            if "reviewer_2" in b1:
                Path(b1["reviewer_2"]["reply_path"]).write_text(PASS_REPLY, encoding="utf-8")
            self._run_loop(repo, env, "ingest", "--run", rid)

            # Edit only line 18 (far from line 2) so item 0 at line 2 is outside_r2_delta in live ingest while item 1 at line 18 becomes P2-1.
            lines = (tdir / "design.md").read_text(encoding="utf-8").splitlines()
            lines[17] = "line 18 revised"
            (tdir / "design.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
            r2 = self._run_loop(repo, env, "next", "--run", rid)
            b2 = {j["slot"]: j for j in r2["jobs"]}
            Path(b2["reviewer_1"]["reply_path"]).write_text(
                _reply([
                    {"severity": "Important", "class": "contract_conflict", "file": "design.md", "line": 2,
                     "evidence_ref": "app.py:1", "summary": "far unchanged note", "failure_scenario": "old line", "fix": "x0"},
                    {"severity": "Important", "class": "contract_conflict", "file": "design.md", "line": 18,
                     "evidence_ref": "app.py:1", "summary": "changed line conflict", "failure_scenario": "new line", "fix": "x1"},
                ], {"P1-1": {"status": "fixed", "evidence": "guarded"}}),
                encoding="utf-8",
            )
            if "reviewer_2" in b2:
                Path(b2["reviewer_2"]["reply_path"]).write_text(PASS_REPLY, encoding="utf-8")
            c2 = self._run_loop(repo, env, "ingest", "--run", rid)
            self.assertEqual(c2["mode"], "council")
            self.assertEqual(c2["jobs"][0]["required_ids"], ["P2-1"])
            for j in c2["jobs"]:
                Path(j["reply_path"]).write_text(_vote({"P2-1": "dismiss"}), encoding="utf-8")
            imp = self._run_loop(repo, env, "ingest", "--run", rid)
            self.assertEqual(imp["action"], "IMPLEMENT")
            self._run_loop(repo, env, "finish-run", "--run", rid, "--abort")

            rep = self._run_loop(repo, env, "replay", "--runtime-dir", str(rt))
            trow = next(t for t in rep["per_task"] if t["run_id"] == rid)
            # F2-1: closing live P1-1 must NOT also delete v3 P1-1 (r1 advice A); p2_open_before keeps P1-1!
            self.assertIn("P1-1", trow["p2_open_before"])
            self.assertTrue(trow["p2_halt_before"])
            # F2-2: phased strict match binds live P2-1 strictly to "changed line conflict", NOT "far unchanged note"
            r2_rows = [r for r in rep["findings"] if r["mode"] == "plan" and r["round"] == 2]
            by_summary = {r["summary"]: r["id"] for r in r2_rows}
            self.assertEqual(by_summary["changed line conflict"], "P2-1")
            self.assertNotEqual(by_summary["far unchanged note"], "P2-1")
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
