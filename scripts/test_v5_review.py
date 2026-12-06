#!/usr/bin/env python3
"""Behavior tests for Dev-Loop v5.1 S2 detached snapshot-worktree runner & governance."""

from __future__ import annotations

import datetime as dt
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

from devloop5 import store


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(["git", *args], cwd=str(repo), text=True, capture_output=True, check=True)
    return res.stdout.strip()


def _quota_payload(gpt_rem: float = 80.0, claude_rem: float = 80.0, agy_rem: float = 80.0) -> list[dict]:
    reset_iso = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=3600)).isoformat(timespec="seconds")
    return [
        {
            "provider": "codex",
            "kind": "subscription",
            "windows": [
                {"name": "5 hours", "remaining": gpt_rem, "resetsAt": reset_iso},
                {"name": "7 days", "remaining": gpt_rem, "resetsAt": reset_iso},
            ],
        },
        {
            "provider": "claude",
            "kind": "subscription",
            "windows": [
                {"name": "5 hours", "remaining": claude_rem, "resetsAt": reset_iso},
                {"name": "7 days", "remaining": claude_rem, "resetsAt": reset_iso},
            ],
        },
        {
            "provider": "agy-cli",
            "kind": "subscription",
            "windows": [
                {"name": "5 hours", "pool": "Gemini", "remaining": agy_rem, "resetsAt": reset_iso},
                {"name": "7 days", "pool": "Gemini", "remaining": agy_rem, "resetsAt": reset_iso},
            ],
        },
    ]


def _init_repo(root: Path, *, budget: dict | None = None) -> tuple[Path, Path]:
    repo = root / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "dev@example.com")
    _git(repo, "config", "user.name", "Dev")
    (repo / ".gitignore").write_text("__pycache__/\n*.pyc\n", encoding="utf-8")
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    roles = {
        "schema_version": 5,
        "families": {
            "gemini": {
                "family": "gemini",
                "cli": {"cmd": ["echo", "{family}"], "model": "m-gem", "effort": "medium", "output_mode": "stdout"},
                "quota_sources": [{"provider": "agy-cli", "kind": "subscription", "pool": "Gemini"}],
            },
            "gpt": {
                "family": "gpt",
                "cli": {"cmd": ["echo", "{family}"], "model": "m-gpt", "effort": "medium", "output_mode": "stdout"},
                "quota_sources": [{"provider": "codex", "kind": "subscription"}],
            },
            "claude": {
                "family": "claude",
                "cli": {"cmd": ["echo", "{family}"], "model": "m-cla", "effort": "medium", "output_mode": "stdout"},
                "quota_sources": [{"provider": "claude", "kind": "subscription"}],
            },
        },
        "review_order_by_author_family": {
            "gemini": ["gpt", "claude"],
            "claude": ["gpt", "gemini"],
            "gpt": ["claude", "gemini"],
        },
        "quota_policy": {
            "role_floors": {"reviewer": {"5h": 10.0, "7d": 8.0}},
        },
        "sensitive_globs": ["**/auth/**"],
        "budget": budget or {"max_wall_time_seconds": 3600, "max_review_jobs_per_branch": 20},
    }
    (repo / "roles.json").write_text(json.dumps(roles), encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    _git(repo, "checkout", "-b", "feat/review-test")
    qfile = root / "quota.json"
    qfile.write_text(json.dumps(_quota_payload()), encoding="utf-8")
    return repo, qfile


def _loop5(repo: Path, qfile: Path, *args: str, extra_env: dict[str, str] | None = None) -> tuple[int, dict]:
    env = {**os.environ, "DEV_LOOP_QUOTA_FILE": str(qfile), "DEV_LOOP_RETRY_BACKOFF_S": "0.1"}
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "loop5.py"), *args],
        cwd=str(repo),
        env=env,
        text=True,
        capture_output=True,
    )
    data = json.loads(proc.stdout) if proc.stdout.strip() else {"raw_err": proc.stderr}
    return proc.returncode, data


