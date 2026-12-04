#!/usr/bin/env python3
"""TDD acceptance suite for Context Engineering enhancements in dev-loop."""

from __future__ import annotations

import datetime as dt
import importlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
SKILL_DIR = SCRIPTS_DIR.parent
LOOP_PY = SCRIPTS_DIR / "loop.py"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

loop = importlib.import_module("loop")

PASS_REPLY = 'Brief review ok.\n```json\n{"dispositions": {}, "new": []}\n```\n'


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


class TestContextEngineering(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="devloop-ce-")
        self.root = Path(self._tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-b", "main")
        _git(self.repo, "config", "user.email", "test@example.com")
        _git(self.repo, "config", "user.name", "Test User")
        (self.repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        (self.repo / "other.py").write_text("def helper():\n    return 1\n", encoding="utf-8")
        (self.repo / ".devloop").mkdir()
        (self.repo / ".devloop" / "manifest.json").write_text(
            json.dumps({"schema": 1, "gate": [{"name": "smoke", "cmd": "python3 -c 'import app, other'"}]}),
            encoding="utf-8",
        )
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "init")
        _git(self.repo, "checkout", "-b", "feat/ce")
        self.qfile = self.root / "quota.json"
        self.qfile.write_text(_quota_json(), encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_loop(self, *args: str, expect_rc: int = 0) -> dict:
        env = {**os.environ, "DEV_LOOP_QUOTA_FILE": str(self.qfile)}
        r = subprocess.run(
            [sys.executable, str(LOOP_PY), *args],
            cwd=str(self.repo),
            env=env,
            text=True,
            capture_output=True,
        )
        self.assertEqual(r.returncode, expect_rc, msg=f"rc={r.returncode} stdout={r.stdout} stderr={r.stderr}")
        return json.loads(r.stdout)

    def test_finding_line_includes_localization_fields(self) -> None:
        rec = {
            "id": "F1-1",
            "mode": "code",
            "severity": "important",
            "class": "contract_conflict",
            "file": "src/caller.py",
            "line": "42",
            "caller_of": "src/api.py",
            "evidence_ref": "user_request:2",
            "summary": "Unchanged caller expects dict return",
            "failure_scenario": "src/caller.py unpacks keys from parse() which now returns None",
            "fix": "Return empty dict {} instead of None when payload is blank",
        }
        rendered = loop.finding_line(rec)
        self.assertIn("src/api.py", rendered)
        self.assertIn("user_request:2", rendered)
        self.assertIn("Return empty dict {} instead of None when payload is blank", rendered)

    def test_rework_context_and_impact_rendered(self) -> None:
        cfg = json.loads((SCRIPTS_DIR.parent / "roles.json").read_text(encoding="utf-8"))
        cfg["review_policy"].update({"p4_default_reviewers": 2, "normal_max_code_review_rounds": 3, "normal_council_enabled": True})
        cfg_p = Path(self._tmp.name) / "ce_roles.json"
        cfg_p.write_text(json.dumps(cfg), encoding="utf-8")
        st = self._run_loop(
            "start",
            "--config",
            str(cfg_p),
            "--goal",
            "Goal: Add mul(a, b)\nReq: Return product of a and b\nNon-goal: Do not add CLI",
            "--owner-thread",
            "th-ce",
            "--orchestrator-family",
            "gemini",
        )
        run_id = st["run_id"]
        (self.repo / "app.py").write_text(
            "def add(a, b):\n    return a + b\n\n\ndef mul(a, b):\n    return a + b\n",
            encoding="utf-8",
        )
        r1 = self._run_loop("snapshot", "--run", run_id, "--actor-family", "gemini")
        self.assertEqual(r1["action"], "REVIEW")
        jobs_r1 = {j["slot"]: j for j in r1["jobs"]}
        f_reply = {
            "dispositions": {},
            "new": [{
                "severity": "Important",
                "class": "correctness",
                "file": "app.py",
                "line": 6,
                "summary": "mul adds instead of multiplying",
                "failure_scenario": "mul(2, 3) returns 5 instead of 6",
                "fix": "Use a * b",
            }],
        }
        Path(jobs_r1["reviewer_1"]["reply_path"]).write_text(
            "Found bug.\n```json\n" + json.dumps(f_reply) + "\n```\n",
            encoding="utf-8",
        )
        Path(jobs_r1["reviewer_2"]["reply_path"]).write_text(PASS_REPLY, encoding="utf-8")
        ing1 = self._run_loop("ingest", "--run", run_id)
        self.assertEqual(ing1["action"], "REWORK")

        # Rework touches both app.py and other.py (outside open findings -> triggers regression_only on reviewer_2)
        (self.repo / "app.py").write_text(
            "def add(a, b):\n    return a + b\n\n\ndef mul(a, b):\n    return a * b\n",
            encoding="utf-8",
        )
        (self.repo / "other.py").write_text("def helper():\n    return 2\n", encoding="utf-8")
        r2 = self._run_loop("snapshot", "--run", run_id, "--actor-family", "gemini")
        self.assertEqual(r2["action"], "REVIEW")
        jobs_r2 = {j["slot"]: j for j in r2["jobs"]}
        self.assertEqual(jobs_r2["reviewer_1"]["scope"], "delta")
        self.assertEqual(jobs_r2["reviewer_2"]["scope"], "regression_only")

        delta_prompt = Path(jobs_r2["reviewer_1"]["prompt_path"]).read_text(encoding="utf-8")
        reg_prompt = Path(jobs_r2["reviewer_2"]["prompt_path"]).read_text(encoding="utf-8")

        self.assertIn("## Rework & Impact Context", delta_prompt)
        self.assertIn("other.py", delta_prompt)
        self.assertIn("## Rework & Impact Context", reg_prompt)
        self.assertIn("outside_open_findings", reg_prompt)
        self.assertIn("F1-1", reg_prompt)
        self.assertIn("mul adds instead of multiplying", reg_prompt)
        # Peer findings in regression_only must NEVER be parsed as required_ids by replay_prompt_meta
        self.assertEqual(loop.replay_prompt_meta(reg_prompt)["required"], [])
        self._run_loop("finish-run", "--run", run_id, "--abort")

    def test_council_prompt_has_diff_and_excerpts(self) -> None:
        cfg = json.loads((SCRIPTS_DIR.parent / "roles.json").read_text(encoding="utf-8"))
        cfg["review_policy"].update({"normal_max_code_review_rounds": 3, "normal_council_enabled": True})
        cfg_p = Path(self._tmp.name) / "ce_council_roles.json"
        cfg_p.write_text(json.dumps(cfg), encoding="utf-8")
        st = self._run_loop(
            "start",
            "--config",
            str(cfg_p),
            "--goal",
            "Goal: Harden helper()\nReq: Return positive integer",
            "--owner-thread",
            "th-council",
            "--orchestrator-family",
            "gemini",
        )
        run_id = st["run_id"]
        still_bug = {
            "dispositions": {},
            "new": [{
                "severity": "Important",
                "class": "correctness",
                "file": "app.py",
                "line": 2,
                "summary": "Edge case on negative input",
                "failure_scenario": "add(-1, -2) returns negative value",
                "fix": "Clamp or validate inputs per contract",
            }],
        }
        for step in range(1, 4):
            (self.repo / "app.py").write_text(f"def add(a, b):\n    return a + b + {step - 1}\n", encoding="utf-8")
            sn = self._run_loop("snapshot", "--run", run_id, "--actor-family", "gemini")
            by_slot = {j["slot"]: j for j in sn["jobs"]}
            if step == 1:
                Path(by_slot["reviewer_1"]["reply_path"]).write_text(
                    "Issue.\n```json\n" + json.dumps(still_bug) + "\n```\n", encoding="utf-8"
                )
            else:
                Path(by_slot["reviewer_1"]["reply_path"]).write_text(
                    'Still open.\n```json\n{"dispositions": {"F1-1": {"status": "still_open", "evidence": "still reproduces"}}, "new": []}\n```\n',
                    encoding="utf-8",
                )
            if "reviewer_2" in by_slot:
                Path(by_slot["reviewer_2"]["reply_path"]).write_text(PASS_REPLY, encoding="utf-8")
            ing = self._run_loop("ingest", "--run", run_id)

        # At max rounds (R3) with open non-Blocker F1-1, engine dispatches council
        self.assertEqual(ing["action"], "REVIEW")
        self.assertEqual(ing["mode"], "council")
        cprompt = Path(ing["jobs"][0]["prompt_path"]).read_text(encoding="utf-8")
        self.assertIn("git diff", cprompt)
        self.assertIn("Clamp or validate inputs per contract", cprompt)
        self.assertIn("return a + b + 2", cprompt)
        self._run_loop("finish-run", "--run", run_id, "--abort")

    def test_delegated_implementer_prompt_generated(self) -> None:
        tdir = self.repo / ".devloop" / "tasks" / "imp-task"
        tdir.mkdir(parents=True)
        (tdir / "prd.md").write_text(
            "# PRD\nImplement sub(a, b) in app.py.\n\n```acceptance\npass: python3 -c \"import app; assert app.sub(5, 2) == 3\"\n```\n",
            encoding="utf-8",
        )
        st = self._run_loop(
            "start",
            "--task-dir",
            ".devloop/tasks/imp-task",
            "--goal",
            "Goal: Add sub(a, b) to app.py\nReq: sub(5, 2) == 3",
            "--implementer",
            "delegate:claude",
            "--reviewers",
            "gpt,gemini",
            "--owner-thread",
            "th-imp",
            "--orchestrator-family",
            "gemini",
        )
        run_id = st["run_id"]
        self.assertEqual(st["action"], "IMPLEMENT")
        self.assertIn("prompt_path", st)
        self.assertIn("client_request_id", st)
        imp_prompt = Path(st["prompt_path"]).read_text(encoding="utf-8")
        self.assertIn("## Clarified Goal", imp_prompt)
        self.assertIn(".devloop/tasks/imp-task", imp_prompt)
        self.assertIn("smoke", imp_prompt)
        self.assertNotIn("Implement sub(a, b) in app.py.", imp_prompt)  # prd.md is read via tools, not inlined

        (self.repo / "app.py").write_text(
            "def add(a, b):\n    return a + b\n\n\ndef sub(a, b):\n    return a - b\n",
            encoding="utf-8",
        )
        sn = self._run_loop("snapshot", "--run", run_id, "--actor-family", "claude")
        self.assertEqual(sn["action"], "REVIEW")
        by_slot = {j["slot"]: j for j in sn["jobs"]}
        rev_reply = {
            "dispositions": {},
            "new": [{
                "severity": "Important",
                "class": "correctness",
                "file": "app.py",
                "line": 6,
                "summary": "Document numeric contract",
                "failure_scenario": "Callers pass strings and get TypeError without clear error",
                "fix": "Validate numeric operands in sub()",
            }],
        }
        Path(by_slot["reviewer_1"]["reply_path"]).write_text(
            "1 issue.\n```json\n" + json.dumps(rev_reply) + "\n```\n", encoding="utf-8"
        )
        if "reviewer_2" in by_slot:
            Path(by_slot["reviewer_2"]["reply_path"]).write_text(PASS_REPLY, encoding="utf-8")
        rw = self._run_loop("ingest", "--run", run_id)
        self.assertEqual(rw["action"], "REWORK")
        self.assertIn("prompt_path", rw)
        rw_prompt = Path(rw["prompt_path"]).read_text(encoding="utf-8")
        self.assertIn("F1-1", rw_prompt)
        self.assertIn("Validate numeric operands in sub()", rw_prompt)
        self._run_loop("finish-run", "--run", run_id, "--abort")


if __name__ == "__main__":
    unittest.main()
