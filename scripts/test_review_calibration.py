#!/usr/bin/env python3
"""Acceptance & regression suite for reviewer calibration and targeted council convergence."""

from __future__ import annotations

import datetime as dt
import importlib
import inspect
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


class TestReviewCalibration(unittest.TestCase):
    def _setup_repo(self) -> tuple[tempfile.TemporaryDirectory, Path, dict[str, str]]:
        tmp = tempfile.TemporaryDirectory(prefix="devloop-cal-")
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
        _git(repo, "checkout", "-b", "feat/cal")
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

    def test_prompt_calibration_and_council_taste_injection(self) -> None:
        taste_text = (PROMPTS_DIR / "taste.md").read_text(encoding="utf-8")
        review_text = (PROMPTS_DIR / "review.md").read_text(encoding="utf-8")
        plan_text = (PROMPTS_DIR / "plan-review.md").read_text(encoding="utf-8")
        council_text = (PROMPTS_DIR / "council.md").read_text(encoding="utf-8")

        # 1. taste.md retains header and adds proportionality (with trust-boundary exemption) & no defense-on-defense
        self.assertIn("gpt-with-taste", taste_text)
        self.assertRegex(taste_text.lower(), r"proportion|pathological|contrived")
        self.assertRegex(taste_text.lower(), r"trust[- ]boundar")
        self.assertRegex(taste_text.lower(), r"defense-on-defense|newly added guard")

        # 2. review.md cleans leaked package script harness line and switches JSON default example away from Blocker
        self.assertNotIn("For package script harness changes", review_text)
        self.assertIn('"severity": "Important"', review_text)
        self.assertNotIn('"severity": "Blocker"', review_text)
        self.assertRegex(review_text.lower(), r"never.*round|funnel|inflate")

        # 3. plan-review.md constrains irreversible to realistic operation / threat model
        self.assertRegex(plan_text.lower(), r"irreversible[^\n]*realistic")

        # 4. council.md includes {{taste_block}} before Frozen Task and updates independent re-evaluation framing
        self.assertIn("{{taste_block}}", council_text)
        self.assertLess(council_text.index("{{taste_block}}"), council_text.index("## Frozen Task"))
        self.assertRegex(council_text.lower(), r"earlier round|possibly you|prior conviction")

        # 5. All three templates place a concise calibration anchor right before ## Output Format
        for name, txt in (("review.md", review_text), ("plan-review.md", plan_text), ("council.md", council_text)):
            before_out = txt.split("## Output Format", 1)[0]
            tail_window = before_out[-350:].lower()
            self.assertRegex(
                tail_window,
                r"final (?:severity|judgment) check|severity follows real impact|disproportionate",
                msg=f"{name} missing tail calibration anchor immediately before ## Output Format",
            )

        # 6. End-to-end rendered council prompts inject taste ONLY for GPT, not Claude, with no unexpanded placeholders
        tmp, repo, env = self._setup_repo()
        try:
            tdir = repo / ".devloop" / "tasks" / "cal-prompt"
            tdir.mkdir(parents=True)
            (tdir / "prd.md").write_text("# PRD\nReq: add(a, b)\n```acceptance\npass: true\n```\n", encoding="utf-8")
            (tdir / "design.md").write_text("# Design\nImplement add.\n", encoding="utf-8")
            cfg2 = json.loads((SCRIPTS_DIR.parent / "roles.json").read_text(encoding="utf-8"))
            cfg2["review_policy"]["p2_high_risk_reviewers"] = 2
            cfg2_p = Path(tmp.name) / "p2_two_roles.json"
            cfg2_p.write_text(json.dumps(cfg2), encoding="utf-8")
            st = self._run_loop(
                repo, env, "start", "--task-dir", ".devloop/tasks/cal-prompt", "--config", str(cfg2_p),
                "--risk", "high", "--goal", "Goal: Verify council prompt rendering\nReq: keep add()",
                "--owner-thread", "th-p", "--orchestrator-family", "gemini",
            )
            run_id = st["run_id"]
            by_slot = {j["slot"]: j for j in st["jobs"]}
            p_gpt = Path(by_slot["reviewer_1"]["prompt_path"]).read_text(encoding="utf-8")
            p_cld = Path(by_slot["reviewer_2"]["prompt_path"]).read_text(encoding="utf-8")
            self.assertIn("gpt-with-taste", p_gpt)
            self.assertNotIn("gpt-with-taste", p_cld)
            self.assertNotRegex(p_gpt, r"\{\{[a-z0-9_]+\}\}")
            self.assertNotRegex(p_cld, r"\{\{[a-z0-9_]+\}\}")

            Path(by_slot["reviewer_1"]["reply_path"]).write_text(
                _reply([{"severity": "Important", "class": "contract_conflict", "file": "design.md", "line": 2,
                         "evidence_ref": "app.py:1", "summary": "sig", "failure_scenario": "breaks", "fix": "align"}]),
                encoding="utf-8",
            )
            Path(by_slot["reviewer_2"]["reply_path"]).write_text(PASS_REPLY, encoding="utf-8")
            self._run_loop(repo, env, "ingest", "--run", run_id)
            c = self._run_loop(
                repo, env, "dispute", "--run", run_id, "--id", "P1-1",
                "--evidence", "matches app.py", "--cite", "app.py:1",
            )
            c_by_slot = {j["slot"]: j for j in c["jobs"]}
            cgpt = Path(c_by_slot["reviewer_1"]["prompt_path"]).read_text(encoding="utf-8")
            ccld = Path(c_by_slot["reviewer_2"]["prompt_path"]).read_text(encoding="utf-8")
            self.assertIn("gpt-with-taste", cgpt)
            self.assertNotIn("gpt-with-taste", ccld)
            self.assertNotRegex(cgpt, r"\{\{[a-z0-9_]+\}\}")
            self.assertNotRegex(ccld, r"\{\{[a-z0-9_]+\}\}")
            self._run_loop(repo, env, "finish-run", "--run", run_id, "--abort")
        finally:
            tmp.cleanup()

    def test_council_filer_retraction_clears_blocker_only_when_unanimous_with_quorum(self) -> None:
        # Pure policy checks
        self.assertIn("filer_retracted", inspect.signature(policy.council_decide).parameters)
        self.assertEqual(
            policy.council_decide("blocker", "irreversible", ["dismiss", "dismiss"], "plan", filer_retracted=True),
            "withdrawn",
        )
        self.assertEqual(
            policy.council_decide("blocker", "irreversible", ["dismiss", "dismiss"], "plan", filer_retracted=False),
            "blocking",
        )
        self.assertEqual(
            policy.council_decide("blocker", "irreversible", ["dismiss"], "plan", filer_retracted=True),
            "blocking",
        )
        self.assertEqual(
            policy.council_decide("blocker", "irreversible", ["uphold", "dismiss"], "plan", filer_retracted=True),
            "blocking",
        )
        # Default keyword value preserves legacy behavior
        self.assertEqual(policy.council_decide("blocker", "irreversible", ["dismiss", "dismiss"], "plan"), "blocking")

        # End-to-end: filer + peer unanimously dismiss a P2 Blocker/irreversible -> withdrawn -> IMPLEMENT
        tmp, repo, env = self._setup_repo()
        try:
            tdir = repo / ".devloop" / "tasks" / "c2-retract"
            tdir.mkdir(parents=True)
            (tdir / "prd.md").write_text("# PRD\nHard delete requested.\n```acceptance\npass: true\n```\n", encoding="utf-8")
            (tdir / "design.md").write_text("# Design\nCascade hard delete per PRD.\n", encoding="utf-8")
            r1 = self._run_loop(
                repo, env, "start", "--task-dir", ".devloop/tasks/c2-retract",
                "--risk", "high", "--goal", "Goal: Hard delete per PRD\nReq: cascade delete",
                "--owner-thread", "th-c2", "--orchestrator-family", "gemini",
            )
            run_id = r1["run_id"]
            st_path = repo / ".git" / "dev-loop" / "runs" / f"{run_id}.json"
            self.assertGreaterEqual(int(json.loads(st_path.read_text(encoding="utf-8"))["task"].get("council_rev") or 0), 1)
            by1 = {j["slot"]: j for j in r1["jobs"]}
            Path(by1["reviewer_1"]["reply_path"]).write_text(
                _reply([{"severity": "Blocker", "class": "irreversible", "file": "design.md", "line": 2,
                         "evidence_ref": "app.py:1", "summary": "hard delete drops rows",
                         "failure_scenario": "deletes history", "fix": "soft delete"}]),
                encoding="utf-8",
            )
            if "reviewer_2" in by1:
                Path(by1["reviewer_2"]["reply_path"]).write_text(PASS_REPLY, encoding="utf-8")
            self.assertEqual(self._run_loop(repo, env, "ingest", "--run", run_id)["action"], "REVISE_PLAN")

            (tdir / "design.md").write_text("# Design\nCascade hard delete per PRD v2.\n", encoding="utf-8")
            r2 = self._run_loop(repo, env, "next", "--run", run_id)
            by2 = {j["slot"]: j for j in r2["jobs"]}
            Path(by2["reviewer_1"]["reply_path"]).write_text(
                _reply(disp={"P1-1": {"status": "still_open", "evidence": "still hard deletes"}}), encoding="utf-8"
            )
            if "reviewer_2" in by2:
                Path(by2["reviewer_2"]["reply_path"]).write_text(PASS_REPLY, encoding="utf-8")
            c2 = self._run_loop(repo, env, "ingest", "--run", run_id)
            self.assertEqual(c2["mode"], "council")
            for j in c2["jobs"]:
                Path(j["reply_path"]).write_text(_vote({"P1-1": "dismiss"}), encoding="utf-8")
            after = self._run_loop(repo, env, "ingest", "--run", run_id)
            self.assertEqual(after["action"], "IMPLEMENT")
            st = json.loads(st_path.read_text(encoding="utf-8"))
            self.assertEqual(st["task"]["findings"][0]["status"], "withdrawn")
            self._run_loop(repo, env, "finish-run", "--run", run_id, "--abort")
            shutil.rmtree(tdir)

            # Legacy in-flight task (council_rev=0) keeps old blocking behavior on Blocker unanimous dismiss
            tdir2 = repo / ".devloop" / "tasks" / "c2-legacy"
            tdir2.mkdir(parents=True)
            (tdir2 / "prd.md").write_text("# PRD\nv1\n```acceptance\npass: true\n```\n", encoding="utf-8")
            (tdir2 / "design.md").write_text("# Design\nDrop table.\n", encoding="utf-8")
            lr1 = self._run_loop(
                repo, env, "start", "--task-dir", ".devloop/tasks/c2-legacy",
                "--risk", "high", "--goal", "Goal: legacy compat\nReq: preserve in-flight",
                "--owner-thread", "th-c2l", "--orchestrator-family", "gemini",
            )
            lrun = lr1["run_id"]
            lp = repo / ".git" / "dev-loop" / "runs" / f"{lrun}.json"
            ld = json.loads(lp.read_text(encoding="utf-8"))
            ld["task"]["council_rev"] = 0
            lp.write_text(json.dumps(ld), encoding="utf-8")
            lby1 = {j["slot"]: j for j in lr1["jobs"]}
            Path(lby1["reviewer_1"]["reply_path"]).write_text(
                _reply([{"severity": "Blocker", "class": "irreversible", "file": "design.md", "line": 2,
                         "evidence_ref": "app.py:1", "summary": "drop", "failure_scenario": "loss", "fix": "keep"}]),
                encoding="utf-8",
            )
            if "reviewer_2" in lby1:
                Path(lby1["reviewer_2"]["reply_path"]).write_text(PASS_REPLY, encoding="utf-8")
            self._run_loop(repo, env, "ingest", "--run", lrun)
            (tdir2 / "design.md").write_text("# Design\nDrop table v2.\n", encoding="utf-8")
            lr2 = self._run_loop(repo, env, "next", "--run", lrun)
            lby2 = {j["slot"]: j for j in lr2["jobs"]}
            Path(lby2["reviewer_1"]["reply_path"]).write_text(_reply(disp={"P1-1": {"status": "still_open"}}), encoding="utf-8")
            if "reviewer_2" in lby2:
                Path(lby2["reviewer_2"]["reply_path"]).write_text(PASS_REPLY, encoding="utf-8")
            lc = self._run_loop(repo, env, "ingest", "--run", lrun)
            for j in lc["jobs"]:
                Path(j["reply_path"]).write_text(_vote({"P1-1": "dismiss"}), encoding="utf-8")
            # Legacy council_rev=0 does not allow filer retraction -> irreversible Blocker keeps PLAN_RISK_UNRESOLVED hard stop.
            lnd = self._run_loop(repo, env, "ingest", "--run", lrun, expect_rc=20)
            self.assertEqual((lnd["action"], lnd["gate"]), ("NEEDS_DECISION", "PLAN_RISK_UNRESOLVED"))
            self.assertEqual(json.loads(lp.read_text(encoding="utf-8"))["task"]["findings"][0]["status"], "open")
            self._run_loop(repo, env, "finish-run", "--run", lrun, "--abort")
        finally:
            tmp.cleanup()

    def test_p2_post_cap_split_contract_conflict_carries_to_p4_preserving_split_guard(self) -> None:
        # Pure policy matrix
        split_f = {
            "id": "P3-1", "mode": "plan", "status": "open", "severity": "important",
            "class": "contract_conflict", "file": ".devloop/tasks/t/design.md", "evidence_ref": "app.py:1",
            "council_ran": True, "council_trigger": "p2_residual", "council_split": True,
            "needs_decision": "council_split",
            "council_votes": {"reviewer_1": {"vote": "uphold"}, "reviewer_2": {"vote": "dismiss"}},
        }
        self.assertFalse(policy.p2_can_carry_to_p4(split_f, task_dir=".devloop/tasks/t")[0])
        self.assertIn("allow_split_carry", inspect.signature(policy.p2_can_carry_to_p4).parameters)
        self.assertEqual(
            policy.p2_can_carry_to_p4(split_f, task_dir=".devloop/tasks/t", allow_split_carry=True),
            (True, "split_technical_obligation"),
        )
        # Disallowed variants even with allow_split_carry=True
        for bad_patch in (
            {"severity": "blocker"},
            {"class": "irreversible"},
            {"class": "untestable_acceptance"},
            {"class": "correctness"},
            {"evidence_ref": "user_request:1"},
            {"council_trigger": "dispute"},
            {"council_votes": {"reviewer_1": {"vote": "uphold"}}},
        ):
            self.assertFalse(
                policy.p2_can_carry_to_p4({**split_f, **bad_patch}, task_dir=".devloop/tasks/t", allow_split_carry=True)[0],
                msg=f"should reject {bad_patch}",
            )
        self.assertFalse(
            policy.p2_can_carry_to_p4(split_f, task_dir=".devloop/tasks/t", split_recommended=True, allow_split_carry=True)[0]
        )

        # End-to-end: P2 R3 p2_residual 1v1 split contract_conflict carries to P4 with council_split=True preserved
        tmp, repo, env = self._setup_repo()
        try:
            tdir = repo / ".devloop" / "tasks" / "c1-split-carry"
            tdir.mkdir(parents=True)
            (tdir / "prd.md").write_text("# PRD\nReq: add(a, b)\n```acceptance\npass: true\n```\n", encoding="utf-8")
            (tdir / "design.md").write_text("# Design\nv1\n", encoding="utf-8")
            r1 = self._run_loop(
                repo, env, "start", "--task-dir", ".devloop/tasks/c1-split-carry",
                "--risk", "high", "--goal", "Goal: test C1 split carry\nReq: preserve add()",
                "--owner-thread", "th-c1", "--orchestrator-family", "gemini",
            )
            run_id = r1["run_id"]
            st_path = repo / ".git" / "dev-loop" / "runs" / f"{run_id}.json"
            by1 = {j["slot"]: j for j in r1["jobs"]}
            Path(by1["reviewer_1"]["reply_path"]).write_text(
                _reply([{"severity": "Important", "class": "contract_conflict", "file": "design.md", "line": 2,
                         "evidence_ref": "app.py:1", "summary": "r1 mismatch", "failure_scenario": "f1", "fix": "fix1"}]),
                encoding="utf-8",
            )
            if "reviewer_2" in by1:
                Path(by1["reviewer_2"]["reply_path"]).write_text(PASS_REPLY, encoding="utf-8")
            self.assertEqual(self._run_loop(repo, env, "ingest", "--run", run_id)["action"], "REVISE_PLAN")

            # R2 fixes P1-1, raises P2-1 -> council unanimously upholds -> grants bounded R3 revision (p2_split_rework_used=1)
            (tdir / "design.md").write_text("# Design\nv2\n", encoding="utf-8")
            r2 = self._run_loop(repo, env, "next", "--run", run_id)
            by2 = {j["slot"]: j for j in r2["jobs"]}
            Path(by2["reviewer_1"]["reply_path"]).write_text(
                _reply(
                    [{"severity": "Important", "class": "contract_conflict", "file": "design.md", "line": 2,
                      "evidence_ref": "app.py:1", "summary": "r2 mismatch", "failure_scenario": "f2", "fix": "fix2"}],
                    {"P1-1": {"status": "fixed", "evidence": "updated"}},
                ),
                encoding="utf-8",
            )
            if "reviewer_2" in by2:
                Path(by2["reviewer_2"]["reply_path"]).write_text(PASS_REPLY, encoding="utf-8")
            c2 = self._run_loop(repo, env, "ingest", "--run", run_id)
            self.assertEqual(c2["mode"], "council")
            for j in c2["jobs"]:
                Path(j["reply_path"]).write_text(_vote({"P2-1": "uphold"}), encoding="utf-8")
            self.assertEqual(self._run_loop(repo, env, "ingest", "--run", run_id)["action"], "REVISE_PLAN")

            # R3 fixes P2-1, raises P3-1 -> council votes 1v1 split (uphold + dismiss) -> carries into IMPLEMENT!
            (tdir / "design.md").write_text("# Design\nv3\n", encoding="utf-8")
            r3 = self._run_loop(repo, env, "next", "--run", run_id)
            by3 = {j["slot"]: j for j in r3["jobs"]}
            Path(by3["reviewer_1"]["reply_path"]).write_text(
                _reply(
                    [{"severity": "Important", "class": "contract_conflict", "file": "design.md", "line": 2,
                      "evidence_ref": "app.py:1", "summary": "r3 edge mismatch", "failure_scenario": "f3", "fix": "verify in code"}],
                    {"P2-1": {"status": "fixed", "evidence": "updated"}},
                ),
                encoding="utf-8",
            )
            if "reviewer_2" in by3:
                Path(by3["reviewer_2"]["reply_path"]).write_text(PASS_REPLY, encoding="utf-8")
            c3 = self._run_loop(repo, env, "ingest", "--run", run_id)
            self.assertEqual(c3["mode"], "council")
            c3_by = {j["slot"]: j for j in c3["jobs"]}
            Path(c3_by["reviewer_1"]["reply_path"]).write_text(_vote({"P3-1": "uphold"}), encoding="utf-8")
            Path(c3_by["reviewer_2"]["reply_path"]).write_text(_vote({"P3-1": "dismiss"}), encoding="utf-8")
            imp = self._run_loop(repo, env, "ingest", "--run", run_id)
            self.assertEqual(imp["action"], "IMPLEMENT")

            st = json.loads(st_path.read_text(encoding="utf-8"))
            p3 = next(f for f in st["task"]["findings"] if f["id"] == "P3-1")
            self.assertTrue(p3["carry_to_p4"])
            self.assertTrue(p3["council_split"])
            self.assertIsNone(p3.get("needs_decision"))
            self.assertIn("P3-1", st["task"]["p2_credential"]["carried_obligations"])

            # P4 verifies P3-1 against real candidate code; if left still_open through R3 cap, it MUST halt (never silent stop/auto-round)
            for rnd in range(1, 4):
                (repo / "app.py").write_text(f"def add(a, b):\n    return a + b + {rnd - 1}\n", encoding="utf-8")
                sn = self._run_loop(repo, env, "snapshot", "--run", run_id, "--actor-family", "gemini")
                sby = {j["slot"]: j for j in sn["jobs"]}
                if rnd == 1:
                    self.assertIn("P3-1", sby["reviewer_1"]["required_ids"])
                    self.assertIn("Carried P2 Obligation", Path(sby["reviewer_1"]["prompt_path"]).read_text(encoding="utf-8"))
                Path(sby["reviewer_1"]["reply_path"]).write_text(
                    _reply(disp={"P3-1": {"status": "still_open", "evidence": "not yet handled"}}), encoding="utf-8"
                )
                if "reviewer_2" in sby:
                    Path(sby["reviewer_2"]["reply_path"]).write_text(PASS_REPLY, encoding="utf-8")
                ing = self._run_loop(repo, env, "ingest", "--run", run_id, expect_rc=0)
                if rnd == 3:
                    self.assertEqual(ing["action"], "STOPPED_WITH_EVIDENCE")
                    self.assertEqual(int(json.loads(st_path.read_text(encoding="utf-8"))["task"].get("auto_rounds") or 0), 0)
            self._run_loop(repo, env, "finish-run", "--run", run_id, "--abort")
        finally:
            tmp.cleanup()

    def test_replay_parity_for_filer_retraction_and_split_carry(self) -> None:
        tmp, repo, env = self._setup_repo()
        try:
            rt = repo / ".git" / "dev-loop"

            # Task 1: Blocker/irreversible unanimously dismissed including filer -> replay reports no P2 halt
            t1 = repo / ".devloop" / "tasks" / "rep-c2"
            t1.mkdir(parents=True)
            (t1 / "prd.md").write_text("# PRD\nv1\n```acceptance\npass: true\n```\n", encoding="utf-8")
            (t1 / "design.md").write_text("# Design\nHard delete.\n", encoding="utf-8")
            r1 = self._run_loop(
                repo, env, "start", "--task-dir", ".devloop/tasks/rep-c2",
                "--risk", "high", "--goal", "Goal: replay C2\nReq: cascade delete",
                "--owner-thread", "th-rc2", "--orchestrator-family", "gemini",
            )
            run1 = r1["run_id"]
            b1 = {j["slot"]: j for j in r1["jobs"]}
            Path(b1["reviewer_1"]["reply_path"]).write_text(
                _reply([{"severity": "Blocker", "class": "irreversible", "file": "design.md", "line": 2,
                         "evidence_ref": "app.py:1", "summary": "hard delete", "failure_scenario": "deletes", "fix": "soft"}]),
                encoding="utf-8",
            )
            if "reviewer_2" in b1:
                Path(b1["reviewer_2"]["reply_path"]).write_text(PASS_REPLY, encoding="utf-8")
            self._run_loop(repo, env, "ingest", "--run", run1)
            (t1 / "design.md").write_text("# Design\nHard delete v2.\n", encoding="utf-8")
            r1b = self._run_loop(repo, env, "next", "--run", run1)
            b1b = {j["slot"]: j for j in r1b["jobs"]}
            Path(b1b["reviewer_1"]["reply_path"]).write_text(_reply(disp={"P1-1": {"status": "still_open"}}), encoding="utf-8")
            if "reviewer_2" in b1b:
                Path(b1b["reviewer_2"]["reply_path"]).write_text(PASS_REPLY, encoding="utf-8")
            c1 = self._run_loop(repo, env, "ingest", "--run", run1)
            for j in c1["jobs"]:
                Path(j["reply_path"]).write_text(_vote({"P1-1": "dismiss"}), encoding="utf-8")
            self._run_loop(repo, env, "ingest", "--run", run1)
            self._run_loop(repo, env, "finish-run", "--run", run1, "--abort")
            shutil.rmtree(t1)

            # Task 2: P2 R3 p2_residual 1v1 split contract_conflict -> replay carries P3-1
            t2 = repo / ".devloop" / "tasks" / "rep-c1"
            t2.mkdir(parents=True)
            (t2 / "prd.md").write_text("# PRD\nv1\n```acceptance\npass: true\n```\n", encoding="utf-8")
            (t2 / "design.md").write_text("# Design\nv1\n", encoding="utf-8")
            r2 = self._run_loop(
                repo, env, "start", "--task-dir", ".devloop/tasks/rep-c1",
                "--risk", "high", "--goal", "Goal: replay C1\nReq: preserve add()",
                "--owner-thread", "th-rc1", "--orchestrator-family", "gemini",
            )
            run2 = r2["run_id"]
            b2 = {j["slot"]: j for j in r2["jobs"]}
            Path(b2["reviewer_1"]["reply_path"]).write_text(
                _reply([{"severity": "Important", "class": "contract_conflict", "file": "design.md", "line": 2,
                         "evidence_ref": "app.py:1", "summary": "r1", "failure_scenario": "f1", "fix": "x1"}]),
                encoding="utf-8",
            )
            if "reviewer_2" in b2:
                Path(b2["reviewer_2"]["reply_path"]).write_text(PASS_REPLY, encoding="utf-8")
            self._run_loop(repo, env, "ingest", "--run", run2)
            (t2 / "design.md").write_text("# Design\nv2\n", encoding="utf-8")
            r2b = self._run_loop(repo, env, "next", "--run", run2)
            b2b = {j["slot"]: j for j in r2b["jobs"]}
            Path(b2b["reviewer_1"]["reply_path"]).write_text(
                _reply([{"severity": "Important", "class": "contract_conflict", "file": "design.md", "line": 2,
                         "evidence_ref": "app.py:1", "summary": "r2", "failure_scenario": "f2", "fix": "x2"}],
                       {"P1-1": {"status": "fixed"}}),
                encoding="utf-8",
            )
            if "reviewer_2" in b2b:
                Path(b2b["reviewer_2"]["reply_path"]).write_text(PASS_REPLY, encoding="utf-8")
            c2a = self._run_loop(repo, env, "ingest", "--run", run2)
            for j in c2a["jobs"]:
                Path(j["reply_path"]).write_text(_vote({"P2-1": "uphold"}), encoding="utf-8")
            self._run_loop(repo, env, "ingest", "--run", run2)
            (t2 / "design.md").write_text("# Design\nv3\n", encoding="utf-8")
            r2c = self._run_loop(repo, env, "next", "--run", run2)
            b2c = {j["slot"]: j for j in r2c["jobs"]}
            Path(b2c["reviewer_1"]["reply_path"]).write_text(
                _reply([{"severity": "Important", "class": "contract_conflict", "file": "design.md", "line": 2,
                         "evidence_ref": "app.py:1", "summary": "r3", "failure_scenario": "f3", "fix": "x3"}],
                       {"P2-1": {"status": "fixed"}}),
                encoding="utf-8",
            )
            if "reviewer_2" in b2c:
                Path(b2c["reviewer_2"]["reply_path"]).write_text(PASS_REPLY, encoding="utf-8")
            c2b = self._run_loop(repo, env, "ingest", "--run", run2)
            c2b_by = {j["slot"]: j for j in c2b["jobs"]}
            Path(c2b_by["reviewer_1"]["reply_path"]).write_text(_vote({"P3-1": "uphold"}), encoding="utf-8")
            Path(c2b_by["reviewer_2"]["reply_path"]).write_text(_vote({"P3-1": "dismiss"}), encoding="utf-8")
            self._run_loop(repo, env, "ingest", "--run", run2)
            self._run_loop(repo, env, "finish-run", "--run", run2, "--abort")
            shutil.rmtree(t2)

            # Task 3: P2 R2 dispute split (NOT p2_residual) -> replay must NOT carry it
            t3 = repo / ".devloop" / "tasks" / "rep-disp"
            t3.mkdir(parents=True)
            (t3 / "prd.md").write_text("# PRD\nv1\n```acceptance\npass: true\n```\n", encoding="utf-8")
            (t3 / "design.md").write_text("# Design\nv1\n", encoding="utf-8")
            r3 = self._run_loop(
                repo, env, "start", "--task-dir", ".devloop/tasks/rep-disp",
                "--risk", "high", "--goal", "Goal: replay dispute split\nReq: preserve add()",
                "--owner-thread", "th-rd", "--orchestrator-family", "gemini",
            )
            run3 = r3["run_id"]
            b3 = {j["slot"]: j for j in r3["jobs"]}
            Path(b3["reviewer_1"]["reply_path"]).write_text(
                _reply([{"severity": "Important", "class": "contract_conflict", "file": "design.md", "line": 2,
                         "evidence_ref": "app.py:1", "summary": "r1", "failure_scenario": "f1", "fix": "x1"}]),
                encoding="utf-8",
            )
            if "reviewer_2" in b3:
                Path(b3["reviewer_2"]["reply_path"]).write_text(PASS_REPLY, encoding="utf-8")
            self._run_loop(repo, env, "ingest", "--run", run3)
            c3 = self._run_loop(
                repo, env, "dispute", "--run", run3, "--id", "P1-1",
                "--evidence", "disputed", "--cite", "app.py:1",
            )
            c3_by = {j["slot"]: j for j in c3["jobs"]}
            Path(c3_by["reviewer_1"]["reply_path"]).write_text(_vote({"P1-1": "uphold"}), encoding="utf-8")
            Path(c3_by["reviewer_2"]["reply_path"]).write_text(_vote({"P1-1": "dismiss"}), encoding="utf-8")
            self.assertEqual(self._run_loop(repo, env, "ingest", "--run", run3, expect_rc=0)["action"], "REVISE_PLAN")
            self._run_loop(repo, env, "finish-run", "--run", run3, "--abort")

            rep = self._run_loop(repo, env, "replay", "--runtime-dir", str(rt), "--summary-only")
            by_run = {t["run_id"]: t for t in rep["per_task"]}
            self.assertFalse(by_run[run1]["p2_halt_after"])
            self.assertEqual(by_run[run1]["p2_decide_after"], [])
            self.assertFalse(by_run[run2]["p2_halt_after"])
            self.assertEqual(by_run[run2]["p2_carried_after"], ["P3-1"])
            self.assertEqual(by_run[run2]["p2_decide_after"], [])
            self.assertEqual(by_run[run3]["p2_carried_after"], [])
            self.assertIn("P1-1", by_run[run3]["p2_stopped_after"])
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