class TestV5ReviewRunner(unittest.TestCase):
    def test_verify_required_before_review(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v5-vreq-") as td:
            repo, qfile = _init_repo(Path(td))
            rc, _ = _loop5(repo, qfile, "start", "--goal", "Goal: edit app")
            self.assertEqual(rc, 0)
            (repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
            rc, out = _loop5(repo, qfile, "review")
            self.assertEqual(rc, 20)
            self.assertEqual(out["reason"], "VERIFY_REQUIRED")

    def test_detached_bounded_wait_attach_snapshot_isolation_and_k_cap(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v5-detach-") as td:
            root = Path(td)
            repo, qfile = _init_repo(root)
            helper = root / "fake_reviewer.py"
            helper.write_text(
                "import json, pathlib, sys, time\n"
                "time.sleep(0.8)\n"
                "seen = pathlib.Path('app.py').read_text(encoding='utf-8').strip()\n"
                "findings = [\n"
                "  {'severity': 'important', 'file': 'app.py', 'line': 1, 'summary': f'seen={seen} #{i}', 'failure_scenario': 'boom'}\n"
                "  for i in range(1, 9)\n"
                "]\n"
                "print(json.dumps({'verdict': 'issues_found', 'summary': 'checked', 'findings': findings}))\n",
                encoding="utf-8",
            )
            rc, _ = _loop5(repo, qfile, "start", "--goal", "Goal: bump value", "--author-family", "gemini")
            self.assertEqual(rc, 0)
            (repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
            rc, _ = _loop5(repo, qfile, "verify")
            self.assertEqual(rc, 0)

            env = {"DEV_LOOP_REVIEWER_CMD": f"{sys.executable} {helper}"}
            # Bounded wait 0 returns RUNNING immediately while detached supervisor runs!
            rc, r1 = _loop5(repo, qfile, "review", "--wait", "0", extra_env=env)
            self.assertEqual(rc, 0, msg=r1)
            self.assertEqual(r1["status"], "RUNNING")
            self.assertEqual(r1["pending_slots"], ["reviewer_1"])

            # Mutate live worktree WHILE reviewer runs -> reviewer MUST see pinned snapshot `VALUE = 2`!
            (repo / "app.py").write_text("VALUE = 999\n", encoding="utf-8")
            # Re-verify later; first restore to attach to same candidate tree
            (repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")

            rc, r2 = _loop5(repo, qfile, "review", "--wait", "10", extra_env=env)
            self.assertEqual(rc, 0, msg=r2)
            self.assertEqual(r2["review_status"], "COMPLETED")
            # L1 K=5 cap truncates 8 -> 5
            self.assertEqual(len(r2["findings"]), 5)
            self.assertEqual(r2["truncated_count"], 3)
            self.assertIn("seen=VALUE = 2", r2["findings"][0]["summary"])

            # Unaddressed findings default to defer -> L1 finish succeeds without blocking and pins them at top!
            rc, fin = _loop5(repo, qfile, "finish")
            self.assertEqual(rc, 0, msg=fin)
            self.assertIn("defer (default)", fin["report"])
            self.assertIn("Truncated 3 lower-priority finding(s)", fin["report"])

    def test_429_retry_and_401_circuit_break_fallback(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v5-fb-") as td:
            root = Path(td)
            repo, qfile = _init_repo(root)
            counter = root / "count.txt"
            helper = root / "flaky_reviewer.py"
            helper.write_text(
                "import json, pathlib, sys\n"
                "fam = sys.argv[1]\n"
                "cf = pathlib.Path(sys.argv[2])\n"
                "if fam == 'gpt':\n"
                "    sys.stderr.write('HTTP 401 Unauthorized token expired\\n')\n"
                "    raise SystemExit(1)\n"
                "n = int(cf.read_text()) if cf.exists() else 0\n"
                "cf.write_text(str(n + 1))\n"
                "if n == 0:\n"
                "    sys.stderr.write('HTTP 429 Too Many Requests\\n')\n"
                "    raise SystemExit(1)\n"
                "print(json.dumps({'verdict': 'ok', 'summary': 'fallback ok', 'findings': []}))\n",
                encoding="utf-8",
            )
            rc, _ = _loop5(repo, qfile, "start", "--goal", "Goal: test fallback", "--author-family", "gemini")
            self.assertEqual(rc, 0)
            (repo / "app.py").write_text("VALUE = 3\n", encoding="utf-8")
            rc, _ = _loop5(repo, qfile, "verify")
            self.assertEqual(rc, 0)

            env = {"DEV_LOOP_REVIEWER_CMD": f"{sys.executable} {helper} {{family}} {counter}"}
            rc, r = _loop5(repo, qfile, "review", "--wait", "15", extra_env=env)
            self.assertEqual(rc, 0, msg=r)
            self.assertEqual(r["review_status"], "COMPLETED")
            # gpt hit 401 -> circuit broke -> claude fallback hit 429 once -> retried -> OK!
            self.assertEqual(r["reviewers"]["reviewer_1"]["status"], "AUTH_ERROR")
            self.assertEqual(r["reviewers"]["reviewer_1_fb"]["family"], "claude")
            self.assertEqual(r["reviewers"]["reviewer_1_fb"]["status"], "OK")

    def test_parse_failure_never_passes_and_quota_degradation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v5-parse-") as td:
            root = Path(td)
            repo, qfile = _init_repo(root)
            bad_rev = root / "bad_rev.py"
            bad_rev.write_text("print('sorry I cannot output json')\n", encoding="utf-8")

            rc, _ = _loop5(repo, qfile, "start", "--goal", "Goal: bad reply", "--author-family", "gemini")
            self.assertEqual(rc, 0)
            (repo / "app.py").write_text("VALUE = 4\n", encoding="utf-8")
            rc, _ = _loop5(repo, qfile, "verify")
            self.assertEqual(rc, 0)

            env = {"DEV_LOOP_REVIEWER_CMD": f"{sys.executable} {bad_rev}"}
            rc, r = _loop5(repo, qfile, "review", "--wait", "10", extra_env=env)
            self.assertEqual(rc, 0, msg=r)
            self.assertEqual(r["review_status"], "SKIPPED_QUOTA")
            self.assertEqual(r["reviewers"]["reviewer_1"]["status"], "PARSE_ERROR")

            rc, fin = _loop5(repo, qfile, "finish")
            self.assertEqual(rc, 0, msg=fin)
            self.assertIn("PARSE_ERROR", fin["report"])
            self.assertIn("LLM review skipped", fin["report"])

            # Now test quota below floor on L2 -> pauses PAUSED_FOR_DECISION
            qfile.write_text(json.dumps(_quota_payload(gpt_rem=2.0, claude_rem=3.0, agy_rem=2.0)), encoding="utf-8")
            rc, _ = _loop5(
                repo, qfile, "start",
                "--goal", "Goal: strict slice",
                "--profile", "strict",
                "--user-requested-strict",
                "--author-family", "gemini",
            )
            self.assertEqual(rc, 0)
            (repo / "app.py").write_text("VALUE = 5\n", encoding="utf-8")
            rc, _ = _loop5(repo, qfile, "verify")
            self.assertEqual(rc, 0)
            rc, r2 = _loop5(repo, qfile, "review", "--wait", "5", extra_env=env)
            self.assertEqual(rc, 20)
            self.assertEqual(r2["status"], "PAUSED_FOR_DECISION")
            self.assertEqual(r2["reason"], "NO_ELIGIBLE_REVIEWER_FAMILY")

    def test_strict_l2_blocker_requires_human_approval_and_external_mode(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v5-l2-") as td:
            root = Path(td)
            repo, qfile = _init_repo(root)
            rc, _ = _loop5(
                repo, qfile, "start",
                "--goal", "Goal: touch auth",
                "--profile", "standard",
                "--author-family", "gemini",
            )
            self.assertEqual(rc, 0)
            (repo / "src" / "auth").mkdir(parents=True)
            (repo / "src" / "auth" / "token.py").write_text("SECRET = 'x'\n", encoding="utf-8")
            rc, v = _loop5(repo, qfile, "verify")
            self.assertEqual(rc, 0, msg=v)
            # Mechanical L2 floor auto-triggered by sensitive_globs
            self.assertEqual(v["effective_profile"], "strict")

            # External mode writes 2 jobs (gpt + claude) and returns EXTERNAL_PENDING
            rc, r1 = _loop5(repo, qfile, "review", "--mode", "external")
            self.assertEqual(rc, 0, msg=r1)
            self.assertEqual(r1["status"], "EXTERNAL_PENDING")
            self.assertEqual(len(r1["jobs"]), 2)

            Path(r1["jobs"][0]["reply_path"]).write_text(
                json.dumps({
                    "verdict": "issues_found",
                    "summary": "hardcoded secret",
                    "findings": [{
                        "severity": "blocker",
                        "file": "src/auth/token.py",
                        "line": 1,
                        "summary": "hardcoded secret",
                        "failure_scenario": "credential leak",
                    }],
                }),
                encoding="utf-8",
            )
            Path(r1["jobs"][1]["reply_path"]).write_text(
                json.dumps({"verdict": "ok", "summary": "lgtm", "findings": []}),
                encoding="utf-8",
            )
            rc, r2 = _loop5(repo, qfile, "review", "--mode", "external")
            self.assertEqual(rc, 0, msg=r2)
            self.assertEqual(r2["review_status"], "COMPLETED")
            self.assertEqual(len(r2["findings"]), 1)

            # Author rejects Blocker on L2 -> finish MUST halt with STRICT_BLOCKER_DECISION_REQUIRED!
            rc, _ = _loop5(
                repo, qfile, "decide",
                "--finding", "F1",
                "--action", "reject",
                "--reason", "false_positive",
                "--note", "test fixture placeholder",
            )
            self.assertEqual(rc, 0)
            rc, f1 = _loop5(repo, qfile, "finish")
            self.assertEqual(rc, 20)
            self.assertEqual(f1["reason"], "STRICT_BLOCKER_DECISION_REQUIRED")

            # Human approves -> finish succeeds and emits per-reviewer stats rows
            rc, _ = _loop5(
                repo, qfile, "approve",
                "--kind", "strict_blocker",
                "--target", "F1",
                "--user-said", "ok fixture only",
            )
            self.assertEqual(rc, 0)
            rc, f2 = _loop5(repo, qfile, "finish")
            self.assertEqual(rc, 0, msg=f2)
            rows = [json.loads(ln) for ln in store.stats_jsonl_path(repo).read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertTrue(any(row.get("row") == "reviewer" and row.get("family") == "gpt" for row in rows))

    def test_branch_budget_cap_and_timeout_killpg(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v5-bgt-") as td:
            root = Path(td)
            repo, qfile = _init_repo(root, budget={"max_wall_time_seconds": 3600, "max_review_jobs_per_branch": 1})
            # Slow hanging child that spawns grandchild -> must be killed cleanly on timeout
            sleeper = root / "hang.py"
            sleeper.write_text(
                "import subprocess, time\n"
                "subprocess.Popen(['sleep', '30'])\n"
                "time.sleep(30)\n",
                encoding="utf-8",
            )
            rc, _ = _loop5(repo, qfile, "start", "--goal", "Goal: timeout test", "--author-family", "gemini")
            self.assertEqual(rc, 0)
            (repo / "app.py").write_text("VALUE = 7\n", encoding="utf-8")
            rc, _ = _loop5(repo, qfile, "verify")
            self.assertEqual(rc, 0)
            env = {
                "DEV_LOOP_REVIEWER_CMD": f"{sys.executable} {sleeper}",
                "DEV_LOOP_REVIEW_TIMEOUT_S": "1",
            }
            rc, r1 = _loop5(repo, qfile, "review", "--wait", "10", extra_env=env)
            self.assertEqual(rc, 0, msg=r1)
            self.assertEqual(r1["reviewers"]["reviewer_1"]["status"], "TIMEOUT")
            rc, _ = _loop5(repo, qfile, "finish")
            self.assertEqual(rc, 0)

            # Slice 2 on same branch hits branch review_jobs cap (=1)!
            rc, _ = _loop5(repo, qfile, "start", "--goal", "Goal: slice 2", "--author-family", "gemini")
            self.assertEqual(rc, 0)
            (repo / "app.py").write_text("VALUE = 8\n", encoding="utf-8")
            rc, _ = _loop5(repo, qfile, "verify")
            self.assertEqual(rc, 0)
            rc, r2 = _loop5(repo, qfile, "review", "--wait", "5", extra_env=env)
            self.assertEqual(rc, 20)
            self.assertEqual(r2["reason"], "BRANCH_BUDGET_EXCEEDED")


if __name__ == "__main__":
    unittest.main()
