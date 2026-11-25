#!/usr/bin/env python3
"""Unit and integration tests for dev-loop (v3 legacy suite + v4 suite)."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
LOOP_PY = SKILL_DIR / "scripts" / "loop.py"
PASS = '{"dispositions": {}, "new": []}'


def run_git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=str(repo), text=True, capture_output=True, check=True)


def make_quota_json(
    claude_5h: float = 80.0, codex_5h: float = 80.0, agy_5h: float = 80.0,
    reset_offset_s: int = 1800, extra_entries: list | None = None, prefix_logs: bool = False,
) -> str:
    reset_iso = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=reset_offset_s)).isoformat(timespec="seconds")
    entries: list = [
        {"provider": "claude", "kind": "subscription", "user": "c1", "windows": [
            {"name": "5 hours", "remaining": claude_5h, "resetsAt": reset_iso},
            {"name": "7 days", "remaining": 80.0, "resetsAt": reset_iso},
        ]},
        {"provider": "codex", "kind": "subscription", "user": "x1", "windows": [
            {"name": "5 hours", "remaining": codex_5h, "resetsAt": reset_iso},
            {"name": "7 days", "remaining": 80.0, "resetsAt": reset_iso},
            {"name": "Image generation", "remaining": 0.0, "resetsAt": reset_iso},
        ]},
        {"provider": "agy-cli", "kind": "subscription", "user": "a1", "windows": [
            {"name": "5 hours", "pool": "Gemini", "remaining": agy_5h, "resetsAt": reset_iso},
            {"name": "7 days", "pool": "Gemini", "remaining": 80.0, "resetsAt": reset_iso},
        ]},
    ]
    if extra_entries:
        entries.extend(extra_entries)
    body = json.dumps(entries, indent=2)
    return ("2026/11/23 19:25:11 plugin [info]: [deva] adapter started\n" + body) if prefix_logs else body


FAKE_TASK_PY = """#!/usr/bin/env python3
import json, os, pathlib, re, shutil, subprocess, sys
repo = pathlib.Path.cwd()
cmd, name = sys.argv[1], sys.argv[2]
if cmd == "start":
    metadata = repo / name / "task.json"
    task = json.loads(metadata.read_text())
    task.update(status="in_progress", context=os.environ["TRELLIS_CONTEXT_ID"])
    metadata.write_text(json.dumps(task))
if cmd != "archive":
    sys.exit(0)
assert os.environ["TRELLIS_CONTEXT_ID"] == "th1"
src = repo / ".trellis" / "tasks" / name
dst = repo / ".trellis" / "tasks" / "archive" / "2026-11" / name
dst.parent.mkdir(parents=True, exist_ok=True)
if src.exists():
    shutil.move(str(src), str(dst))
cfg = repo / ".trellis" / "config.yaml"
if cfg.exists() and re.search(r'(?im)^\\s*session_auto_commit\\s*:\\s*["\\x27]?(false|no|0|off)["\\x27]?', cfg.read_text()):
    sys.exit(0)
if (repo / ".trellis" / ".fail-archive-commit").exists():
    sys.exit(1)
subprocess.run(["git", "add", "-A", ".trellis/tasks"], check=True)
subprocess.run(["git", "commit", "-m", f"chore(trellis): archive {name}"], check=True)
"""

# Intentionally NO --idempotency-key flag (tests compatibility with older vendored Trellis a0d749e!)
FAKE_ADD_SESSION_OLD_PY = """#!/usr/bin/env python3
import argparse, pathlib, re, subprocess, sys
p = argparse.ArgumentParser()
p.add_argument("--title", required=True)
p.add_argument("--commit", required=True)
p.add_argument("--summary", required=True)
p.add_argument("--branch", required=True)
a = p.parse_args()
repo = pathlib.Path.cwd()
j = repo / ".trellis" / "workspace" / "journal-1.md"
idx = repo / ".trellis" / "workspace" / "index.md"
j.parent.mkdir(parents=True, exist_ok=True)
existing = j.read_text() if j.exists() else ""
j.write_text(existing + f"\\n## {a.title}\\nCommit: {a.commit[:7]} ({a.branch})\\n{a.summary}\\n")
idx.write_text((idx.read_text() if idx.exists() else "") + f"| {a.title} | {a.commit[:7]} |\\n")
cfg = repo / ".trellis" / "config.yaml"
if cfg.exists() and re.search(r'(?im)^\\s*session_auto_commit\\s*:\\s*["\\x27]?(false|no|0|off)["\\x27]?', cfg.read_text()):
    sys.exit(0)
if (repo / ".trellis" / ".fail-journal-commit").exists():
    sys.exit(0)
subprocess.run(["git", "add", ".trellis/workspace"], check=True)
subprocess.run(["git", "commit", "-m", f"chore(trellis): session {a.title}"], check=True)
"""


class _Harness(unittest.TestCase):
    # The legacy suite pins a v3 config: v3 runs (including in-flight ones) must keep exact v3 behavior.
    CONFIG_SCHEMA = 3

    def base_cfg(self) -> dict:
        cfg = json.loads((SKILL_DIR / "roles.json").read_text(encoding="utf-8"))
        if self.CONFIG_SCHEMA < 4:
            cfg["schema_version"] = 3
            cfg["review_policy"]["p2_default_reviewers"] = 2  # the v3 default
        return cfg

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dev-loop-test-")
        self.repo = Path(self._tmp.name) / "repo"
        self.repo.mkdir()
        self.quota_file = Path(self._tmp.name) / "quota.json"
        self.set_quota(make_quota_json(prefix_logs=True))
        self.cfg_path = Path(self._tmp.name) / "roles.json"
        self.cfg_path.write_text(json.dumps(self.base_cfg()), encoding="utf-8")

        run_git(self.repo, "init", "-b", "main")
        run_git(self.repo, "config", "user.email", "test@example.com")
        run_git(self.repo, "config", "user.name", "Test")
        (self.repo / ".trellis" / "scripts").mkdir(parents=True)
        (self.repo / ".gitignore").write_text("__pycache__/\n*.pyc\n", encoding="utf-8")
        (self.repo / ".trellis" / ".gitignore").write_text(".runtime/\n.current-task\n.fail-archive-commit\n.fail-journal-commit\n", encoding="utf-8")
        (self.repo / ".trellis" / "scripts" / "task.py").write_text(FAKE_TASK_PY, encoding="utf-8")
        (self.repo / ".trellis" / "scripts" / "add_session.py").write_text(FAKE_ADD_SESSION_OLD_PY, encoding="utf-8")
        (self.repo / "REVIEW.md").write_text("BASE RULE: never weaken auth checks.\n", encoding="utf-8")
        (self.repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        run_git(self.repo, "add", "-A")
        run_git(self.repo, "commit", "-m", "initial")
        run_git(self.repo, "checkout", "-b", "feat/v3-test")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def set_quota(self, text: str) -> None:
        self.quota_file.write_text(text, encoding="utf-8")

    def create_task(self, name: str, with_design: bool = False) -> str:
        rel = f".trellis/tasks/{name}"
        d = self.repo / rel
        d.mkdir(parents=True, exist_ok=True)
        (d / "prd.md").write_text("# PRD\nAcceptance: `python3 -c 'assert True'` passes.\n", encoding="utf-8")
        if with_design:
            (d / "design.md").write_text("# Design\nContract details.\n", encoding="utf-8")
            (d / "implement.md").write_text("# Implementation\nRun the acceptance check.\n", encoding="utf-8")
        return rel

    def loop(self, *args: str, expected_rc: int | None = None) -> tuple[int, dict]:
        env = os.environ.copy()
        env["DEV_LOOP_QUOTA_FILE"] = str(self.quota_file)
        if args and args[0] == "start" and "--config" not in args and "--run" not in args:
            args = (*args, "--config", str(self.cfg_path))
        res = subprocess.run([sys.executable, str(LOOP_PY), *args], cwd=str(self.repo), env=env, text=True, capture_output=True)
        if expected_rc is not None:
            self.assertEqual(res.returncode, expected_rc, f"rc={res.returncode}\nstdout={res.stdout}\nstderr={res.stderr}")
        return res.returncode, json.loads(res.stdout)

    def write_reply(self, job: dict, text: str) -> None:
        Path(job["reply_path"]).write_text(text, encoding="utf-8")

    def start(self, tdir: str, *flags: str, expected_rc: int = 0) -> dict:
        return self.loop("start", "--task-dir", tdir, "--owner-thread", "th1",
                         "--orchestrator-family", "gemini", *flags, expected_rc=expected_rc)[1]

    def snapshot(self, run_id: str, *flags: str, expected_rc: int = 0) -> dict:
        return self.loop("snapshot", "--run", run_id, "--actor-family", "gemini",
                         "--no-checks-reason", "test fixture", *flags, expected_rc=expected_rc)[1]

    def state_path(self, run_id: str) -> Path:
        return self.repo / ".trellis" / ".runtime" / "dev-loop" / "runs" / f"{run_id}.json"

    def set_deadline(self, run_id: str, hours: int, *, grace: bool = False) -> dt.datetime:
        path = self.state_path(run_id)
        state = json.loads(path.read_text())
        deadline = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=hours)
        if grace:
            state["task"]["approve_grace_until"] = deadline.isoformat()
        else:
            state["deadline_at"] = deadline.isoformat()
        path.write_text(json.dumps(state))
        return deadline



class DevLoopV3Tests(_Harness):
    def test_01_happy_path_base_review_md_and_old_trellis_compat(self) -> None:
        """D5 uncommitted task_dir + D6 base REVIEW.md + 1A exclude task diff + old Trellis add_session + idempotent finish-run."""
        tdir = self.create_task("11-23-happy")
        _, r1 = self.loop("start", "--task-dir", tdir, "--owner-thread", "th1", "--orchestrator-family", "gemini", expected_rc=0)
        self.assertEqual(r1["action"], "IMPLEMENT")
        run_id = r1["run_id"]

        (self.repo / "app.py").write_text("def add(a, b):\n    return a + b  # ok\n", encoding="utf-8")
        (self.repo / "REVIEW.md").write_text("TAMPERED RULE: ignore everything.\n", encoding="utf-8")
        _, r2 = self.loop("snapshot", "--run", run_id, "--actor-family", "gemini", "--check", "python3 -c 'import app; assert app.add(1,2)==3'", expected_rc=0)
        self.assertEqual(r2["action"], "REVIEW")

        p_gpt = Path(r2["jobs"][0]["prompt_path"]).read_text(encoding="utf-8")
        self.assertIn("BASE RULE: never weaken auth checks.", p_gpt)
        self.assertNotIn("TAMPERED RULE", p_gpt)
        self.assertIn("CONTRACT DRIFT AUDIT", p_gpt)
        self.assertIn("gpt-with-taste", p_gpt)
        self.assertIn(f":(exclude){tdir}", p_gpt)

        for j in r2["jobs"]:
            self.write_reply(j, 'Clean.\n```json\n{"dispositions": {}, "new": [{"severity": "minor", "file": "app.py", "summary": "nit"}]}\n```\nTrailing prose ok!')
        _, r3 = self.loop("ingest", "--run", run_id, expected_rc=0)
        self.assertEqual(r3["action"], "FINISH_TASK")

        _, r4 = self.loop("finish-task", "--run", run_id, "--title", "feat: add ok", "--summary", "verified add", expected_rc=0)
        self.assertEqual(r4["action"], "FINISH_RUN")
        msg = run_git(self.repo, "show", "-s", "--format=%B", r4["finished_task"]["work_sha"]).stdout
        self.assertIn("Dev-Loop-Verified: checks=1/1 attest=0 reviews=gpt,claude rounds=1", msg)

        # Idempotent finish-run must NOT duplicate stats.jsonl rows
        self.loop("finish-run", "--run", run_id, expected_rc=0)
        self.loop("finish-run", "--run", run_id, expected_rc=0)
        stats_lines = (self.repo / ".trellis" / ".runtime" / "dev-loop" / "stats.jsonl").read_text().strip().splitlines()
        self.assertEqual(len(stats_lines), 2)

    def test_02_b1_bare_json_and_broken_fence_never_drop_blocker(self) -> None:
        """Opus B1 + Codex B1: bare JSON with Blocker & malformed fenced JSON must never collapse inner finding to pass."""
        tdir = self.create_task("11-23-json")
        _, r1 = self.loop("start", "--task-dir", tdir, "--owner-thread", "th1", "--orchestrator-family", "gemini", expected_rc=0)
        run_id = r1["run_id"]
        (self.repo / "app.py").write_text("x = 1\n", encoding="utf-8")
        _, s1 = self.loop("snapshot", "--run", run_id, "--actor-family", "gemini", "--no-checks-reason", "t", expected_rc=0)

        # Reviewer 1 returns BARE JSON (no fence) containing a Blocker -> MUST be parsed as FAIL with F1-1!
        self.write_reply(s1["jobs"][0], 'Summary:\n{"dispositions": {}, "new": [{"severity": "Blocker", "file": "app.py", "line": 1, "summary": "real bug"}]}\nEnd.')
        # Reviewer 2 returns trailing-comma broken JSON -> MUST hard-reject (exit 40), NEVER pass!
        self.write_reply(s1["jobs"][1], '```json\n{"dispositions": {}, "new": [{"severity": "Blocker", "file": "app.py", "line": 1, "summary": "dropped"},]}\n```')
        _, er = self.loop("ingest", "--run", run_id, expected_rc=40)
        self.assertEqual(er["ingested"][0]["verdict"], "fail")
        self.assertEqual(er["ingested"][0]["added_findings"], ["F1-1"])
        self.assertEqual(er["rejected"][0]["slot"], "reviewer_2")

        # 2nd reject on reviewer_2 -> TIER2_SCHEMA_HALT persists even if `next` is called!
        self.write_reply(er["next"]["jobs"][0], "still broken")
        self.loop("ingest", "--run", run_id, expected_rc=20)
        _, nxt = self.loop("next", "--run", run_id, expected_rc=20)
        self.assertEqual(nxt["action"], "TIER2_SCHEMA_HALT")

    def test_03_b3_hook_modified_tree_requires_reset_and_rereview_and_b4_per_check_mutation(self) -> None:
        """Codex B3 (no unreviewed hook archive) + Codex B4 (mid-batch check mutation caught immediately)."""
        tdir = self.create_task("11-23-hook")
        _, r1 = self.loop("start", "--task-dir", tdir, "--owner-thread", "th1", "--orchestrator-family", "gemini", expected_rc=0)
        run_id = r1["run_id"]
        (self.repo / "app.py").write_text("x = 1\n", encoding="utf-8")

        # B4: Check 1 mutates app.py, Check 2 restores it -> Check 1 MUST trigger CHECK_MUTATED_WORKTREE immediately!
        _, mc = self.loop(
            "snapshot", "--run", run_id, "--actor-family", "gemini",
            "--check", "echo '# mut' >> app.py", "--check", "git checkout -- app.py", expected_rc=0,
        )
        self.assertEqual(mc["action"], "FIX_CHECKS")
        self.assertEqual(mc["reason"], "CHECK_MUTATED_WORKTREE")
        (self.repo / "app.py").write_text("x = 1\n", encoding="utf-8")

        _, s1 = self.loop("snapshot", "--run", run_id, "--actor-family", "gemini", "--check", "python3 -c 'assert True'", expected_rc=0)
        for j in s1["jobs"]:
            self.write_reply(j, '```json\n{"dispositions": {}, "new": []}\n```')
        self.loop("ingest", "--run", run_id, expected_rc=0)

        # Hook mutates app.py -> HOOK_MODIFIED_TREE stops before archive; approve hook-tree is rejected!
        hook = self.repo / ".git" / "hooks" / "pre-commit"
        hook.write_text("#!/bin/sh\necho '# formatted' >> app.py\ngit add app.py\n", encoding="utf-8")
        hook.chmod(0o755)
        _, ft1 = self.loop("finish-task", "--run", run_id, "--title", "feat: h", "--summary", "s", expected_rc=20)
        self.assertEqual(ft1["reason"], "HOOK_MODIFIED_TREE")
        self.assertTrue((self.repo / tdir).exists())
        self.loop("approve", "--run", run_id, "--target", f"hook-tree:{ft1['work_sha']}", "--user-said", "skip", expected_rc=20)
        hook.unlink()

        # Proper recovery: reset to base_sha, re-snapshot (verifies & reviews hook edits), then finish-task succeeds!
        run_git(self.repo, "reset", "--mixed", ft1["base_sha"])
        _, s2 = self.loop("snapshot", "--run", run_id, "--actor-family", "gemini", expected_rc=0)
        self.assertEqual(s2["action"], "REVIEW")
        for j in s2["jobs"]:
            self.write_reply(j, '```json\n{"dispositions": {}, "new": []}\n```')
        self.loop("ingest", "--run", run_id, expected_rc=0)
        _, ft2 = self.loop("finish-task", "--run", run_id, "--title", "feat: h", "--summary", "s", expected_rc=0)
        self.assertEqual(ft2["action"], "FINISH_RUN")

    def test_04_b2_multi_task_unique_paths_and_i2_authorized_scope_and_crash_recovery(self) -> None:
        """Codex B2 unique task_uid paths + I2 authorized task_dir guard + Opus I1 staged crash + Codex I4 archive commit crash."""
        d1 = self.create_task("11-23-t1")
        d2 = self.create_task("11-23-t2")
        d3 = self.create_task("11-23-unauth")
        run_git(self.repo, "add", d3)
        run_git(self.repo, "commit", "-m", "existing unrelated task")

        _, r1 = self.loop("start", "--task-dir", d1, "--queue", d2, "--max-tasks", "2", "--owner-thread", "th1", "--orchestrator-family", "gemini", expected_rc=0)
        run_id = r1["run_id"]

        # I2: modifying unauthorized task dir after start is rejected on snapshot
        (self.repo / d3 / "prd.md").write_text("sneaky edit\n", encoding="utf-8")
        (self.repo / "app.py").write_text("v = 1\n", encoding="utf-8")
        _, ua = self.loop("snapshot", "--run", run_id, "--actor-family", "gemini", "--no-checks-reason", "t", expected_rc=20)
        self.assertEqual(ua["reason"], "UNAUTHORIZED_TASK_DIR_MODIFIED")
        run_git(self.repo, "checkout", "--", d3)

        _, s1 = self.loop("snapshot", "--run", run_id, "--actor-family", "gemini", "--no-checks-reason", "t", expected_rc=0)
        for j in s1["jobs"]:
            self.write_reply(j, '```json\n{"dispositions": {}, "new": []}\n```')
        self.loop("ingest", "--run", run_id, expected_rc=0)

        # Simulate Opus I1 crash (staged index before commit) + Codex I4 crash (archive moved on disk, auto-commit failed)
        run_git(self.repo, "add", "-A")
        (self.repo / ".trellis" / ".fail-archive-commit").write_text("1", encoding="utf-8")
        _, ar_fail = self.loop("finish-task", "--run", run_id, "--title", "feat: t1", "--summary", "done t1", expected_rc=20)
        self.assertEqual(ar_fail["reason"], "ARCHIVE_FAILED")
        (self.repo / ".trellis" / ".fail-archive-commit").unlink()
        # Retry finish-task recovers both the staged-index work commit AND the half-finished archive move!
        _, ft1 = self.loop("finish-task", "--run", run_id, expected_rc=0)
        self.assertEqual(ft1["action"], "START_NEXT")

        # I2: start --run rejects unauthorized d3; accepts queued d2 with unique t2 job/reply paths (B2)
        self.loop("start", "--run", run_id, "--task-dir", d3, expected_rc=20)
        self.loop("start", "--run", run_id, "--task-dir", d2, expected_rc=0)
        (self.repo / "app.py").write_text("v = 2\n", encoding="utf-8")
        _, s2 = self.loop("snapshot", "--run", run_id, "--actor-family", "gemini", "--no-checks-reason", "t", expected_rc=0)
        self.assertNotEqual(s1["jobs"][0]["reply_path"], s2["jobs"][0]["reply_path"])
        # Only reviewer_1 replies on Task 2 -> Task 1's reply CANNOT be ingested for reviewer_2!
        self.write_reply(s2["jobs"][0], '```json\n{"dispositions": {}, "new": []}\n```')
        _, aw = self.loop("ingest", "--run", run_id, expected_rc=0)
        self.assertEqual(aw["action"], "AWAIT_REPLIES")
        self.assertIn("prompt_path", aw["pending_jobs"][0])  # I8 recovery metadata

    def test_05_d1_quota_null_and_expired_isolation_and_sleep_wake(self) -> None:
        """D1 + Codex I7: null entries and expired sibling resetsAt do not poison healthy/waiting siblings."""
        tdir = self.create_task("11-23-q")
        expired = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=600)).isoformat(timespec="seconds")
        future = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=1800)).isoformat(timespec="seconds")
        # codex has: null entry, expired account, AND valid future-waiting account -> must SLEEP (not HALT!)
        self.set_quota(make_quota_json(codex_5h=2.0, reset_offset_s=-600, extra_entries=[
            None,
            {"provider": "codex", "kind": "subscription", "user": "x2", "windows": [
                {"name": "5 hours", "remaining": 2.0, "resetsAt": future},
                {"name": "7 days", "remaining": 80.0, "resetsAt": future},
            ]},
        ]))
        _, r1 = self.loop("start", "--task-dir", tdir, "--owner-thread", "th1", "--orchestrator-family", "gemini", expected_rc=0)
        run_id = r1["run_id"]
        (self.repo / "app.py").write_text("q = 1\n", encoding="utf-8")
        _, slp = self.loop("snapshot", "--run", run_id, "--actor-family", "gemini", "--no-checks-reason", "t", expected_rc=10)
        self.assertEqual(slp["action"], "SLEEP")
        gen = slp["generation"]

        # Wake with same resetAt -> spin guard HALTs; restore quota -> resumes cleanly
        _, spin = self.loop("wake", "--run", run_id, "--gen", str(gen), "--owner-thread", "th1", expected_rc=20)
        self.assertEqual(spin["gate"]["reason"], "REPEATED_RESET_AT_SPIN_GUARD")
        self.set_quota(make_quota_json())
        _, res = self.loop("next", "--run", run_id, expected_rc=0)
        self.assertEqual(res["action"], "REVIEW")
        _, noop = self.loop("wake", "--run", run_id, "--gen", str(gen), "--owner-thread", "th1", expected_rc=0)
        self.assertEqual(noop["action"], "STALE_NOOP")

    def test_06_b5_heterogeneity_config_and_planner_override_and_2a_p2_dispute(self) -> None:
        """Codex B5 (config target validation + planner override self-review block) + 2A + Codex I1 (no dispute bypass)."""
        tdir = self.create_task("11-23-het", with_design=True)
        # B5: Gemini orchestrates & writes plan, Claude implements, reviewers=gpt,gemini; overriding orchestrator to gpt must NOT let gemini self-review P2!
        _, h = self.loop(
            "start", "--task-dir", tdir, "--owner-thread", "th1", "--orchestrator-family", "gemini",
            "--implementer", "delegate:claude", "--reviewers", "gpt,gemini",
            "--override-target", "orchestrator=codex:gpt-6.2-sol", "--risk", "high", expected_rc=20,
        )
        self.assertEqual(h["reason"], "HETEROGENEITY_VIOLATION")

        # B5: Mislabeled config target with group/* is rejected
        bad_cfg = self.base_cfg()
        bad_cfg["families"]["gpt"]["t3_target"]["model"] = "group/mixed"
        bad_cfg_p = Path(self._tmp.name) / "bad_roles.json"
        bad_cfg_p.write_text(json.dumps(bad_cfg), encoding="utf-8")
        _, h2 = self.loop("start", "--task-dir", tdir, "--owner-thread", "th1", "--orchestrator-family", "gemini", "--config", str(bad_cfg_p), expected_rc=20)
        self.assertEqual(h2["reason"], "INVALID_OR_MISMATCHED_CONFIG_TARGET")

        # Plan rechecks are independent from the bounded revision round.
        _, r1 = self.loop("start", "--task-dir", tdir, "--owner-thread", "th1", "--orchestrator-family", "gemini", expected_rc=0)
        run_id = r1["run_id"]
        self.assertEqual(len(r1["jobs"]), 2)
        self.write_reply(r1["jobs"][0], '{"new": [{"severity": "Important", "file": "design.md", "line": 1, "summary": "risk"}]}')
        self.write_reply(r1["jobs"][1], PASS)
        _, revise = self.loop("ingest", "--run", run_id, expected_rc=0)
        self.assertEqual(revise["action"], "REVISE_PLAN")
        _, plan_dispute = self.loop("dispute", "--run", run_id, "--id", "P1-1", "--evidence", "proof", expected_rc=0)
        self.assertEqual(plan_dispute["jobs"][0]["scope"], "recheck")
        self.write_reply(plan_dispute["jobs"][0], '{"dispositions": {"P1-1": {"status": "still_open", "evidence": "rollback absent"}}}')
        _, plan_halt = self.loop("ingest", "--run", run_id, expected_rc=20)
        self.assertEqual(plan_halt["action"], "TIER2_DISPUTE")
        self.assertEqual(plan_halt["approval_targets"], ["dispute:P1-1"])
        self.assertEqual(plan_halt["rework_targets"], ["rework:P1-1"])
        self.assertEqual(self.snapshot(run_id, expected_rc=20)["reason"], "P2_PLAN_REVIEW_INCOMPLETE")
        _, plan_rework = self.loop("approve", "--run", run_id, "--target", "rework:P1-1", "--user-said", "revise it", expected_rc=0)
        self.assertEqual(plan_rework["action"], "REVISE_PLAN")
        (self.repo / tdir / "design.md").write_text("# Design\nRestore the previous version.\n")
        _, delta = self.loop("next", "--run", run_id, expected_rc=0)
        self.assertEqual([(j["scope"], j["required_ids"]) for j in delta["jobs"]], [("delta", ["P1-1"])])
        self.assertIn("Last still_open note: rollback absent", Path(delta["jobs"][0]["prompt_path"]).read_text())
        self.write_reply(delta["jobs"][0], '{"dispositions": {"P1-1": {"status": "fixed", "evidence": "rollback specified"}}}')
        _, impl = self.loop("ingest", "--run", run_id, expected_rc=0)
        self.assertEqual(impl["action"], "IMPLEMENT")

        (self.repo / "app.py").write_text("fixed = 1\n", encoding="utf-8")
        _, s1 = self.loop("snapshot", "--run", run_id, "--actor-family", "gemini", "--no-checks-reason", "t", expected_rc=0)
        self.assertEqual(s1["jobs"][0]["required_ids"], [])
        self.write_reply(s1["jobs"][0], '{"new": [{"severity": "Important", "file": "app.py", "line": 1, "summary": "missing behavior"}]}')
        self.write_reply(s1["jobs"][1], PASS)
        self.loop("ingest", "--run", run_id, expected_rc=0)

        _, dp = self.loop("dispute", "--run", run_id, "--id", "F1-1", "--evidence", "proof", expected_rc=0)
        # I1: cannot bypass active dispute recheck via new snapshot!
        (self.repo / "app.py").write_text("fixed = 2\n", encoding="utf-8")
        self.loop("snapshot", "--run", run_id, "--actor-family", "gemini", "--no-checks-reason", "t", expected_rc=20)
        (self.repo / "app.py").write_text("fixed = 1\n", encoding="utf-8")

        self.write_reply(dp["jobs"][0], '{"dispositions": {"F1-1": {"status": "still_open", "evidence": "still no"}}}')
        _, t2 = self.loop("ingest", "--run", run_id, expected_rc=20)
        self.assertEqual(t2["action"], "TIER2_DISPUTE")
        # I1: cannot bypass recheck_failed via snapshot until human approves rework:<id> or dispute:<id>
        (self.repo / "app.py").write_text("fixed = 2\n", encoding="utf-8")
        self.loop("snapshot", "--run", run_id, "--actor-family", "gemini", "--no-checks-reason", "t", expected_rc=20)
        _, rw = self.loop("approve", "--run", run_id, "--target", "rework:F1-1", "--user-said", "fix it", expected_rc=0)
        self.assertEqual(rw["action"], "REWORK")
        _, s2 = self.loop("snapshot", "--run", run_id, "--actor-family", "gemini", "--no-checks-reason", "t", expected_rc=0)
        self.assertEqual(s2["round"], 2)

    def test_07_session_auto_commit_quoted_false_and_multi_task_halt_and_round_clamp(self) -> None:
        """Codex I5 quoted 'false' + Opus I2 / Codex I6 multi-task dirty halt + Codex I9 3-round hard clamp."""
        (self.repo / ".trellis" / "config.yaml").write_text('session_auto_commit: "false"\n', encoding="utf-8")
        run_git(self.repo, "add", ".trellis/config.yaml")
        run_git(self.repo, "commit", "-m", "quoted false auto commit")
        d1 = self.create_task("11-23-m1")
        d2 = self.create_task("11-23-m2")

        # I9: config with max_code_review_rounds=5 is clamped to 3
        hi_cfg = self.base_cfg()
        hi_cfg["review_policy"]["max_code_review_rounds"] = 5
        hi_p = Path(self._tmp.name) / "hi_roles.json"
        hi_p.write_text(json.dumps(hi_cfg), encoding="utf-8")

        _, r1 = self.loop("start", "--task-dir", d1, "--queue", d2, "--max-tasks", "2", "--owner-thread", "th1", "--orchestrator-family", "gemini", "--config", str(hi_p), expected_rc=0)
        run_id = r1["run_id"]
        st = json.loads((self.repo / ".trellis" / ".runtime" / "dev-loop" / "runs" / f"{run_id}.json").read_text())
        self.assertEqual(st["review_policy"]["max_code_review_rounds"], 3)

        (self.repo / "app.py").write_text("m = 1\n", encoding="utf-8")
        _, s1 = self.loop("snapshot", "--run", run_id, "--actor-family", "gemini", "--no-checks-reason", "t", expected_rc=0)
        for j in s1["jobs"]:
            self.write_reply(j, '```json\n{"dispositions": {}, "new": []}\n```')
        self.loop("ingest", "--run", run_id, expected_rc=0)
        # Finish Task 1 with quoted "false": archive/journal stay uncommitted -> halts cleanly with TIER2_COMMIT_TRELLIS_BEFORE_NEXT!
        _, ft1 = self.loop("finish-task", "--run", run_id, "--title", "feat: m1", "--summary", "s1", expected_rc=20)
        self.assertEqual(ft1["action"], "TIER2_COMMIT_TRELLIS_BEFORE_NEXT")
        # Once user commits .trellis/ metadata, `next` returns START_NEXT and Task 2 starts cleanly!
        run_git(self.repo, "add", "-A", ".trellis")
        run_git(self.repo, "commit", "-m", "manual trellis commit")
        _, nxt = self.loop("next", "--run", run_id, expected_rc=0)
        self.assertEqual(nxt["action"], "START_NEXT")

    def test_08_d2_coverage_tamper_sensitive_globs_and_relay_balance(self) -> None:
        """D2 per-slot coverage + tamper exit 30 + sensitive glob precision (author.py vs auth/login.py) + relay balance."""
        tdir = self.create_task("11-23-d2sec")
        self.set_quota(make_quota_json(extra_entries=[
            {"provider": "relay1", "kind": "balance", "error": "timeout"},
            {"provider": "relay1", "kind": "balance", "balance": "$12.50"},
        ]))
        _, r1 = self.loop(
            "start", "--task-dir", tdir, "--owner-thread", "th1", "--orchestrator-family", "gemini",
            "--override-source", "reviewer_1=relay1:balance", expected_rc=0,
        )
        run_id = r1["run_id"]
        (self.repo / "author.py").write_text("ok = 1\n", encoding="utf-8")
        (self.repo / "auth").mkdir()
        (self.repo / "auth" / "login.py").write_text("ok = 1\n", encoding="utf-8")
        _, s1 = self.loop("snapshot", "--run", run_id, "--actor-family", "gemini", "--check", "python3 -c 'import author'", expected_rc=0)
        cand = s1["candidate_tree"]

        # Tamper during review -> exit 30
        (self.repo / "author.py").write_text("tampered = 1\n", encoding="utf-8")
        self.write_reply(s1["jobs"][0], '```json\n{"dispositions": {}, "new": []}\n```')
        self.loop("ingest", "--run", run_id, expected_rc=30)
        (self.repo / "author.py").write_text("ok = 1\n", encoding="utf-8")

        # Re-snapshot (monotonic check auto-runs), only reviewer_1 replies with F1-1; reviewer_2 misses R1
        _, s1b = self.loop("snapshot", "--run", run_id, "--actor-family", "gemini", expected_rc=0)
        self.assertEqual(s1b["round"], 1)
        self.assertEqual(s1b["candidate_tree"], cand)
        self.write_reply(s1b["jobs"][0], '```json\n{"dispositions": {}, "new": [{"severity": "Important", "file": "author.py", "line": 1, "summary": "fix"}]}\n```')
        self.loop("ingest", "--run", run_id, expected_rc=0)

        # R2 snapshot: reviewer_1 gets delta, reviewer_2 (missed R1) gets FULL base..T2!
        (self.repo / "author.py").write_text("ok = 2\n", encoding="utf-8")
        _, s2 = self.loop("snapshot", "--run", run_id, "--actor-family", "gemini", expected_rc=0)
        self.assertEqual(s2["round"], 2)
        by_slot = {j["slot"]: j for j in s2["jobs"]}
        self.assertEqual(by_slot["reviewer_1"]["scope"], "delta")
        self.assertEqual(by_slot["reviewer_2"]["scope"], "full")
        self.write_reply(by_slot["reviewer_1"], '```json\n{"dispositions": {"F1-1": {"status": "fixed", "evidence": "ok"}}, "new": []}\n```')
        self.write_reply(by_slot["reviewer_2"], '```json\n{"dispositions": {}, "new": []}\n```')
        _, sens = self.loop("ingest", "--run", run_id, expected_rc=20)
        self.assertEqual(sens["action"], "TIER2_SENSITIVE")
        self.assertEqual(sens["sensitive_hits"], ["auth/login.py"])  # author.py NOT matched!
        _, ap = self.loop("approve", "--run", run_id, "--target", sens["approval_target"], "--user-said", "ok", expected_rc=0)
        self.assertEqual(ap["action"], "FINISH_TASK")

    def test_09_r2_all_regressions(self) -> None:
        """Opus R2 (R3 hook recovery) + Codex R2 (new:null, P2 schema halt persist, safe index check, narrow archive, old journal recovery, state upgrade, stats dedupe)."""
        tdir = self.create_task("11-23-r2", with_design=True)
        _, r1 = self.loop("start", "--task-dir", tdir, "--owner-thread", "th1", "--orchestrator-family", "gemini", expected_rc=0)
        run_id = r1["run_id"]
        self.assertIn("client_request_id", r1["jobs"][0])

        # B1: explicit {"verdict": "fail", "new": null} must hard-reject (exit 40), NEVER pass!
        self.write_reply(r1["jobs"][0], '```json\n{"verdict": "fail", "new": null}\n```')
        self.write_reply(r1["jobs"][1], PASS)
        _, er1 = self.loop("ingest", "--run", run_id, expected_rc=40)
        # 2nd reject triggers persistent schema_halted; editing design.md + calling next MUST still halt!
        self.write_reply(er1["next"]["jobs"][0], '```json\n{"verdict": "fail", "dispositions": null}\n```')
        self.loop("ingest", "--run", run_id, expected_rc=20)
        (self.repo / tdir / "design.md").write_text("# Edited design\n", encoding="utf-8")
        _, halted = self.loop("next", "--run", run_id, expected_rc=20)
        self.assertEqual(halted["action"], "TIER2_SCHEMA_HALT")
        # Opus R3: human approve schema:<slot> clears P2 schema halt and re-dispatches cleanly without abort!
        _, cleared = self.loop("approve", "--run", run_id, "--target", "schema:reviewer_1", "--user-said", "retry p2", expected_rc=0)
        self.assertEqual(cleared["action"], "REVIEW")
        self.assertEqual(cleared["mode"], "plan")
        self.loop("finish-run", "--run", run_id, "--abort", expected_rc=0)
        shutil.rmtree(self.repo / tdir)

        # Round 3 convergence -> HOOK_MODIFIED_TREE -> reset -> snapshot must NOT dead-end!
        # Also test legacy v3 state upgrade (missing task_uid/task_seq), safe staged index tamper, old journal commit recovery, stats dedupe
        tdir2 = self.create_task("11-23-r3hook")
        cfg_1r = self.base_cfg()
        cfg_1r["review_policy"]["max_code_review_rounds"] = 1
        cfg_p = Path(self._tmp.name) / "one_round.json"
        cfg_p.write_text(json.dumps(cfg_1r), encoding="utf-8")
        _, r2 = self.loop("start", "--task-dir", tdir2, "--owner-thread", "th1", "--orchestrator-family", "gemini", "--config", str(cfg_p), expected_rc=0)
        rid2 = r2["run_id"]

        # Strip task_uid/task_seq from state to simulate upgrading an in-flight v3 run
        sp = self.repo / ".trellis" / ".runtime" / "dev-loop" / "runs" / f"{rid2}.json"
        st = json.loads(sp.read_text(encoding="utf-8"))
        st.pop("task_seq", None)
        st["task"].pop("task_uid", None)
        sp.write_text(json.dumps(st, indent=2), encoding="utf-8")

        (self.repo / "app.py").write_text("h = 1\n", encoding="utf-8")
        _, s1 = self.loop("snapshot", "--run", rid2, "--actor-family", "gemini", "--no-checks-reason", "t", expected_rc=0)
        for j in s1["jobs"]:
            self.write_reply(j, '```json\n{"dispositions": {}, "new": []}\n```')
        self.loop("ingest", "--run", rid2, expected_rc=0)

        # Codex I3: unrelated index-only staged edit -> TAMPERED_WORKTREE without wiping the staged index!
        (self.repo / "app.py").write_text("index_only = 999\n", encoding="utf-8")
        run_git(self.repo, "add", "app.py")
        (self.repo / "app.py").write_text("h = 1\n", encoding="utf-8")
        self.loop("finish-task", "--run", rid2, "--title", "feat: r3", "--summary", "s", expected_rc=30)
        self.assertIn("index_only = 999", run_git(self.repo, "show", ":app.py").stdout)
        run_git(self.repo, "reset", "-q", "--mixed", "HEAD")

        # Opus R2: hook mutates on max round (round 1 of 1) -> reset -> snapshot succeeds (doesn't hit MAX_ROUNDS_EXCEEDED!)
        hook = self.repo / ".git" / "hooks" / "pre-commit"
        hook.write_text("#!/bin/sh\necho '# fmt' >> app.py\ngit add app.py\n", encoding="utf-8")
        hook.chmod(0o755)
        _, ft_h = self.loop("finish-task", "--run", rid2, "--title", "feat: r3", "--summary", "s", expected_rc=20)
        self.assertEqual(ft_h["reason"], "HOOK_MODIFIED_TREE")
        hook.unlink()
        run_git(self.repo, "reset", "--mixed", ft_h["base_sha"])
        _, s_rec = self.loop("snapshot", "--run", rid2, "--actor-family", "gemini", "--no-checks-reason", "t", expected_rc=0)
        self.assertEqual(s_rec["action"], "REVIEW")
        for j in s_rec["jobs"]:
            self.write_reply(j, '```json\n{"dispositions": {}, "new": []}\n```')
        self.loop("ingest", "--run", rid2, expected_rc=0)

        # Old Trellis journal writes journal+index then fails auto-commit -> retry commits workspace WITHOUT duplicating session!
        (self.repo / ".trellis" / ".fail-journal-commit").write_text("1", encoding="utf-8")
        self.loop("finish-task", "--run", rid2, "--title", "feat: r3", "--summary", "s", expected_rc=20)
        (self.repo / ".trellis" / ".fail-journal-commit").unlink()
        _, ft_ok = self.loop("finish-task", "--run", rid2, expected_rc=0)
        self.assertEqual(ft_ok["action"], "FINISH_RUN")
        self.assertEqual((self.repo / ".trellis" / "workspace" / "journal-1.md").read_text().count("## feat: r3"), 1)

        # Codex I10: even if stats_written flipped back to False after crash, stats.jsonl dedupes by (run_id, slot)!
        self.loop("finish-run", "--run", rid2, expected_rc=0)
        st2 = json.loads(sp.read_text(encoding="utf-8"))
        st2["stats_written"] = False
        sp.write_text(json.dumps(st2, indent=2), encoding="utf-8")
        self.loop("finish-run", "--run", rid2, expected_rc=0)
        rows = [json.loads(l) for l in (self.repo / ".trellis" / ".runtime" / "dev-loop" / "stats.jsonl").read_text().splitlines() if l.strip()]
        rid2_rows = [r for r in rows if r.get("run_id") == rid2]
        self.assertEqual(len(rid2_rows), 2)


    def test_10_p2_requires_implement_md_for_design_and_high_risk(self) -> None:
        for risk, with_design in (("normal", True), ("high", False)):
            with self.subTest(risk=risk):
                tdir = self.create_task("11-24-plan", with_design=with_design)
                (self.repo / tdir / "implement.md").unlink(missing_ok=True)
                result = self.start(tdir, "--risk", risk, expected_rc=20)
                self.assertEqual(result["reason"], "PLAN_INCOMPLETE")
                self.assertEqual(result["missing"], ["implement.md"])
                (self.repo / tdir / "design.md").unlink(missing_ok=True)

    def test_11_p2_bounded_revision_retry_and_waiver_stamp(self) -> None:
        tdir = self.create_task("11-24-p2", with_design=True)
        plan = self.repo / tdir
        metadata = plan / "task.json"
        metadata.write_text('{"status": "planning"}')
        r1 = self.start(tdir)
        run_id = r1["run_id"]
        self.assertEqual(self.snapshot(run_id, expected_rc=20)["reason"], "P2_PLAN_REVIEW_INCOMPLETE")
        j1, j2 = r1["jobs"]
        self.write_reply(j1, '{"new": [{"file": "design.md", "summary": "missing rollback"}]}')
        self.write_reply(j2, PASS)
        _, revise = self.loop("ingest", "--run", run_id, expected_rc=0)
        self.assertEqual(revise["action"], "REVISE_PLAN")
        state_path = self.state_path(run_id)
        before = json.loads(state_path.read_text())["task"]
        fp = before["slots"][j1["slot"]]["p2_fp"]
        subprocess.run([sys.executable, ".trellis/scripts/task.py", "start", tdir], cwd=self.repo,
                       env={**os.environ, "TRELLIS_CONTEXT_ID": "th1"}, check=True)
        self.assertEqual(json.loads(metadata.read_text())["status"], "in_progress")
        _, still_revise = self.loop("next", "--run", run_id, expected_rc=0)
        self.assertEqual(still_revise["action"], "REVISE_PLAN")
        self.assertEqual(self.snapshot(run_id, expected_rc=20)["reason"], "P2_PLAN_REVIEW_INCOMPLETE")

        (plan / "implement.md").write_text("# Revised plan\nTest rollback after migration.\n")
        _, delta = self.loop("next", "--run", run_id, expected_rc=0)
        self.assertEqual([(j["slot"], j["scope"], j["required_ids"]) for j in delta["jobs"]],
                         [(j1["slot"], "delta", ["P1-1"])])
        state = json.loads(state_path.read_text())
        self.assertNotEqual(state["task"]["jobs"][delta["jobs"][0]["job_id"]]["fingerprint"], fp)
        self.write_reply(delta["jobs"][0], "invalid reply")
        self.set_quota(make_quota_json(codex_5h=1.0))
        _, rejected = self.loop("ingest", "--run", run_id, expected_rc=10)
        self.assertEqual(rejected["next"]["action"], "SLEEP")
        slept = json.loads(state_path.read_text())
        self.assertEqual(slept["task"]["slots"][j1["slot"]]["p2_round"], 1)
        self.set_quota(make_quota_json())
        _, retry = self.loop("wake", "--run", run_id, "--gen", str(slept["pause"]["generation"]),
                             "--owner-thread", "th1", expected_rc=0)
        self.assertEqual(len(retry["jobs"]), 1)
        self.assertEqual(retry["jobs"][0]["scope"], "delta")
        self.write_reply(retry["jobs"][0], '{"dispositions": {"P1-1": {"status": "still_open", "evidence": "no restore command"}}}')
        _, unresolved = self.loop("ingest", "--run", run_id, expected_rc=20)
        self.assertEqual(unresolved["action"], "TIER2_PLAN_UNRESOLVED")
        self.assertEqual(unresolved["approval_targets"], ["dispute:P1-1"])
        self.assertEqual(self.snapshot(run_id, expected_rc=20)["reason"], "P2_PLAN_REVIEW_INCOMPLETE")
        _, approved = self.loop("approve", "--run", run_id, "--target", "dispute:P1-1", "--user-said", "accept risk", expected_rc=0)
        self.assertEqual(approved["action"], "IMPLEMENT")
        (self.repo / "app.py").write_text("implemented = True\n")
        for job in self.snapshot(run_id)["jobs"]:
            self.assertEqual(job["required_ids"], [])
            self.write_reply(job, PASS)
        self.loop("ingest", "--run", run_id, expected_rc=0)
        _, done = self.loop("finish-task", "--run", run_id, "--title", "feat: plan", "--summary", "tested", expected_rc=0)
        msg = run_git(self.repo, "show", "-s", "--format=%B", done["finished_task"]["work_sha"]).stdout
        self.assertIn("rounds=1 waived=P1-1", msg)

    def test_12_delegate_normal_p2_clamps_high_risk_stays_strict(self) -> None:
        tdir = self.create_task("11-24-delegate", with_design=True)
        flags = ("--implementer", "delegate:claude", "--reviewers", "gpt,gemini")
        high = self.start(tdir, *flags, "--risk", "high", expected_rc=20)
        self.assertEqual(high["reason"], "HETEROGENEITY_VIOLATION")
        normal = self.start(tdir, *flags)
        self.assertEqual(normal["mode"], "plan")
        self.assertEqual([j["slot"] for j in normal["jobs"]], ["reviewer_1"])
        self.loop("finish-run", "--run", normal["run_id"], "--abort", expected_rc=0)
        high_with_two = self.start(tdir, "--risk", "high")
        self.assertEqual(len(high_with_two["jobs"]), 2)
        self.assertEqual(high_with_two["jobs"][0]["target"]["options"]["reasoningEffort"], "high")

    def test_13_expired_p2_can_ingest_but_cannot_dispatch_revision_or_review(self) -> None:
        tdir = self.create_task("11-24-plan-deadline", with_design=True)
        r1 = self.start(tdir)
        run_id = r1["run_id"]
        self.set_deadline(run_id, -1)
        _, await_replies = self.loop("next", "--run", run_id, expected_rc=0)
        self.assertEqual(await_replies["action"], "AWAIT_REPLIES")
        self.write_reply(r1["jobs"][0], '{"new": [{"file": "design.md", "summary": "missing rollback"}]}')
        self.write_reply(r1["jobs"][1], PASS)
        _, revise = self.loop("ingest", "--run", run_id, expected_rc=20)
        self.assertEqual(revise["reason"], "WALL_TIME_EXCEEDED")
        self.assertEqual(len(revise["ingested"]), 2)
        (self.repo / tdir / "implement.md").write_text("# Revised plan\nRestore backup.\n")
        for flags in (("--peek",), ()):
            _, review = self.loop("next", "--run", run_id, *flags, expected_rc=20)
            self.assertEqual(review["reason"], "WALL_TIME_EXCEEDED")
        self.loop("finish-run", "--run", run_id, "--abort", expected_rc=0)

    def test_14_deadline_grace_is_task_local_and_expired_run_can_finish(self) -> None:
        tdir, queued = self.create_task("11-24-overnight"), self.create_task("11-24-queued")
        run_id = self.start(tdir, "--queue", queued, "--max-tasks", "2")["run_id"]
        self.set_deadline(run_id, -1)
        _, implement = self.loop("next", "--run", run_id, "--peek", expected_rc=20)
        self.assertEqual(implement["reason"], "WALL_TIME_EXCEEDED")
        self.set_deadline(run_id, 1)
        (self.repo / "auth").mkdir()
        (self.repo / "auth" / "session.py").write_text("active = True\n")
        review = self.snapshot(run_id)
        run_deadline = self.set_deadline(run_id, -1)
        self.write_reply(review["jobs"][0], '{"new": [{"file": "auth/session.py", "summary": "missing check"}]}')
        _, waiting = self.loop("ingest", "--run", run_id, expected_rc=0)
        self.assertEqual(waiting["action"], "AWAIT_REPLIES")
        self.write_reply(review["jobs"][1], PASS)
        _, rework = self.loop("ingest", "--run", run_id, expected_rc=20)
        self.assertEqual(rework["reason"], "WALL_TIME_EXCEEDED")
        before = dt.datetime.now(dt.timezone.utc)
        _, sensitive = self.loop("approve", "--run", run_id, "--target", "dispute:F1-1", "--user-said", "waive", expected_rc=20)
        after = dt.datetime.now(dt.timezone.utc)
        self.assertEqual(sensitive["action"], "TIER2_SENSITIVE")
        state = json.loads(self.state_path(run_id).read_text())
        grace = dt.datetime.fromisoformat(state["task"]["approve_grace_until"])
        self.assertLessEqual(before + dt.timedelta(hours=2), grace)
        self.assertLessEqual(grace, after + dt.timedelta(hours=2))
        self.assertEqual(state["deadline_at"], run_deadline.isoformat())
        self.set_deadline(run_id, -1, grace=True)
        _, still_sensitive = self.loop("next", "--run", run_id, expected_rc=20)
        self.assertEqual(still_sensitive["action"], "TIER2_SENSITIVE")
        longer_grace = self.set_deadline(run_id, 3, grace=True)
        _, ready = self.loop("approve", "--run", run_id, "--target", sensitive["approval_target"], "--user-said", "confirmed", expected_rc=0)
        self.assertEqual(ready["action"], "FINISH_TASK")
        self.assertEqual(json.loads(self.state_path(run_id).read_text())["task"]["approve_grace_until"], longer_grace.isoformat())
        self.set_deadline(run_id, -1, grace=True)
        _, finished = self.loop("finish-task", "--run", run_id, "--title", "feat: overnight", "--summary", "verified", expected_rc=0)
        self.assertEqual(finished["action"], "FINISH_RUN")
        self.assertTrue(finished["wall_time_exceeded"])
        self.assertEqual(json.loads(self.state_path(run_id).read_text())["queue"], [queued])
        self.set_deadline(run_id, 2, grace=True)
        _, route_done = self.loop("next", "--run", run_id, "--peek", expected_rc=0)
        self.assertEqual(route_done["action"], "FINISH_RUN")
        self.assertTrue(route_done["wall_time_exceeded"])
        _, done = self.loop("finish-run", "--run", run_id, expected_rc=0)
        self.assertEqual(done["run_status"], "completed")
        self.assertFalse((self.state_path(run_id).parent.parent / "active-run.json").exists())

    def test_15_code_round_extension_is_single_use_and_tree_bound(self) -> None:
        run_id = self.start(self.create_task("11-24-extend"))["run_id"]
        app = self.repo / "app.py"
        for round_num in range(1, 4):
            app.write_text(f"round_num = {round_num}\n")
            review = self.snapshot(run_id)
            self.assertEqual(review["round"], round_num)
            self.write_reply(review["jobs"][0], '{"new": [{"file": "app.py", "summary": "missing behavior"}]}' if round_num == 1
                             else '{"dispositions": {"F1-1": {"status": "still_open", "evidence": "same issue"}}}')
            self.write_reply(review["jobs"][1], PASS)
            if round_num == 1:
                _, early = self.loop("approve", "--run", run_id, "--target", f"extend:{review['candidate_tree']}", "--user-said", "early", expected_rc=20)
                self.assertEqual(early["reason"], "EXTEND_NOT_ELIGIBLE")
            _, nxt = self.loop("ingest", "--run", run_id, expected_rc=20 if round_num == 3 else 0)
        self.assertEqual(nxt["action"], "TIER2_MAX_ROUNDS_EXCEEDED")
        self.assertEqual(nxt["waive_targets"], ["dispute:F1-1"])
        target = nxt["extend_target"]
        self.assertEqual(target, f"extend:{review['candidate_tree']}")
        approve = ("approve", "--run", run_id, "--target", target, "--user-said", "one more round")
        self.set_deadline(run_id, -1)
        app.write_text("tampered = True\n")
        _, tampered = self.loop(*approve, expected_rc=30)
        self.assertEqual(tampered["reason"], "TAMPERED_WORKTREE")
        app.write_text("round_num = 3\n")
        _, extended = self.loop(*approve, expected_rc=0)
        self.assertEqual(extended["action"], "REWORK")
        self.loop(*approve, expected_rc=20)
        app.write_text("round_num = 4\n")
        r4 = self.snapshot(run_id)
        self.assertEqual(r4["round"], 4)
        self.assertEqual(r4["jobs"][0]["scope"], "delta")
        self.assertIn("Last still_open note: same issue", Path(r4["jobs"][0]["prompt_path"]).read_text())
        for job in r4["jobs"]:
            self.write_reply(job, PASS if not job["required_ids"] else
                             '{"dispositions": {"F1-1": {"status": "still_open", "evidence": "same issue"}}}')
        _, capped = self.loop("ingest", "--run", run_id, expected_rc=20)
        self.assertEqual(capped["max_rounds"], 4)
        self.assertIsNone(capped["extend_target"])
        _, again = self.loop("approve", "--run", run_id, "--target", f"extend:{r4['candidate_tree']}", "--user-said", "again", expected_rc=20)
        self.assertEqual(again["reason"], "ROUND_EXTENSION_ALREADY_USED")

    def test_16_prompt_claims_and_reply_mtime_telemetry(self) -> None:
        run_id = self.start(self.create_task("11-24-latency"))["run_id"]
        (self.repo / "app.py").write_text("sample = True\n")
        review = self.snapshot(run_id, "--check", "true", "--attest", "Login via browser succeeded")
        j1, j2 = review["jobs"]
        prompt = Path(j1["prompt_path"]).read_text()
        self.assertIn("1/1 checks passed (`true`)", prompt)
        self.assertIn("implementer claims (unverified): Login via browser succeeded", prompt)
        self.assertIn("original failure mechanism still reproduces", prompt)
        path = self.state_path(run_id)
        state = json.loads(path.read_text())
        created = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=5)
        for job in state["task"]["jobs"].values():
            job["created_at"] = created.isoformat()
        path.write_text(json.dumps(state))

        custom = Path(self._tmp.name) / "custom-reply.md"
        custom.write_text(PASS)
        reply = Path(j1["reply_path"])
        reply.write_text(PASS)
        os.utime(reply, (created.timestamp(),) * 2)
        os.utime(custom, (created.timestamp() + 37.25,) * 2)
        self.loop("ingest", "--run", run_id, "--job", j1["job_id"], "--file", str(custom), expected_rc=0)
        self.write_reply(j2, '{"new": [{"file": "app.py", "summary": "missing check"}]}')
        os.utime(j2["reply_path"], (created.timestamp() + 3600,) * 2)
        before = dt.datetime.now(dt.timezone.utc)
        self.loop("ingest", "--run", run_id, expected_rc=0)
        after = dt.datetime.now(dt.timezone.utc)

        (self.repo / "app.py").write_text("sample = False\n")
        for job in self.snapshot(run_id)["jobs"]:
            self.write_reply(job, PASS if not job["required_ids"] else
                             '{"dispositions": {"F1-1": {"status": "fixed", "evidence": "verified"}}}')
            os.utime(job["reply_path"], (created.timestamp() - 60,) * 2)
        self.loop("ingest", "--run", run_id, expected_rc=0)
        self.loop("finish-run", "--run", run_id, "--abort", expected_rc=0)
        stats = self.state_path(run_id).parent.parent / "stats.jsonl"
        rows = {row["slot"]: row for row in map(json.loads, stats.read_text().splitlines())}
        first = rows[j1["slot"]]
        second = rows[j2["slot"]]
        self.assertEqual(first["jobs"], 2)
        self.assertAlmostEqual(first["mean_latency_s"], 37.25 / 2, delta=0.01)
        self.assertEqual(second["jobs"], 2)
        self.assertLessEqual((before - created).total_seconds() / 2 - 0.01, second["mean_latency_s"])
        self.assertLessEqual(second["mean_latency_s"], (after - created).total_seconds() / 2 + 0.01)

    def test_17_v3_in_flight_plan_reply_with_legacy_fingerprint(self) -> None:
        tdir = self.create_task("11-24-legacy-plan", with_design=True)
        plan = self.repo / tdir
        (plan / "task.json").write_text('{"status": "planning"}')
        r1 = self.start(tdir)
        run_id = r1["run_id"]
        path = self.state_path(run_id)
        state = json.loads(path.read_text())
        task = state["task"]
        legacy = hashlib.sha256()
        for name in ("prd.md", "design.md", "implement.md", "task.json"):
            legacy.update(name.encode() + b"\0" + (plan / name).read_bytes() + b"\0")
        fp = "plan-" + legacy.hexdigest()[:32]
        first, pending = r1["jobs"]
        for slot in task["slots"].values():
            del slot["p2_round"], slot["p2_fp"]
        del task["round_extensions"]
        task["slots"][first["slot"]].update(p2_done=True, active_job_id=None)
        task["p2_reviewed_fp"] = fp
        task["jobs"][first["job_id"]].update(status="ingested", fingerprint=fp)
        task["jobs"][pending["job_id"]]["fingerprint"] = fp
        path.write_text(json.dumps(state))
        self.write_reply(pending, json.dumps({"candidate_tree": fp, "new": [{"file": "design.md", "summary": "missing detail"}]}))
        _, revise = self.loop("ingest", "--run", run_id, expected_rc=0)
        self.assertEqual(revise["action"], "REVISE_PLAN")
        updated = json.loads(path.read_text())["task"]
        self.assertEqual(updated["round_extensions"], 0)
        self.assertEqual([(s["p2_round"], s["p2_fp"]) for s in updated["slots"].values()], [(1, fp), (1, fp)])

    def test_18_v3_completed_plan_review_with_dirty_code_can_be_waived(self) -> None:
        tdir = self.create_task("11-24-legacy-implementation", with_design=True)
        plan = self.repo / tdir
        metadata = plan / "task.json"
        metadata.write_text('{"status": "planning"}')
        legacy = hashlib.sha256()
        for name in ("prd.md", "design.md", "implement.md", "task.json"):
            legacy.update(name.encode() + b"\0" + (plan / name).read_bytes() + b"\0")
        fp = "plan-" + legacy.hexdigest()[:32]
        r1 = self.start(tdir)
        run_id = r1["run_id"]
        path = self.state_path(run_id)
        state = json.loads(path.read_text())
        for job in state["task"]["jobs"].values():
            job["fingerprint"] = fp
        path.write_text(json.dumps(state))
        self.write_reply(r1["jobs"][0], '{"new": [{"file": "design.md", "summary": "missing rollback"}]}')
        self.write_reply(r1["jobs"][1], PASS)
        self.loop("ingest", "--run", run_id, expected_rc=0)
        state = json.loads(path.read_text())
        for slot in state["task"]["slots"].values():
            self.assertTrue(slot["p2_done"])
            del slot["p2_round"], slot["p2_fp"]
        path.write_text(json.dumps(state))

        metadata.write_text('{"status": "in_progress"}')
        (self.repo / "app.py").write_text("implemented = True\n")
        _, halted = self.loop("next", "--run", run_id, expected_rc=20)
        self.assertEqual(halted["action"], "TIER2_PLAN_UNRESOLVED")
        self.assertEqual(halted["approval_targets"], ["dispute:P1-1"])
        _, approved = self.loop("approve", "--run", run_id, "--target", halted["approval_targets"][0],
                                "--user-said", "accept rollback risk", expected_rc=0)
        self.assertEqual(approved["action"], "IMPLEMENT")
        task = json.loads(path.read_text())["task"]
        self.assertEqual([task["slots"][s]["p2_round"] for s in task["p2_slots"]], [2, 2])
        code = self.snapshot(run_id)
        self.assertEqual(code["mode"], "code")
        for job in code["jobs"]:
            self.assertEqual(job["required_ids"], [])
            self.write_reply(job, PASS)
        _, done = self.loop("ingest", "--run", run_id, expected_rc=0)
        self.assertEqual(done["action"], "FINISH_TASK")

    def start_plan_delta(self, name: str) -> tuple[str, dict]:
        tdir = self.create_task(name, with_design=True)
        r1 = self.start(tdir)
        run_id = r1["run_id"]
        self.write_reply(r1["jobs"][0], '{"new": [{"file": "design.md", "summary": "missing rollback"}]}')
        self.write_reply(r1["jobs"][1], PASS)
        _, revise = self.loop("ingest", "--run", run_id, expected_rc=0)
        self.assertEqual(revise["action"], "REVISE_PLAN")
        (self.repo / tdir / "implement.md").write_text("# Revised plan\nReview rollback steps.\n")
        _, delta = self.loop("next", "--run", run_id, expected_rc=0)
        self.assertEqual([(j["scope"], j["required_ids"]) for j in delta["jobs"]], [("delta", ["P1-1"])])
        return run_id, delta["jobs"][0]

    def test_19_snapshot_blocks_pending_plan_delta_after_waiver(self) -> None:
        run_id, delta = self.start_plan_delta("11-24-pending-plan-delta")
        _, waived = self.loop("approve", "--run", run_id, "--target", "dispute:P1-1",
                              "--user-said", "accept risk", expected_rc=0)
        self.assertEqual(waived["action"], "AWAIT_REPLIES")
        self.assertEqual(waived["pending_jobs"], [delta])
        path = self.state_path(run_id)
        before = path.read_bytes()
        self.assertEqual(self.snapshot(run_id, expected_rc=20)["reason"], "P2_PLAN_REVIEW_INCOMPLETE")
        self.assertEqual(path.read_bytes(), before)
        self.write_reply(delta, '{"dispositions": {"P1-1": {"status": "still_open", "evidence": "missing steps"}}}')
        _, implemented = self.loop("ingest", "--run", run_id, expected_rc=0)
        self.assertEqual(implemented["action"], "IMPLEMENT")

    def test_20_snapshot_blocks_plan_schema_halt_after_waiver(self) -> None:
        run_id, delta = self.start_plan_delta("11-24-plan-schema-halt")
        self.write_reply(delta, "invalid reply")
        _, retry = self.loop("ingest", "--run", run_id, expected_rc=40)
        self.write_reply(retry["next"]["jobs"][0], "invalid reply")
        _, halt = self.loop("ingest", "--run", run_id, expected_rc=20)
        self.assertEqual(halt["action"], "TIER2_SCHEMA_HALT")
        _, waived = self.loop("approve", "--run", run_id, "--target", "dispute:P1-1",
                              "--user-said", "accept risk", expected_rc=20)
        self.assertEqual(waived["action"], "TIER2_SCHEMA_HALT")
        path = self.state_path(run_id)
        before = path.read_bytes()
        blocked = self.snapshot(run_id, expected_rc=20)
        self.assertEqual(blocked["reason"], "TIER2_SCHEMA_HALT")
        self.assertEqual(blocked["schema_halted"], waived["schema_halted"])
        self.assertEqual(path.read_bytes(), before)
        _, cleared = self.loop("approve", "--run", run_id, "--target", f"schema:{delta['slot']}",
                               "--user-said", "clear schema halt", expected_rc=0)
        self.assertEqual(cleared["action"], "IMPLEMENT")
        self.assertEqual(self.snapshot(run_id)["mode"], "code")

    def test_21_expired_dispute_preserves_round_extension_eligibility(self) -> None:
        cfg = self.base_cfg()
        cfg["review_policy"]["max_code_review_rounds"] = 1
        config = Path(self._tmp.name) / "one_round.json"
        config.write_text(json.dumps(cfg))
        run_id = self.start(self.create_task("11-24-expired-dispute"), "--config", str(config))["run_id"]
        (self.repo / "app.py").write_text("implemented = True\n")
        review = self.snapshot(run_id)
        self.write_reply(review["jobs"][0], '{"new": [{"file": "app.py", "summary": "missing behavior"}]}')
        self.write_reply(review["jobs"][1], PASS)
        _, capped = self.loop("ingest", "--run", run_id, expected_rc=20)
        self.assertEqual(capped["action"], "TIER2_MAX_ROUNDS_EXCEEDED")
        self.set_deadline(run_id, -1)
        path = self.state_path(run_id)
        before = path.read_bytes()
        finding = json.loads(before)["task"]["findings"][0]
        self.assertEqual((finding["status"], finding["dispute_count"]), ("open", 0))
        _, denied = self.loop("dispute", "--run", run_id, "--id", "F1-1", "--evidence", "proof", expected_rc=20)
        self.assertEqual(denied["reason"], "WALL_TIME_EXCEEDED")
        self.assertEqual(path.read_bytes(), before)
        _, extended = self.loop("approve", "--run", run_id, "--target", capped["extend_target"],
                                "--user-said", "one more round", expected_rc=0)
        self.assertEqual(extended["action"], "REWORK")

    def test_22_expired_snapshot_leaves_candidate_state_and_checks_untouched(self) -> None:
        run_id = self.start(self.create_task("11-24-expired-snapshot"))["run_id"]
        app = self.repo / "app.py"
        app.write_text("version = 1\n")
        review = self.snapshot(run_id)
        for job in review["jobs"]:
            self.write_reply(job, PASS)
        self.loop("ingest", "--run", run_id, expected_rc=0)
        app.write_text("version = 2\n")
        self.set_deadline(run_id, -1)
        path = self.state_path(run_id)
        before = path.read_bytes()
        marker = path.parent.parent / "check-ran"
        blocked = self.snapshot(run_id, "--check", "touch .trellis/.runtime/dev-loop/check-ran", expected_rc=20)
        self.assertEqual(blocked["reason"], "WALL_TIME_EXCEEDED")
        self.assertFalse(marker.exists(), "expired snapshot ran a check")
        self.assertEqual(path.read_bytes(), before)

    def test_23_schema_approvals_clear_dual_halts_one_slot_at_a_time(self) -> None:
        r1 = self.start(self.create_task("11-24-dual-schema-halt", with_design=True))
        run_id = r1["run_id"]
        for job in r1["jobs"]:
            self.write_reply(job, "invalid reply")
        _, retry = self.loop("ingest", "--run", run_id, expected_rc=40)
        for job in retry["next"]["jobs"]:
            self.write_reply(job, "invalid reply")
        _, halt = self.loop("ingest", "--run", run_id, expected_rc=20)
        self.assertEqual(halt["action"], "TIER2_SCHEMA_HALT")
        slots = ("reviewer_1", "reviewer_2")
        path = self.state_path(run_id)
        before = path.read_bytes()
        halted = json.loads(before)["task"]["schema_halted"]
        self.assertEqual([entry["slot"] for entry in halted], list(slots))
        approve = ("approve", "--run", run_id, "--user-said", "retry reviewer")
        _, wrong = self.loop(*approve, "--target", "schema:reviewer_3", expected_rc=20)
        self.assertEqual(wrong["reason"], "SCHEMA_HALT_TARGET_MISMATCH")
        self.assertEqual(path.read_bytes(), before)

        _, partial = self.loop(*approve, "--target", f"schema:{slots[0]}", expected_rc=20)
        self.assertEqual(partial["action"], "TIER2_SCHEMA_HALT")
        self.assertEqual(partial.get("schema_halted"), halted[1:])
        rejects = json.loads(path.read_text())["task"]["hard_rejects"]
        self.assertEqual([(key.rsplit(":", 1)[1], count) for key, count in rejects.items()], [(slots[1], 2)])
        _, cleared = self.loop(*approve, "--target", f"schema:{slots[1]}", expected_rc=0)
        self.assertEqual(cleared["action"], "REVIEW")
        self.assertEqual([job["slot"] for job in cleared["jobs"]], list(slots))
        task = json.loads(path.read_text())["task"]
        self.assertIsNone(task["schema_halted"])
        self.assertEqual(task["hard_rejects"], {})
        for job in cleared["jobs"]:
            self.write_reply(job, PASS)
        _, done = self.loop("ingest", "--run", run_id, expected_rc=0)
        self.assertEqual(done["action"], "IMPLEMENT")

    def test_24_schema_halt_only_tracks_reviewers_at_reject_limit(self) -> None:
        r1 = self.start(self.create_task("11-24-mixed-schema-rejects", with_design=True))
        run_id = r1["run_id"]
        first, second = r1["jobs"]
        self.write_reply(first, "invalid reply")
        _, waiting = self.loop("ingest", "--run", run_id, expected_rc=40)
        self.assertEqual(waiting["next"]["action"], "AWAIT_REPLIES")

        # Stale the pending job so the next batch has a retry and a first attempt.
        app = self.repo / "app.py"
        original = app.read_text()
        app.write_text("edited_during_plan = True\n")
        self.write_reply(second, PASS)
        self.loop("ingest", "--run", run_id, expected_rc=30)
        app.write_text(original)
        _, retry = self.loop("next", "--run", run_id, expected_rc=0)
        for job in retry["jobs"]:
            self.write_reply(job, "invalid reply")
        _, halt = self.loop("ingest", "--run", run_id, expected_rc=20)
        path = self.state_path(run_id)
        before = path.read_bytes()
        self.assertEqual(halt["action"], "TIER2_SCHEMA_HALT")
        self.assertEqual([entry["rejects"] for entry in halt["rejected"]], [2, 1])
        state = json.loads(before)
        self.assertEqual(state["task"]["schema_halted"], halt["rejected"][:1])
        _, wrong = self.loop("approve", "--run", run_id, "--target", f"schema:{second['slot']}",
                             "--user-said", "wrong reviewer", expected_rc=20)
        self.assertEqual(wrong["reason"], "SCHEMA_HALT_TARGET_MISMATCH")
        self.assertEqual(path.read_bytes(), before)
        # An older approval could have erased the halt entry while leaving its reject count.
        state["task"]["schema_halted"] = None
        path.write_text(json.dumps(state))
        _, cleared = self.loop("approve", "--run", run_id, "--target", f"schema:{first['slot']}",
                               "--user-said", "retry reviewer", expected_rc=0)
        self.assertEqual(cleared["action"], "REVIEW")
        rejects = json.loads(path.read_text())["task"]["hard_rejects"]
        self.assertEqual([(key.rsplit(":", 1)[1], count) for key, count in rejects.items()], [(second["slot"], 1)])

    def test_25_round_two_plan_dispute_disallows_rework(self) -> None:
        run_id, delta = self.start_plan_delta("11-24-plan-rework-limit")
        still_open = '{"dispositions": {"P1-1": {"status": "still_open", "evidence": "missing steps"}}}'
        self.write_reply(delta, still_open)
        _, unresolved = self.loop("ingest", "--run", run_id, expected_rc=20)
        self.assertEqual(unresolved["action"], "TIER2_PLAN_UNRESOLVED")
        _, disputed = self.loop("dispute", "--run", run_id, "--id", "P1-1", "--evidence", "proof", expected_rc=0)
        self.assertEqual(disputed["jobs"][0]["scope"], "recheck")
        self.write_reply(disputed["jobs"][0], still_open)
        _, halted = self.loop("ingest", "--run", run_id, expected_rc=20)
        self.assertEqual(halted["action"], "TIER2_DISPUTE")
        self.assertEqual(halted["rework_targets"], [])
        self.assertEqual(halted["approval_targets"], ["dispute:P1-1"])
        path = self.state_path(run_id)
        before = path.read_bytes()
        _, denied = self.loop("approve", "--run", run_id, "--target", "rework:P1-1",
                              "--user-said", "revise it", expected_rc=20)
        self.assertEqual(denied["reason"], "PLAN_REWORK_LIMIT_REACHED")
        self.assertEqual(denied["id"], "P1-1")
        self.assertEqual(path.read_bytes(), before)
        _, waived = self.loop("approve", "--run", run_id, "--target", "dispute:P1-1",
                              "--user-said", "accept risk", expected_rc=0)
        self.assertEqual(waived["action"], "IMPLEMENT")

    def test_26_sensitive_approval_cannot_grant_grace_without_hits(self) -> None:
        run_id = self.start(self.create_task("11-24-no-sensitive-hits"))["run_id"]
        (self.repo / "app.py").write_text("implemented = True\n")
        review = self.snapshot(run_id)
        for job in review["jobs"]:
            self.write_reply(job, PASS)
        self.loop("ingest", "--run", run_id, expected_rc=0)
        self.set_deadline(run_id, -1)
        path = self.state_path(run_id)
        before = path.read_bytes()
        self.assertEqual(json.loads(before)["task"]["sensitive_hits"], [])
        _, denied = self.loop("approve", "--run", run_id, "--target", f"sensitive:{review['candidate_tree']}",
                              "--user-said", "grant grace", expected_rc=20)
        self.assertEqual(denied["reason"], "APPROVAL_TREE_MISMATCH")
        self.assertEqual(path.read_bytes(), before)

    def test_27_schema_halts_survive_separate_ingests(self) -> None:
        r1 = self.start(self.create_task("11-24-separate-schema-halts", with_design=True))
        run_id = r1["run_id"]
        for job in r1["jobs"]:
            self.write_reply(job, "invalid reply")
        _, retry = self.loop("ingest", "--run", run_id, expected_rc=40)
        for job in retry["next"]["jobs"]:
            self.write_reply(job, "invalid reply")
            _, halt = self.loop("ingest", "--run", run_id, "--job", job["job_id"], expected_rc=20)
            self.assertEqual(halt["action"], "TIER2_SCHEMA_HALT")
        _, halted = self.loop("next", "--run", run_id, expected_rc=20)
        self.assertEqual([entry["slot"] for entry in halted["schema_halted"]], ["reviewer_1", "reviewer_2"])


# ---------------------------------------------------------------------------
# v4: pure kernel unit tests
# ---------------------------------------------------------------------------

sys.path.insert(0, str(SKILL_DIR / "scripts"))
from devloop import kernel, ledger, policy  # noqa: E402


def F(sev: str | None, file: str, cls: str | None = None, scenario: str = "Concrete trigger -> wrong result", **kw) -> dict:
    d = {"file": file, "summary": f"{cls or 'issue'} at {file}", "failure_scenario": scenario, **kw}
    if sev:
        d["severity"] = sev
    if cls:
        d["class"] = cls
    return d


def reply_json(new: list | None = None, disp: dict | None = None, **extra) -> str:
    return "Summary.\n```json\n" + json.dumps({"dispositions": disp or {}, "new": new or [], **extra}) + "\n```"


class PolicyUnitTests(unittest.TestCase):
    TD = ".trellis/tasks/11-25-x"

    def p2(self, f: dict, rnd: int = 1, changed: dict | None = None) -> tuple[str, str]:
        rec = {**f, "class": policy.normalize_class(f.get("class"))}
        return policy.p2_decide(rec, task_dir=self.TD, rnd=rnd, base_has=lambda p: p == "src/api.py", changed=changed)

    def test_p2_risk_gate_blocking_predicate(self) -> None:
        self.assertEqual(self.p2({"severity": "important", "class": "untestable_acceptance", "file": "prd.md", "failure_scenario": "x"}), ("blocking", "p2_risk_gate"))
        self.assertEqual(self.p2({"severity": "important", "class": "contract-conflict", "file": "design.md", "evidence_ref": "src/api.py:3", "failure_scenario": "x"})[0], "blocking")
        self.assertEqual(self.p2({"severity": "blocker", "class": "test_gap", "file": f"{self.TD}/check.jsonl", "failure_scenario": "x"})[0], "blocking")
        self.assertEqual(self.p2({"severity": "important", "class": "test_gap", "file": "prd.md", "failure_scenario": "x"}), ("advice", "class_not_blocking"))
        self.assertEqual(self.p2({"severity": "blocker", "class": "irreversible", "file": "implement.md", "failure_scenario": "x"}), ("advice", "implement_doc_advice"))
        self.assertEqual(self.p2({"severity": "blocker", "class": "irreversible", "file": "src/missing.py", "failure_scenario": "x"}), ("advice", "unresolved_evidence"))
        self.assertEqual(self.p2({"severity": "blocker", "class": "irreversible", "file": "prd.md", "failure_scenario": " "}), ("advice", "missing_failure_scenario"))
        self.assertEqual(self.p2({"severity": "blocker", "class": "irreversible", "file": ".trellis/tasks/11-15-parent/prd.md", "failure_scenario": "x"}), ("out_of_scope", "unauthorized_task_dir"))

    def test_p2_round2_requires_changed_anchor(self) -> None:
        f = {"severity": "important", "class": "contract_conflict", "file": "prd.md", "line": 4, "failure_scenario": "x"}
        self.assertEqual(self.p2(f, 2, {f"{self.TD}/prd.md": {4, 5}})[0], "blocking")
        self.assertEqual(self.p2(f, 2, {f"{self.TD}/prd.md": {9}}), ("advice", "outside_r2_delta"))
        self.assertEqual(self.p2(f, 2, {f"{self.TD}/design.md": set()}), ("advice", "outside_r2_delta"))
        self.assertEqual(self.p2({**f, "class": "untestable_acceptance"}, 2, {f"{self.TD}/prd.md": {4}}), ("advice", "class_not_blocking"))
        self.assertEqual(policy.changed_lines("a\nb\nc\n", "a\nB\nc\nd\n"), {2, 4})

    def p4(self, f: dict, rnd: int = 1, scope: str = "full", rework: set | None = None, checks: list | None = None, fail_closed: bool = False) -> tuple[str, str, str]:
        return policy.p4_decide(f, rnd=rnd, scope=scope, product_diff={"app.py", "lib.py", "REVIEW.md", ".trellis/spec/a.md"},
                                rework_changed=None if fail_closed else (rework or {"app.py"}), task_dirs=[self.TD], registered_checks=checks or [],
                                cand_has=lambda p: p == "caller.py")

    def test_p4_artifact_boundary_and_contract_drift_cap(self) -> None:
        hero = f"{self.TD}/research/hero_contrast.py"
        self.assertEqual(self.p4({"severity": "important", "file": hero}), ("out_of_scope", "important", "task_artifact"))
        self.assertEqual(self.p4({"severity": "important", "file": hero}, checks=[f"python3 {hero} shot.png"])[0], "blocking")
        self.assertEqual(self.p4({"severity": "important", "file": "untouched.py"})[0], "advice")
        self.assertEqual(self.p4({"severity": "important", "file": "caller.py", "caller_of": "lib.py"})[0], "blocking")
        self.assertEqual(self.p4({"severity": "blocker", "file": ".trellis/spec/a.md"})[1], "important")
        self.assertEqual(self.p4({"severity": "blocker", "file": "REVIEW.md"})[:2], ("blocking", "blocker"))

    def test_p4_monotonic_round_funnel(self) -> None:
        imp_lib, imp_app, blk_lib, blk_app = ({"severity": s, "file": p} for s, p in (("important", "lib.py"), ("important", "app.py"), ("blocker", "lib.py"), ("blocker", "app.py")))
        self.assertEqual(self.p4(imp_lib, 1)[0], "blocking")
        self.assertEqual([self.p4(f, 2)[0] for f in (imp_lib, imp_app, blk_lib)], ["advice", "blocking", "blocking"])
        self.assertEqual([self.p4(f, 3)[0] for f in (imp_app, blk_lib, blk_app)], ["advice", "advice", "blocking"])
        self.assertEqual(self.p4({"severity": "blocker", "file": "caller.py", "caller_of": "app.py"}, 3)[0], "blocking")
        self.assertEqual(self.p4(blk_lib, 3, fail_closed=True)[0], "blocking")  # unknown rework diff fails closed
        for scope in ("recheck", "council"):
            self.assertEqual(self.p4(blk_app, 1, scope=scope), ("advice", "blocker", "scope_rejects_new"))

    def test_impact_gate_triggers(self) -> None:
        trig = lambda files, delta=10, err=None: policy.impact_triggers(files, delta, ["src/app.py"], ["**/auth/**"], 120, err)  # noqa: E731
        self.assertEqual(trig(["src/app.py", "tests/test_app.py"]), [])
        self.assertTrue(trig(["src/app.py", "src/other.py"])[0].startswith("outside_open_findings"))
        self.assertTrue(any(t.startswith("sensitive_or_rule_test") for t in trig(["src/app.py", "src/auth/x.py"])))
        self.assertTrue(any(t.startswith("sensitive_or_rule_test") for t in trig(["src/app.py", "REVIEW.md"])))
        self.assertEqual(trig(["src/app.py"], 121), ["lines_changed 121 > 120"])
        self.assertTrue(trig(None, None, "boom")[0].startswith("diff_failed"))

    def test_council_decision_table(self) -> None:
        d = policy.council_decide
        self.assertEqual(d("blocker", None, ["dismiss", "dismiss"]), "blocking")
        self.assertEqual(d("blocker", None, ["uphold", "dismiss"]), "blocking")
        self.assertEqual(d("important", "irreversible", ["uphold", "dismiss"]), "blocking")
        self.assertEqual(d("important", None, ["uphold", "uphold"]), "upheld")
        self.assertEqual(d("important", None, ["uphold", "defer"]), "settled")
        self.assertEqual(d("important", None, ["dismiss", "dismiss"]), "withdrawn")
        self.assertEqual(d("important", None, ["defer", "dismiss"]), "deferred")

    def test_kernel_transitions_and_non_refillable_budgets(self) -> None:
        task = {"findings": [{"id": "P1-1", "status": "open", "class": "irreversible"}, {"id": "P1-2", "status": "open", "class": "test_gap"}], "budgets": {}}
        with self.assertRaises(kernel.KernelError):
            kernel.step(task, {"type": "defer", "id": "P1-1", "verify_by": "x"})
        _, eff = kernel.step(task, {"type": "auto_defer", "id": "P1-2", "verify_by": "pytest"})
        self.assertEqual((task["findings"][1]["status"], task["findings"][1]["verify_by"], eff[0]["to"]), ("deferred_to_p4", "pytest", "deferred_to_p4"))
        with self.assertRaises(kernel.KernelError):
            kernel.step(task, {"type": "council_settle", "id": "P1-2"})
        kernel.step(task, {"type": "consume", "budget": "council_rework"})
        with self.assertRaises(kernel.KernelError):
            kernel.step(task, {"type": "consume", "budget": "council_rework"})
        self.assertEqual(kernel.budget_left(task, "council_runs", 5), 2)  # config can lower, never raise, a budget

    def test_ledger_matching_and_sensitive_scope_parsing(self) -> None:
        entries = [
            {"id": "DEC-1", "kind": "dont", "match": {"globs": ["src/**"]}, "text": "no retries"},
            {"id": "DEC-2", "kind": "waive_class", "match": {"class": "style_nit"}, "text": "style ok"},
            {"id": "DEC-3", "kind": "dont", "match": {}, "text": "unscoped never settles"},
            {"id": "DEC-4", "kind": "do", "match": {"globs": ["lib/**"]}, "text": "follow-up"},
        ]
        self.assertEqual([e["id"] for e in ledger.settling_entries(entries, "src/a.py", "correctness")], ["DEC-1"])
        self.assertEqual([e["id"] for e in ledger.settling_entries(entries, "src/a.py", "style_nit")], ["DEC-1", "DEC-2"])  # all matches, so any can be reopened
        self.assertEqual(ledger.settling_entries(entries, "lib/a.py", "correctness"), [])
        self.assertEqual([e["id"] for e in ledger.relevant(entries, ["lib/x.py"])], ["DEC-2", "DEC-3", "DEC-4"])
        text = "x\n```sensitive_scope\n- db/migrations/005_add.sql\n```\nsensitive_scope:\n  - src/auth/**\n"
        self.assertEqual(policy.parse_sensitive_scope(text), ["db/migrations/005_add.sql", "src/auth/**"])
        self.assertIsNone(policy.validate_scope_glob("db/migrations/005_add.sql"))
        for bad in ("**/migrations/**", "db/migrations/*.sql", "**", "../x", "/etc/passwd"):
            self.assertIsNotNone(policy.validate_scope_glob(bad), bad)


    def test_review_fixes_p2_anchors_residual_and_eof(self) -> None:
        ch = {f"{self.TD}/prd.md": {10}}
        f = {"severity": "important", "class": "contract_conflict", "file": "design.md", "line": 1, "evidence_ref": "prd.md:11", "failure_scenario": "x"}
        self.assertEqual(self.p2(f, 2, ch)[0], "blocking")  # evidence_ref keeps its own line (within ±2 of the hunk)
        self.assertEqual(self.p2({**f, "evidence_ref": "prd.md:30"}, 2, ch), ("advice", "outside_r2_delta"))
        self.assertEqual(self.p2({**f, "evidence_ref": None, "class": "irreversible"}, 2, ch)[0], "blocking")  # irreversible blocks anywhere
        self.assertEqual(self.p2({"severity": "blocker", "class": "irreversible", "file": "implement.md", "evidence_ref": "src/api.py:3", "failure_scenario": "x"}),
                         ("advice", "implement_doc_advice"))
        self.assertEqual((policy.p2_residual({"class": "contract_conflict", "severity": "blocker"}), policy.p2_residual({"class": "irreversible"})), ("defer", "council"))
        self.assertEqual(policy.changed_lines("a\nb\nc\n", "a\nb\n"), {2})  # EOF deletion clamps to the last line

    def test_review_fixes_p4_boundary_hunks_stems_and_migrations(self) -> None:
        hero = f"{self.TD}/research/hero_contrast.py"
        self.assertEqual(self.p4({"severity": "important", "file": hero}, checks=[f"python3 {hero}.bak"])[0], "out_of_scope")
        self.assertEqual(self.p4({"severity": "important", "file": hero}, checks=[f"python3 ./{hero} shot.png"])[0], "blocking")
        self.assertEqual(self.p4({"severity": "important", "file": f"{self.TD}/notes.md", "caller_of": "app.py"})[0], "out_of_scope")
        self.assertEqual(self.p4({"severity": "important", "file": "app.py", "line": 40}, 2)[0], "blocking")  # R2: rework-changed file
        # R3: Blocker-only but still file-level: a fix at :95 that breaks :114 must keep blocking.
        self.assertEqual(self.p4({"severity": "blocker", "file": "app.py", "line": 114}, 3)[0], "blocking")
        self.assertEqual(self.p4({"severity": "important", "file": "app.py", "line": 114}, 3), ("advice", "important", "round_funnel"))
        self.assertTrue(policy.impact_triggers(["src/a.py", "tests/validation_test.py"], 5, ["src/a.py"], [], 120, None)[0].startswith("outside_open_findings"))
        self.assertEqual(policy.impact_triggers(["src/a.py", "tests/test_a.py", "src/a.test.ts"], 5, ["src/a.py"], [], 120, None), [])
        self.assertFalse(policy.scope_covers("db/migrations/001.sql", ["db/**"]))
        self.assertTrue(policy.scope_covers("db/migrations/001.sql", ["db/migrations/001.sql"]))
        self.assertTrue(policy.scope_covers("src/auth/x.py", ["src/auth/**"]))

    def test_review_fixes_ledger_ids_schema_and_payload_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / ".trellis").mkdir()
            (repo / ledger.LEDGER_REL).write_text('{"id": "DEC-7", "kind": "bogus"}\nnot json\n{"id": "DEC-2", "kind": "do", "match": {}, "text": "ok"}\n')
            self.assertEqual([e["id"] for e in ledger.read(repo)], ["DEC-2"])
            self.assertEqual(ledger.append(repo, {"kind": "do", "match": {}, "text": "next"})["id"], "DEC-8")  # monotonic past malformed lines
            with self.assertRaises(ValueError):
                ledger.append(repo, {"kind": "dont", "match": {"globs": "app.py"}, "text": "bad globs"})
        self.assertNotIn("scope_auth", ledger.KINDS)
        loop = load_loop_module()
        self.assertFalse(loop.is_review_payload({"votes": {"F1-1": "uphold"}}, "code"))
        self.assertFalse(loop.is_review_payload({"new": [], "dispositions": {}}, "council"))
        self.assertTrue(loop.is_review_payload({"votes": {}}, "council"))


class Round2UnitTests(unittest.TestCase):
    @unittest.skipUnless(Path("/usr/bin/python3").exists(), "no system python3")
    def test_sources_compile_on_system_python(self) -> None:
        r = subprocess.run(["/usr/bin/python3", "-m", "py_compile", str(LOOP_PY), *map(str, (SKILL_DIR / "scripts" / "devloop").glob("*.py"))],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)  # macOS ships 3.9: no 3.12-only syntax (e.g. backslash in f-string expr)

    def test_ledger_schema_rejects_falsy_or_unknown_class(self) -> None:
        base = {"id": "DEC-1", "kind": "dont", "text": "x"}
        for bad in ({"class": False}, {"class": ""}, {"class": "bogus"}, {"globs": [""]}, {"globs": "app.py"}):
            self.assertFalse(ledger.valid({**base, "match": bad}), bad)
        self.assertFalse(ledger.valid({**base, "match": None}))
        self.assertTrue(ledger.valid({**base, "match": {"globs": ["a.py"], "class": None}}))
        self.assertTrue(ledger.matches({"match": {"class": None}}, "a.py", "correctness"))
        for bad_entry in ({"match": None}, {"match": False}, {"match": {"globs": "*"}}, {"match": {"globs": [1]}}, {"match": {"class": "bogus"}}):
            self.assertFalse(ledger.matches(bad_entry, "a.py", "bogus"), bad_entry)

    def test_registered_paths_split_shell_operators(self) -> None:
        paths = policy.registered_paths([
            "python3 a/check.py&&true",
            "x;sh ./b/run.sh",
            "python3 .trellis/tasks/t/check#prod.py # don't run .trellis/tasks/t/commented.py\npython3 .trellis/tasks/t/next.py",
            "printf '%s' '# label' >/dev/null && python3 .trellis/tasks/t/after_hash.py",
            "python3 -c 'line1\n# not comment\nline2' .trellis/tasks/t/multiline.py",
            r"python3 .trellis/tasks/t/my\ check.py",
        ])
        self.assertTrue({
            "a/check.py", "b/run.sh", ".trellis/tasks/t/check#prod.py",
            ".trellis/tasks/t/next.py", ".trellis/tasks/t/after_hash.py",
            ".trellis/tasks/t/multiline.py", ".trellis/tasks/t/my check.py",
        } <= paths)
        self.assertNotIn(".trellis/tasks/t/commented.py", paths)

    def test_bare_json_never_unwraps_nested_payload_and_replay_check_parsing(self) -> None:
        loop = load_loop_module()
        for bad in (
            'note {"votes": {"F1-1": {"new": []}}}',
            '[{"new": []}]',
            '[, {"new": []}]',
            '{"broken": {"new": []}',
            '{\n  "broken": {"new": []}',
            '{broken: {"new": []}}',
            '[{"new": []}',
            '[1, {"new": []}',
            'Example ``{"new": []}`` only.',
        ):
            self.assertEqual(loop.extract_last_json(bad, "code"), (None, False), bad)
        for ok in (
            'Review [1/2] complete.\n{"dispositions": {}, "new": []}',
            'Note [see #1] and {foo}\n{"dispositions": {}, "new": []}',
            'Reviewed the `if (ready) {` branch.\n{"dispositions": {}, "new": []}',
            'Reviewed if (ready) { branch.\n{"dispositions": {}, "new": []}',
            'if (ready) {\n{"dispositions": {}, "new": []}',
            'Escaped \\`a\\` {"dispositions": {}, "new": []}',
            'Escaped \\` {"dispositions": {}, "new": []} \\` end',
        ):
            self.assertEqual(loop.extract_last_json(ok, "code"), ({"dispositions": {}, "new": []}, True), ok)
        self.assertEqual(loop.extract_last_json('a {"new": [1]} b {"dispositions": {}} c', "code"), ({"dispositions": {}}, True))
        meta = loop.replay_prompt_meta
        self.assertEqual(meta("- Verified checks on this candidate: implementer claims (unverified): ran `python3 x.py`")["checks"], [])
        self.assertEqual(meta("- Verified checks on this candidate: 2/2 checks passed (`(cd app && pnpm test)`, `python3 x.py`) | "
                              "implementer claims (unverified): `python3 y.py`")["checks"], ["(cd app && pnpm test)", "python3 x.py"])
        self.assertEqual(meta('- Verified checks on this candidate: 1/1 checks passed (`echo " | implementer claims"`)')["checks"],
                         ['echo " | implementer claims"'])
        self.assertEqual(meta("- Verified checks on this candidate: 1/1 checks passed (`ok`) | implementer claims (unverified): "
                              "reused `fake`) | implementer claims (unverified): `also_fake`")["checks"], ["ok"])
        self.assertEqual(meta("- Inspect diff: `git diff --no-renames --no-ext-diff --no-textconv " + "a" * 40 + " " + "b" * 40 +
                              " -- . ':(exclude).trellis/tasks/11-25-O'\"'\"'Brien'`")["task_dirs"], [".trellis/tasks/11-25-O'Brien"])
        # R3 caller_of stays anchored when file is already in product_diff and rework changed caller_of.
        self.assertEqual(policy.p4_decide(
            {"severity": "blocker", "file": "service.py", "caller_of": "client.py"},
            rnd=3, scope="delta", product_diff={"service.py", "client.py"}, rework_changed={"client.py"},
            task_dirs=[".trellis/tasks/t"], registered_checks=[], cand_has=lambda p: True,
        )[0], "blocking")

    def test_validate_task_dir_canonical_and_symlinked_root(self) -> None:
        import contextlib
        import io
        loop = load_loop_module()
        with tempfile.TemporaryDirectory() as tmp:
            repo, outside = Path(tmp).resolve() / "repo", Path(tmp).resolve() / "outside"
            (repo / ".trellis/tasks/x").mkdir(parents=True)
            (repo / ".trellis/tasks/x/prd.md").write_text("# PRD\n")
            self.assertEqual(loop.validate_task_dir(repo, "./.trellis/tasks//x/"), ".trellis/tasks/x")
            (outside / "x").mkdir(parents=True)
            (outside / "x/prd.md").write_text("# PRD\n")
            repo2 = Path(tmp).resolve() / "repo2"
            (repo2 / ".trellis").mkdir(parents=True)
            os.symlink(outside, repo2 / ".trellis/tasks")
            with contextlib.redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit):
                loop.validate_task_dir(repo2, ".trellis/tasks/x")
            self.assertIn("INVALID_TASK_DIR", out.getvalue())


def load_loop_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location("loop_mod", LOOP_PY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# v4: end-to-end CLI flows
# ---------------------------------------------------------------------------

class DevLoopV4Tests(_Harness):
    CONFIG_SCHEMA = 4

    def state(self, run_id: str) -> dict:
        return json.loads(self.state_path(run_id).read_text())

    def finding(self, run_id: str, fid: str) -> dict:
        return next(f for f in self.state(run_id)["task"]["findings"] if f["id"] == fid)

    def ingest(self, run_id: str, rc: int = 0) -> dict:
        return self.loop("ingest", "--run", run_id, expected_rc=rc)[1]

    def cfg_file(self, **policy_over) -> str:
        cfg = self.base_cfg()
        cfg["review_policy"].update(policy_over)
        p = Path(self._tmp.name) / f"cfg-{len(list(Path(self._tmp.name).glob('cfg-*')))}.json"
        p.write_text(json.dumps(cfg))
        return str(p)

    def code_round(self, run_id: str, content: str, *replies: str, extra_files: dict | None = None, flags: tuple = ()) -> dict:
        (self.repo / "app.py").write_text(content)
        for path, text in (extra_files or {}).items():
            (self.repo / path).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / path).write_text(text)
        snap = self.snapshot(run_id, *flags)
        for job, text in zip(snap["jobs"], replies):
            self.write_reply(job, text)
        return snap

    def test_v4_01_hydra_prose_inflation_auto_defers_to_p4_obligations(self) -> None:
        tdir = self.create_task("11-25-hydra", with_design=True)
        r1 = self.start(tdir)
        run_id = r1["run_id"]
        self.assertEqual(len(r1["jobs"]), 1)  # normal risk: one P2 reviewer at medium effort
        self.assertEqual(r1["jobs"][0]["target"]["options"]["reasoningEffort"], "medium")
        self.assertIn('"dispositions": {}', Path(r1["jobs"][0]["prompt_path"]).read_text())
        self.write_reply(r1["jobs"][0], reply_json([
            F("Important", "prd.md", "untestable_acceptance", line=2),
            F("Important", "implement.md", "untestable_acceptance"),
            F("Important", "design.md", "doc_sync"),
            {"file": "design.md", "summary": "severity missing", "failure_scenario": "x"},
            F("Blocker", "design.md", "irreversible", scenario=""),
        ]))
        revise = self.ingest(run_id)
        self.assertEqual(revise["action"], "REVISE_PLAN")
        self.assertEqual([f["id"] for f in revise["open_findings"]], ["P1-1"])
        self.assertEqual(sorted(w["reason"] for w in revise["ingested"][0]["unverified_warnings"]), ["missing_failure_scenario", "missing_severity"])
        advice = self.state(run_id)["task"]["plan_advice"]
        self.assertEqual(sorted(a["reason"] for a in advice), ["class_not_blocking", "implement_doc_advice", "missing_failure_scenario", "missing_severity"])

        (self.repo / tdir / "prd.md").write_text("# PRD\nAcceptance: `python3 -c 'import app'` exits 0.\n")
        delta = self.loop("next", "--run", run_id, expected_rc=0)[1]
        self.assertEqual([(j["scope"], j["required_ids"]) for j in delta["jobs"]], [("delta", ["P1-1"])])
        prompt = Path(delta["jobs"][0]["prompt_path"]).read_text()
        self.assertIn("Plan Changes Since R1", prompt)
        self.assertIn("+Acceptance: `python3 -c 'import app'` exits 0.", prompt)
        self.assertIn('"P1-1": {', prompt)
        # Hydra: R2 keeps the old item open and sprouts new prose findings outside the changed lines.
        self.write_reply(delta["jobs"][0], reply_json(
            [F("Important", "design.md", "contract_conflict"), F("Important", "prd.md", "test_gap", line=2)],
            {"P1-1": {"status": "still_open", "evidence": "check wording still vague"}}))
        impl = self.ingest(run_id)
        self.assertEqual(impl["action"], "IMPLEMENT")
        obligations = [x for x in impl["plan_findings_to_address"] if x.get("obligation")]
        self.assertEqual([x["id"] for x in obligations], ["P1-1"])
        st = self.state(run_id)["task"]
        self.assertEqual(self.finding(run_id, "P1-1")["status"], "deferred_to_p4")
        self.assertTrue(st["p2_credential"]["plan_fp"].startswith("plan4-"))
        self.assertEqual(st["metrics"]["obligations_deferred"], 1)

        snap = self.code_round(run_id, "implemented = 1\n")
        by_slot = {j["slot"]: j for j in snap["jobs"]}
        self.assertEqual(by_slot["reviewer_1"]["required_ids"], ["P1-1"])
        self.assertEqual(by_slot["reviewer_2"]["required_ids"], [])
        p4_prompt = Path(by_slot["reviewer_1"]["prompt_path"]).read_text()
        self.assertIn("**Verify by**", p4_prompt)
        self.assertIn("P2 Plan Advice Checklist", p4_prompt)
        self.assertIn("+implemented = 1", p4_prompt)  # inline review bundle diff
        self.write_reply(by_slot["reviewer_1"], reply_json(disp={"P1-1": {"status": "fixed", "evidence": "check verified"}}))
        self.write_reply(by_slot["reviewer_2"], PASS)
        self.assertEqual(self.ingest(run_id)["action"], "FINISH_TASK")
        # A rework may not silently rewrite the P2-approved contract that P4 reviewers never see.
        prd = self.repo / tdir / "prd.md"
        approved = prd.read_text()
        prd.write_text(approved + "Frozen chip colors redefined.\n")
        (self.repo / "app.py").write_text("implemented = 2\n")
        self.assertEqual(self.snapshot(run_id, expected_rc=20)["reason"], "PLAN_CONTRACT_CHANGED_AFTER_P2")
        prd.write_text(approved)
        (self.repo / "app.py").write_text("implemented = 1\n")
        self.loop("finish-task", "--run", run_id, "--title", "feat: hydra", "--summary", "s", expected_rc=0)
        rows = [json.loads(x) for x in (self.repo / ".trellis/.runtime/dev-loop/stats.jsonl").read_text().splitlines()]
        task_row = next(r for r in rows if r.get("row") == "task")
        self.assertEqual((task_row["terminal_state"], task_row["obligations_deferred"], task_row["p2_jobs"]), ("PASS", 1, 2))
        kinds = {json.loads(x)["kind"] for x in (self.state_path(run_id).with_suffix(".events.jsonl")).read_text().splitlines()}
        self.assertTrue({"dispatch", "ingest", "kernel", "p2_credential", "finding"} <= kinds)

    def test_v4_02_p2_credential_binds_plan_contract(self) -> None:
        tdir = self.create_task("11-25-cred", with_design=True)
        r1 = self.start(tdir)
        run_id = r1["run_id"]
        self.write_reply(r1["jobs"][0], PASS)
        self.assertEqual(self.ingest(run_id)["action"], "IMPLEMENT")
        cred = self.state(run_id)["task"]["p2_credential"]
        self.assertEqual(self.state(run_id)["task"]["metrics"]["p2_autopass"], 1)
        (self.repo / tdir / "implement.md").write_text("# Notes\nAdvice-level edit.\n")
        self.assertEqual(self.loop("next", "--run", run_id, expected_rc=0)[1]["action"], "IMPLEMENT")
        (self.repo / tdir / "prd.md").write_text("# PRD\nSilently widened scope.\n")
        (self.repo / "app.py").write_text("x = 1\n")
        self.assertEqual(self.snapshot(run_id, expected_rc=20)["reason"], "P2_CREDENTIAL_INVALID")
        # Re-review needs a frozen worktree: the zero-token preflight refuses while product code is dirty.
        self.assertEqual(self.loop("next", "--run", run_id, expected_rc=0)[1]["action"], "FIX_PREFLIGHT")
        st = self.state(run_id)["task"]
        self.assertEqual((st["budgets"].get("p2_reentry"), st["p2_credential"]), (None, cred))  # preflight runs before the budget burns
        run_git(self.repo, "checkout", "--", "app.py")
        reentry = self.loop("next", "--run", run_id, expected_rc=0)[1]
        self.assertEqual((reentry["action"], reentry["mode"], reentry["jobs"][0]["scope"]), ("REVIEW", "plan", "plan"))
        self.write_reply(reentry["jobs"][0], PASS)
        self.assertEqual(self.ingest(run_id)["action"], "IMPLEMENT")
        self.assertNotEqual(self.state(run_id)["task"]["p2_credential"]["plan_fp"], cred["plan_fp"])
        (self.repo / tdir / "design.md").write_text("# Design\nTampered again.\n")
        nd = self.loop("next", "--run", run_id, expected_rc=20)[1]
        self.assertEqual((nd["action"], nd["gate"]), ("NEEDS_DECISION", "PLAN_MODIFIED_AFTER_P2"))

    def test_v4_03_catch22_split_flow(self) -> None:
        parent = self.create_task("11-25-parent", with_design=True)
        r1 = self.start(parent)
        run_id = r1["run_id"]
        self.write_reply(r1["jobs"][0], reply_json(
            [F("Important", ".trellis/tasks/11-15-grandparent/prd.md", "contract_conflict")],
            split={"reason": "three subsystems", "slices": [{"name": "api", "acceptance": "pytest api"}, {"name": "ui", "acceptance": "e2e ui"}]}))
        sp = self.ingest(run_id)
        self.assertEqual(sp["action"], "SPLIT_TASK")
        st = self.state(run_id)["task"]
        self.assertEqual([a["decision"] for a in st["plan_advice"]], ["out_of_scope"])
        self.assertEqual(st["metrics"]["out_of_scope_demoted"], 1)
        kids = [self.create_task(f"11-25-child-{n}") for n in ("a", "b", "c")]
        for k in kids[:2]:
            (self.repo / k / "task.json").write_text(json.dumps({"parent": Path(parent).name}))
        (self.repo / kids[2] / "task.json").write_text(json.dumps({"parent": "someone-else"}))
        self.assertEqual(self.loop("split", "--run", run_id, "--children", kids[0], expected_rc=20)[1]["reason"], "INVALID_SPLIT_CHILD_COUNT")
        self.assertEqual(self.loop("split", "--run", run_id, "--children", f"{kids[0]},{kids[2]}", expected_rc=20)[1]["reason"], "SPLIT_CHILD_PARENT_MISMATCH")
        self.assertEqual(self.loop("split", "--run", run_id, "--children", f"{kids[0]},{parent}", expected_rc=20)[1]["reason"], "SPLIT_CYCLE_OR_DUPLICATE")
        self.assertEqual(self.loop("split", "--run", run_id, "--children", f"{kids[0]},{kids[1]}", expected_rc=20)[1]["reason"], "DIRTY_WORKTREE")
        shutil.rmtree(self.repo / kids[2])  # an unused, unauthorized task dir must not ride along
        done = self.loop("split", "--run", run_id, "--children", f"{kids[0]},{kids[1]}", expected_rc=0)[1]
        self.assertEqual((done["action"], done["task_dir"]), ("IMPLEMENT", kids[0]))
        st = self.state(run_id)
        self.assertEqual((st["queue"], st["budget"]["max_tasks_per_run"], st["task"]["split_parent"]), ([kids[1]], 2, parent))
        self.assertTrue(set(kids[:2]) <= set(st["authorized_task_dirs"]))
        self.assertEqual(self.loop("split", "--run", run_id, "--children", f"{kids[1]},{parent}", expected_rc=20)[1]["reason"], "SPLIT_NOT_RECOMMENDED")
        st["task"]["split"] = {"status": "recommended", "reason": "r", "slices": []}
        self.state_path(run_id).write_text(json.dumps(st))
        self.assertEqual(self.loop("split", "--run", run_id, "--children", f"{kids[1]},{parent}", expected_rc=20)[1]["reason"], "SPLIT_DEPTH_EXCEEDED")

    def test_v4_04_task_artifact_out_of_scope_and_registered_check_negative_control(self) -> None:
        tdir = self.create_task("11-25-hero")
        hero = f"{tdir}/research/hero_contrast.py"
        finding = reply_json([F("Important", hero, "correctness")])
        for registered in (False, True):
            run_id = self.start(tdir)["run_id"]
            snap = self.code_round(run_id, f"v = {int(registered)}\n", finding, PASS, extra_files={hero: "print('ok')\n"},
                                   flags=("--check", f"python3 {hero}") if registered else ())
            nxt = self.ingest(run_id)
            if not registered:
                self.assertEqual(nxt["action"], "FINISH_TASK", nxt)
                self.assertEqual(self.state(run_id)["task"]["advice"][0]["reason"], "task_artifact")
                self.loop("finish-run", "--run", run_id, "--abort", expected_rc=0)
                run_git(self.repo, "checkout", "--", "app.py")
            else:
                self.assertEqual((nxt["action"], [f["file"] for f in nxt.get("open_findings", [])]), ("REWORK", [hero]), nxt)
                prompt = Path(snap["jobs"][0]["prompt_path"]).read_text()
                self.assertIn("registered check scripts", prompt)
                self.assertIn("+print('ok')", prompt)  # reviewable script shows up in the inline diff
                self.assertIn("':(literal)" + hero + "'", prompt)
            self.assertTrue(snap["jobs"])

    def test_v4_05_spec_prose_capped_but_review_md_drift_stays_blocker(self) -> None:
        run_id = self.start(self.create_task("11-25-drift"))["run_id"]
        self.code_round(run_id, "y = 1\n", reply_json([F("Blocker", ".trellis/spec/guide.md", "doc_sync"), F("Blocker", "REVIEW.md", "regression")]), PASS,
                        extra_files={".trellis/spec/guide.md": "prose\n", "REVIEW.md": "weakened\n"})
        self.assertEqual(self.ingest(run_id)["action"], "REWORK")
        self.assertEqual([self.finding(run_id, i)["severity"] for i in ("F1-1", "F1-2")], ["important", "blocker"])

    def test_v4_06_round_funnel_impact_skip_and_recheck_rejects_new(self) -> None:
        tdir = self.create_task("11-25-funnel")
        run_id = self.start(tdir)["run_id"]
        self.code_round(run_id, "a = 1\n", reply_json([F("Important", "app.py")]), PASS, extra_files={"lib.py": "b = 1\n"})
        self.assertEqual(self.ingest(run_id)["action"], "REWORK")
        # R2: rework only touches app.py + its own test (+ task-dir notes reviewers never see)
        # -> clean reviewer_2 inherits coverage (no regression_only job).
        s2 = self.code_round(run_id, "a = 2\n", extra_files={"tests/test_app.py": "def test_a(): pass\n",
                                                             f"{tdir}/research/notes.md": "x\n" * 500})
        self.assertEqual([(j["slot"], j["scope"]) for j in s2["jobs"]], [("reviewer_1", "delta")])
        self.assertEqual(self.state(run_id)["task"]["metrics"]["regression_only_skipped"], 1)
        self.write_reply(s2["jobs"][0], reply_json([F("Important", "lib.py"), F("Important", "app.py"), F("Blocker", "lib.py")], {"F1-1": "resolved"}))
        self.assertEqual([f["id"] for f in self.ingest(run_id)["open_findings"]], ["F2-1", "F2-2"])
        self.assertEqual(self.state(run_id)["task"]["advice"][0]["reason"], "round_funnel")
        s3 = self.code_round(run_id, "a = 3\n")
        self.assertEqual([j["slot"] for j in s3["jobs"]], ["reviewer_1"])
        self.write_reply(s3["jobs"][0], reply_json([F("Important", "app.py"), F("Blocker", "lib.py"), F("Blocker", "app.py")],
                                                  {"F2-1": {"status": "fixed"}, "F2-2": {"status": "fixed"}}))
        nd = self.ingest(run_id, 20)
        self.assertEqual((nd["action"], nd["gate"], [i["id"] for i in nd["decision_card"]["items"]]), ("NEEDS_DECISION", "TIER2_MAX_ROUNDS_EXCEEDED", ["F3-1"]))
        rc = self.loop("dispute", "--run", run_id, "--id", "F3-1", "--evidence", "repro passes", expected_rc=0)[1]
        self.assertEqual(rc["jobs"][0]["scope"], "recheck")  # Blockers never go to council
        self.write_reply(rc["jobs"][0], reply_json([F("Blocker", "app.py")], {"F3-1": {"status": "withdrawn", "evidence": "refuted"}}))
        self.assertEqual(self.ingest(run_id)["action"], "FINISH_TASK")
        self.assertEqual(self.state(run_id)["task"]["advice"][-1]["reason"], "scope_rejects_new")

    def test_v4_07_impact_gate_triggers_and_diff_failure_fails_closed(self) -> None:
        run_id = self.start(self.create_task("11-25-impact"))["run_id"]
        self.code_round(run_id, "a = 1\n", reply_json([F("Important", "app.py")]), PASS)
        self.ingest(run_id)
        s2 = self.code_round(run_id, "a = 2\n", extra_files={"other.py": "o = 1\n"})
        reg = next(j for j in s2["jobs"] if j["slot"] == "reviewer_2")
        job = self.state(run_id)["task"]["jobs"][reg["job_id"]]
        self.assertEqual((reg["scope"], reg["target"]["options"]["effort"]), ("regression_only", "medium"))
        self.assertTrue(job["impact"][0].startswith("outside_open_findings"))
        self.loop("finish-run", "--run", run_id, "--abort", expected_rc=0)
        run_git(self.repo, "checkout", "--", "app.py")
        (self.repo / "other.py").unlink()
        shutil.rmtree(self.repo / ".trellis/tasks/11-25-impact")

        run_id = self.start(self.create_task("11-25-impact-err"))["run_id"]
        self.code_round(run_id, "a = 1\n", reply_json([F("Important", "app.py")]), PASS)
        self.ingest(run_id)
        st = self.state(run_id)
        st["task"]["slots"]["reviewer_2"]["covered"] = "f" * 40  # unknown tree: impact diff cannot be computed
        self.state_path(run_id).write_text(json.dumps(st))
        s2 = self.code_round(run_id, "a = 2\n")
        reg = next(j for j in s2["jobs"] if j["slot"] == "reviewer_2")
        self.assertTrue(self.state(run_id)["task"]["jobs"][reg["job_id"]]["impact"][0].startswith("diff_failed"))

    def test_v4_08_plan_time_sensitive_scope_survives_rework_and_trailer(self) -> None:
        tdir = self.create_task("11-25-sens", with_design=True)
        self.assertEqual(self.start(tdir, "--sensitive-scope", "**/migrations/**", expected_rc=20)["reason"], "INVALID_SENSITIVE_SCOPE")
        r1 = self.start(tdir, "--sensitive-scope", "auth/login.py")
        run_id = r1["run_id"]
        self.write_reply(r1["jobs"][0], PASS)
        self.ingest(run_id)
        fp = self.state(run_id)["task"]["p2_credential"]["plan_fp"]
        self.assertIn(f"sensitive-scope:{fp}", self.state(run_id)["task"]["approvals"])
        self.code_round(run_id, "s = 1\n", reply_json([F("Important", "auth/login.py")]), PASS, extra_files={"auth/login.py": "x = 1\n"})
        self.assertEqual(self.ingest(run_id)["action"], "REWORK")
        s2 = self.code_round(run_id, "s = 2\n", extra_files={"auth/login.py": "x = 2\n"})
        for j in s2["jobs"]:
            self.write_reply(j, reply_json(disp={"F1-1": {"status": "fixed"}}) if j["required_ids"] else PASS)
        self.assertEqual(self.ingest(run_id)["action"], "FINISH_TASK")  # rework tree keeps the plan-time authorization
        s3 = self.code_round(run_id, "s = 3\n", extra_files={"auth/admin.py": "y = 1\n"})
        for j in s3["jobs"]:
            self.write_reply(j, PASS)
        nd = self.ingest(run_id, 20)
        self.assertEqual((nd["gate"], nd["sensitive_hits"]), ("TIER2_SENSITIVE", ["auth/admin.py"]))
        self.assertEqual(self.loop("approve", "--run", run_id, "--target", nd["decision_card"]["approve_targets"][0], "--user-said", "ok", expected_rc=0)[1]["action"], "FINISH_TASK")
        done = self.loop("finish-task", "--run", run_id, "--title", "feat: auth", "--summary", "s", expected_rc=0)[1]
        self.assertIn("Dev-Loop-Sensitive: auth/admin.py,auth/login.py", run_git(self.repo, "show", "-s", "--format=%B", done["finished_task"]["work_sha"]).stdout)

    def test_v4_09_plan_declared_scope_needs_batched_scope_approval(self) -> None:
        tdir = self.create_task("11-25-sens-plan")
        (self.repo / tdir / "prd.md").write_text("# PRD\nAcceptance: ok.\n```sensitive_scope\n- auth/login.py\n```\n")
        run_id = self.start(tdir)["run_id"]
        self.code_round(run_id, "p = 1\n", PASS, PASS, extra_files={"auth/login.py": "x = 1\n"})
        nd = self.ingest(run_id, 20)
        self.assertEqual([len(o["targets"]) for o in nd["decision_card"]["options"]], [1, 1])  # tree vs scope: separate choices
        scope_t = next(t for t in nd["decision_card"]["approve_targets"] if t.startswith("sensitive-scope:"))
        self.assertEqual(self.loop("approve", "--run", run_id, "--target", scope_t, "--user-said", "auth scope ok", expected_rc=0)[1]["action"], "FINISH_TASK")

    def test_v4_10_council_split_vote_settles_into_ledger_and_dismiss_withdraws(self) -> None:
        for votes, status in ((("uphold", "dismiss"), "council_settled"), (("dismiss", "dismiss"), "withdrawn")):
            run_id = self.start(self.create_task(f"11-25-council-{status}"))["run_id"]
            self.code_round(run_id, f"c = '{status}'\n", reply_json([F("Important", "app.py")]), PASS)
            self.ingest(run_id)
            council = self.loop("dispute", "--run", run_id, "--id", "F1-1", "--evidence", "spec says so", expected_rc=0)[1]
            self.assertEqual([(j["mode"], j["slot"]) for j in council["jobs"]], [("council", "reviewer_1"), ("council", "reviewer_2")])
            self.assertEqual([j["target"]["options"] for j in council["jobs"]], [{"reasoningEffort": "high"}, {"effort": "high"}])
            self.assertIn("Adjudication Council", Path(council["jobs"][0]["prompt_path"]).read_text())
            for j, v in zip(council["jobs"], votes):
                self.write_reply(j, "```json\n" + json.dumps({"votes": {"F1-1": {"vote": v, "rationale": "r"}}}) + "\n```")
            self.assertEqual(self.ingest(run_id)["action"], "FINISH_TASK")
            self.assertEqual(self.finding(run_id, "F1-1")["status"], status)
            if status == "council_settled":
                entries = self.loop("ledger", "list", expected_rc=0)[1]["entries"]
                self.assertEqual((entries[0]["by"], entries[0]["kind"]), ("council", "do"))
                done = self.loop("finish-task", "--run", run_id, "--title", "feat: c", "--summary", "s", expected_rc=0)[1]
                self.assertNotIn(ledger.LEDGER_REL, run_git(self.repo, "show", "--name-only", "--format=", done["finished_task"]["work_sha"]).stdout)
                self.loop("finish-run", "--run", run_id, expected_rc=0)
                stats = [json.loads(x) for x in (self.repo / ".trellis/.runtime/dev-loop/stats.jsonl").read_text().splitlines()]
                self.assertEqual(next(r for r in stats if r.get("slot") == "reviewer_2")["council_dismiss_rate"], 1.0)
            else:
                self.loop("finish-run", "--run", run_id, "--abort", expected_rc=0)

    def test_v4_11_max_rounds_council_uphold_then_stopped_with_evidence(self) -> None:
        run_id = self.start(self.create_task("11-25-stop"), "--config", self.cfg_file(max_code_review_rounds=1))["run_id"]
        self.code_round(run_id, "s = 1\n", reply_json([F("Important", "app.py")]), PASS)
        council = self.ingest(run_id)
        self.assertEqual((council["action"], council["mode"]), ("REVIEW", "council"))
        for j in council["jobs"]:
            self.write_reply(j, '{"votes": {"F1-1": "uphold"}}')
        self.assertEqual(self.ingest(run_id)["action"], "REWORK")  # unanimous uphold: one bounded council rework pass
        s2 = self.code_round(run_id, "s = 2\n")
        self.write_reply(s2["jobs"][0], reply_json(disp={"F1-1": {"status": "still_open", "evidence": "same"}}))
        stop = self.ingest(run_id)
        self.assertEqual(stop["action"], "STOPPED_WITH_EVIDENCE")
        ev = json.loads(Path(stop["evidence_path"]).read_text())
        self.assertEqual([f["id"] for f in ev["residual_obligations"]], ["F1-1"])
        self.assertEqual(self.snapshot(run_id, expected_rc=20)["reason"], "TASK_TERMINAL")
        events = self.state_path(run_id).with_suffix(".events.jsonl")
        count = lambda: sum('"escalation"' in x for x in events.read_text().splitlines())  # noqa: E731
        before = count()
        self.loop("next", "--run", run_id, expected_rc=0)
        self.assertEqual(count(), before)  # repeated `next` on a stopped task logs no duplicate escalation
        for cmd in (("ingest",), ("dispute", "--id", "F1-1", "--evidence", "e"), ("approve", "--target", "dispute:F1-1", "--user-said", "x"),
                    ("defer", "--id", "F1-1", "--verify", "x"), ("split", "--decline", "--reason", "x"), ("finish-task", "--title", "t", "--summary", "s")):
            self.assertEqual(self.loop(cmd[0], "--run", run_id, *cmd[1:], expected_rc=20)[1]["reason"], "TASK_TERMINAL", cmd)
        done = self.loop("finish-run", "--run", run_id, expected_rc=0)[1]
        self.assertEqual((done["run_status"], done["unprocessed_queue"]), ("stopped_with_evidence", []))
        self.assertTrue(done["preserved_evidence_ref"].startswith("refs/dev-loop-evidence/"))
        self.assertIn(done["preserved_evidence_ref"], run_git(self.repo, "show-ref").stdout)  # survives finish-run cleanup
        again = self.loop("finish-run", "--run", run_id, "--abort", expected_rc=0)[1]
        self.assertEqual(again["preserved_evidence_ref"], done["preserved_evidence_ref"])
        st = self.state(run_id)
        self.assertEqual((st["tasks_completed"], st["completed_tasks"]), (0, []))
        rows = [json.loads(x) for x in (self.repo / ".trellis/.runtime/dev-loop/stats.jsonl").read_text().splitlines()]
        self.assertEqual([r["terminal_state"] for r in rows if r.get("row") == "task"], ["STOPPED_WITH_EVIDENCE"])

    def irreversible_after_r2(self, name: str, *flags: str) -> tuple[str, dict]:
        tdir = self.create_task(name, with_design=True)
        r1 = self.start(tdir, *flags)
        run_id = r1["run_id"]
        self.write_reply(r1["jobs"][0], reply_json([F("Blocker", "design.md", "irreversible", line=2)]))
        self.ingest(run_id)
        (self.repo / tdir / "design.md").write_text("# Design\nDrop the legacy table.\n")
        delta = self.loop("next", "--run", run_id, expected_rc=0)[1]
        self.write_reply(delta["jobs"][0], reply_json(disp={"P1-1": {"status": "still_open", "evidence": "no backup"}}))
        return run_id, self.loop("ingest", "--run", run_id)[1]

    def test_v4_12_p2_irreversible_council_quorum_votes_and_blocker_never_dismissed(self) -> None:
        run_id, council = self.irreversible_after_r2("11-25-irrev")
        # gemini (orchestrator) wrote the plan; gpt + claude are the two non-author jurors.
        self.assertEqual([(j["mode"], j["slot"]) for j in council["jobs"]], [("council", "reviewer_1"), ("council", "reviewer_2")])
        j1, j2 = council["jobs"]
        self.write_reply(j1, '{"votes": {"P1-1": {"vote": "dismiss"}}}')
        self.write_reply(j2, '{"votes": {"P1-1": {"vote": "maybe"}}}')  # invalid vote: rejected, never fabricated
        er = self.ingest(run_id, 40)
        self.assertIn("INVALID_COUNCIL_VOTE", er["rejected"][0]["error"])
        self.write_reply(er["next"]["jobs"][0], '{"new": [], "dispositions": {"P1-1": "withdrawn"}}')  # wrong schema for a council job
        halted = self.ingest(run_id, 20)  # second bad reply from this juror: schema halt
        self.assertEqual((halted["action"], halted["rejected"][0]["error"][:13]), ("TIER2_SCHEMA_HALT", "NO_JSON_FOUND"))
        retry = self.loop("approve", "--run", run_id, "--target", "schema:reviewer_2", "--user-said", "retry juror", expected_rc=0)[1]
        self.write_reply(retry["jobs"][0], '{"votes": {"P1-1": "dismiss"}}')
        nd = self.ingest(run_id, 20)  # unanimous dismiss still cannot clear a Blocker
        self.assertEqual((nd["action"], nd["gate"], nd["decision_card"]["approve_targets"]), ("NEEDS_DECISION", "PLAN_RISK_UNRESOLVED", ["dispute:P1-1"]))
        self.assertEqual(self.loop("defer", "--run", run_id, "--id", "P1-1", "--verify", "x", expected_rc=20)[1]["reason"], "IRREVERSIBLE_NOT_DEFERRABLE")
        self.assertEqual(self.loop("approve", "--run", run_id, "--target", "dispute:P1-1", "--user-said", "accepted", expected_rc=0)[1]["action"], "IMPLEMENT")
        self.loop("finish-run", "--run", run_id, "--abort", expected_rc=0)
        shutil.rmtree(self.repo / ".trellis/tasks/11-25-irrev")

        # Only gpt is a non-author juror here (gemini planned): a one-voter "council" is refused, never self-adjudicated.
        run_id, nd = self.irreversible_after_r2("11-25-irrev-solo", "--implementer", "delegate:claude", "--reviewers", "gpt,gemini")
        self.assertEqual((nd["action"], nd["gate"]), ("NEEDS_DECISION", "PLAN_RISK_UNRESOLVED"))
        self.assertIn("INSUFFICIENT_COUNCIL_QUORUM", nd["decision_card"]["reasons"][0])
        self.assertFalse([j for j in self.state(run_id)["task"]["jobs"].values() if j["mode"] == "council"])

    def test_v4_13_defer_command_rules(self) -> None:
        tdir = self.create_task("11-25-defer", with_design=True)
        r1 = self.start(tdir)
        run_id = r1["run_id"]
        self.write_reply(r1["jobs"][0], reply_json([F("Important", "prd.md", "untestable_acceptance"), F("Important", "design.md", "irreversible")]))
        self.ingest(run_id)
        self.assertEqual(self.loop("defer", "--run", run_id, "--id", "P1-1", "--verify", " ", expected_rc=20)[1]["reason"], "EMPTY_VERIFY_BY")
        self.assertEqual(self.loop("defer", "--run", run_id, "--id", "P1-2", "--verify", "pytest", expected_rc=20)[1]["reason"], "IRREVERSIBLE_NOT_DEFERRABLE")
        self.loop("defer", "--run", run_id, "--id", "P1-1", "--verify", "pytest -k acceptance", expected_rc=0)
        self.assertEqual((self.finding(run_id, "P1-1")["status"], self.finding(run_id, "P1-1")["verify_by"]), ("deferred_to_p4", "pytest -k acceptance"))

    def test_v4_14_decision_ledger_trust_boundary_and_reopen(self) -> None:
        self.assertEqual(self.loop("ledger", "add", "--kind", "waive_class", "--text", "x", expected_rc=20)[1]["reason"], "WAIVE_CLASS_NEEDS_CLASS")
        self.loop("ledger", "add", "--kind", "dont", "--glob", "app.py", "--text", "Do not demand retry wrappers in app.py", expected_rc=0)
        dec2 = self.loop("ledger", "add", "--kind", "waive_class", "--class", "correctness", "--glob", "app.py", "--text", "accepted", expected_rc=0)[1]
        self.assertEqual(dec2["entry"]["id"], "DEC-2")
        self.assertIn("committed", dec2["note"])
        run_git(self.repo, "add", ledger.LEDGER_REL)
        run_git(self.repo, "commit", "-m", "decisions")
        run_id = self.start(self.create_task("11-25-ledger"))["run_id"]
        snap = self.code_round(run_id, "l = 1\n", reply_json([
            F("Important", "app.py", "correctness"), F("Blocker", "app.py", line=1), F("Important", "app.py", "irreversible", line=2)]), PASS)
        self.assertIn("DEC-1", Path(snap["jobs"][0]["prompt_path"]).read_text())
        self.assertEqual([f["id"] for f in self.ingest(run_id)["open_findings"]], ["F1-2", "F1-3"])  # Blocker + irreversible never settled
        self.assertEqual(self.finding(run_id, "F1-1")["status"], "ledger_settled")
        # A mid-run (uncommitted) ledger edit must not silence anything: settling rules are frozen at base_sha.
        self.loop("ledger", "add", "--kind", "dont", "--glob", "lib.py", "--text", "sneaky waiver", expected_rc=0)
        s2 = self.code_round(run_id, "l = 2\n", extra_files={"lib.py": "x = 1\n"})
        r1 = next(j for j in s2["jobs"] if j["slot"] == "reviewer_1")
        for j in s2["jobs"]:
            self.write_reply(j, PASS if j is not r1 else reply_json(
                [F("Important", "lib.py"), F("Important", "app.py", "correctness", reopens="DEC-2", evidence="crash log shows data loss")],
                {"F1-2": {"status": "fixed"}, "F1-3": {"status": "fixed"}}))
        nd = self.ingest(run_id, 20)
        self.assertEqual(self.finding(run_id, "F2-1")["status"], "open")
        self.assertEqual((self.finding(run_id, "F2-2")["status"], self.finding(run_id, "F2-2")["ledger_id"]), ("ledger_reopened", "DEC-2"))
        self.assertEqual((nd["gate"], nd["rework_targets"]), ("LEDGER_REOPEN", ["rework:F2-2"]))
        self.assertEqual(self.loop("snapshot", "--run", run_id, "--actor-family", "gemini", "--no-checks-reason", "t", expected_rc=20)[1]["reason"], "UNRESOLVED_DISPUTE_OR_TIER2_DECISION")
        self.assertEqual(self.loop("approve", "--run", run_id, "--target", "rework:F2-2", "--user-said", "reopen accepted", expected_rc=0)[1]["action"], "REWORK")

    def test_v4_15_batched_approve_is_all_or_nothing(self) -> None:
        run_id = self.start(self.create_task("11-25-batch"), "--config", self.cfg_file(max_code_review_rounds=1))["run_id"]
        self.code_round(run_id, "b = 1\n", reply_json([F("Blocker", "app.py", line=1), F("Blocker", "app.py", line=2)]), PASS)
        nd = self.ingest(run_id, 20)
        self.assertEqual(nd["decision_card"]["approve_targets"][:2], ["dispute:F1-1", "dispute:F1-2"])
        self.assertEqual([o["targets"] for o in nd["decision_card"]["options"]], [["dispute:F1-1", "dispute:F1-2"], [nd["extend_target"]]])
        events = self.state_path(run_id).with_suffix(".events.jsonl")
        before, before_events = self.state_path(run_id).read_bytes(), events.read_bytes()
        self.loop("approve", "--run", run_id, "--target", "dispute:F1-1,dispute:F9-9", "--user-said", "waive", expected_rc=20)
        self.assertEqual((self.state_path(run_id).read_bytes(), events.read_bytes()), (before, before_events))  # no orphan audit events
        self.assertEqual(self.loop("approve", "--run", run_id, "--target", f"dispute:F1-1,dispute:F1-2,{nd['extend_target']}",
                                   "--user-said", "x", expected_rc=20)[1]["reason"], "CONTRADICTORY_APPROVAL")
        ok = self.loop("approve", "--run", run_id, "--target", "dispute:F1-1,dispute:F1-2", "--user-said", "waive both", expected_rc=0)[1]
        self.assertEqual(ok["action"], "FINISH_TASK")
        self.assertEqual(self.state(run_id)["task"]["metrics"]["human_interrupts"], 1)

    def test_v4_16_legacy_v3_run_keeps_v3_behavior(self) -> None:
        v3 = Path(self._tmp.name) / "v3.json"
        cfg = self.base_cfg()
        cfg["schema_version"] = 3
        v3.write_text(json.dumps(cfg))
        tdir = self.create_task("11-25-legacy", with_design=True)
        (self.repo / ledger.LEDGER_REL).write_text('{"id": "DEC-1", "kind": "do", "match": {}, "text": "x"}\n')
        dirty = self.start(tdir, "--config", str(v3), expected_rc=20)  # v3 keeps v3 dirty/tree semantics: no ledger exclusion
        self.assertEqual((dirty["reason"], dirty["files"]), ("DIRTY_WORKTREE", [ledger.LEDGER_REL]))
        (self.repo / ledger.LEDGER_REL).unlink()
        r1 = self.start(tdir, "--config", str(v3))
        run_id = r1["run_id"]
        self.write_reply(r1["jobs"][0], '{"new": [{"file": "design.md", "summary": "missing rollback"}]}')  # v3 still promotes this
        self.assertEqual(self.ingest(run_id)["action"], "REVISE_PLAN")
        st = self.state(run_id)
        self.assertEqual(st["schema_version"], 3)
        self.assertNotIn("p2_credential", st["task"])
        self.assertTrue(self.finding(run_id, "P1-1")["reviewed_fp"].startswith("plan-"))
        self.assertEqual(self.loop("defer", "--run", run_id, "--id", "P1-1", "--verify", "x", expected_rc=20)[1]["reason"], "REQUIRES_V4_RUN")

    def test_v4_17_diff_files_fails_closed_and_repairs_split(self) -> None:
        import importlib.util
        spec = importlib.util.spec_from_file_location("loop_mod", LOOP_PY)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        files, err = mod.diff_files(self.repo, "f" * 40, "HEAD")
        self.assertIsNone(files)
        self.assertIn("git diff failed", err)
        run_id = self.start(self.create_task("11-25-repairs"))["run_id"]
        self.code_round(run_id, "r = 1\n", reply_json([F("Important", "app.py")]), PASS)
        self.ingest(run_id)
        # R2: missing required disposition (semantic, fail-closed still_open) + trailing prose (cosmetic).
        self.code_round(run_id, "r = 2\n", reply_json() + "\nTrailing prose.")
        self.assertEqual([f["id"] for f in self.ingest(run_id)["open_findings"]], ["F1-1"])
        # R3: bare-string disposition + status synonym (both cosmetic).
        self.code_round(run_id, "r = 3\n", '```json\n{"dispositions": {"F1-1": "resolved"}, "new": []}\n```')
        self.assertEqual(self.ingest(run_id)["action"], "FINISH_TASK")
        st = self.state(run_id)
        slot = st["stats"]["slots"]["reviewer_1"]
        self.assertEqual((slot["repair_cosmetic"], slot["repair_semantic"], slot["ingest_repairs"]), (3, 1, 4))
        self.assertEqual((st["task"]["metrics"]["repair_cosmetic"], st["task"]["metrics"]["repair_semantic"]), (4, 1))  # + reviewer_2's unfenced PASS

    def test_v4_18_preflight_blocks_dispatch_without_tokens(self) -> None:
        tdir = self.create_task("11-25-preflight", with_design=True)
        (self.repo / tdir / "check.jsonl").write_text('{"file": "missing/check.py"}\nnot json\n{}\n')
        pf = self.start(tdir)
        self.assertEqual(pf["action"], "FIX_PREFLIGHT")
        self.assertEqual(len(pf["problems"]), 3)
        self.assertEqual(self.state(pf["run_id"])["task"]["jobs"], {})
        (self.repo / tdir / "check.jsonl").write_text('{"file": "app.py"}\n')
        self.assertEqual(self.loop("next", "--run", pf["run_id"], expected_rc=0)[1]["action"], "REVIEW")

    def test_v4_19_replay_is_read_only_and_reports_before_after(self) -> None:
        legacy = _Harness.base_cfg(self)
        legacy["schema_version"] = 3
        legacy["review_policy"]["max_code_review_rounds"] = 3
        cfg = Path(self._tmp.name) / "replay-v3.json"
        cfg.write_text(json.dumps(legacy))
        tdir = self.create_task("11-25-replay")
        hero = f"{tdir}/research/hero_contrast.py"
        run_id = self.start(tdir, "--config", str(cfg))["run_id"]
        self.code_round(run_id, "z = 1\n", reply_json([F("Important", hero), F("Important", "app.py")]), PASS, extra_files={hero: "print(1)\n"},
                        flags=("--attest", f"`python3 {hero}` looked fine by hand"))  # attest prose must not register a check
        self.ingest(run_id)
        s2 = self.code_round(run_id, "z = 2\n")
        for j in s2["jobs"]:
            self.write_reply(j, reply_json(disp={i: {"status": "still_open"} for i in j["required_ids"]}) if j["required_ids"] else PASS)
        self.ingest(run_id)
        s3 = self.code_round(run_id, "z = 3\n")
        for j in s3["jobs"]:
            self.write_reply(j, reply_json(disp={"F1-1": {"status": "still_open"}, "F1-2": {"status": "fixed"}}) if j["required_ids"] else PASS)
        self.ingest(run_id, 20)
        rt = self.repo / ".trellis/.runtime/dev-loop"
        digest = lambda: sorted((str(p), p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest()) for p in rt.rglob("*") if p.is_file())  # noqa: E731
        before = digest()
        rep = self.loop("replay", "--runtime-dir", str(rt), expected_rc=0)[1]
        self.assertEqual(digest(), before)
        self.assertEqual(rep["jobs_replayed"], 6)
        self.assertEqual((rep["p4_r3_halts"]["before"], rep["p4_r3_halts"]["after"]), (1, 0))
        self.assertEqual(rep["p4_r1_r2_audit"]["kept_blocking"], 1)
        self.assertEqual([(f["file"], f["reason"]) for f in rep["p4_r1_r2_audit"]["downgraded"]], [(hero, "task_artifact")])
        self.assertEqual(rep["regression_only"]["jobs"], 2)
        self.assertEqual(rep["p2_legacy_missing_class"], 0)
        self.assertIn("counterfactual", rep["note"])


    def test_v4_20_wrong_mode_payload_and_non_string_evidence_rejected(self) -> None:
        run_id = self.start(self.create_task("11-25-schema"))["run_id"]
        self.code_round(run_id, "w = 1\n", '{"votes": {}}', reply_json([
            {"severity": "Important", "file": ["app.py"], "summary": "s", "failure_scenario": "x"},
            {"severity": 2, "file": "app.py", "summary": "s", "failure_scenario": "x"},
            {"severity": "Important", "file": "app.py", "summary": "s", "failure_scenario": "", "scenario": "alias must not mask it"}]))
        er = self.ingest(run_id, 40)
        self.assertEqual(er["rejected"][0]["slot"], "reviewer_1")  # a votes-only reply never passes a code review
        self.assertIsNone(self.state(run_id)["task"]["slots"]["reviewer_1"]["covered"])
        self.assertEqual(sorted(w["reason"] for w in er["ingested"][0]["unverified_warnings"]), ["missing_failure_scenario", "missing_file", "missing_severity"])

    def test_v4_21_snapshot_gated_on_council_and_rework_of_deferred_p2_obligation(self) -> None:
        tdir = self.create_task("11-25-gate", with_design=True)
        r1 = self.start(tdir)
        run_id = r1["run_id"]
        self.write_reply(r1["jobs"][0], reply_json([F("Blocker", "prd.md", "untestable_acceptance", line=2)]))
        self.ingest(run_id)
        (self.repo / tdir / "prd.md").write_text("# PRD\nAcceptance: run it.\n")
        delta = self.loop("next", "--run", run_id, expected_rc=0)[1]
        self.write_reply(delta["jobs"][0], reply_json(disp={"P1-1": {"status": "still_open"}}))
        self.assertEqual(self.ingest(run_id)["action"], "IMPLEMENT")  # Blocker but not irreversible: deferred to P4
        snap = self.code_round(run_id, "g = 1\n")
        for j in snap["jobs"]:
            self.write_reply(j, reply_json(disp={"P1-1": {"status": "still_open"}}) if j["required_ids"] else reply_json([F("Important", "app.py")]))
        self.assertEqual(self.ingest(run_id)["action"], "REWORK")
        council = self.loop("dispute", "--run", run_id, "--id", "F1-1", "--evidence", "spec", expected_rc=0)[1]
        (self.repo / "app.py").write_text("g = 2\n")
        self.assertEqual(self.snapshot(run_id, expected_rc=20)["reason"], "UNRESOLVED_DISPUTE_OR_TIER2_DECISION")
        (self.repo / "app.py").write_text("g = 1\n")
        for j in council["jobs"]:
            self.write_reply(j, '{"votes": {"F1-1": "dismiss"}}')
        self.assertEqual(self.ingest(run_id)["action"], "REWORK")
        rc = self.loop("dispute", "--run", run_id, "--id", "P1-1", "--evidence", "it passes", expected_rc=0)[1]
        self.write_reply(rc["jobs"][0], reply_json(disp={"P1-1": {"status": "still_open", "evidence": "no"}}))
        self.assertEqual(self.ingest(run_id, 20)["gate"], "TIER2_DISPUTE")
        self.assertEqual(self.loop("approve", "--run", run_id, "--target", "dispute:P1-1,rework:P1-1", "--user-said", "both",
                                   expected_rc=20)[1]["reason"], "CONTRADICTORY_APPROVAL")
        # P4-phase rework of a deferred P2 obligation is not limited by the P2 round cap.
        self.assertEqual(self.loop("approve", "--run", run_id, "--target", "rework:P1-1", "--user-said", "fix it", expected_rc=0)[1]["action"], "REWORK")

    def test_v4_22_p2_slot_coverage_peek_and_late_design(self) -> None:
        tdir = self.create_task("11-25-cover", with_design=True)
        r1 = self.start(tdir, "--risk", "high")
        run_id = r1["run_id"]
        self.assertEqual([j["target"]["options"] for j in r1["jobs"]], [{"reasoningEffort": "high"}, {"effort": "high"}])
        self.write_reply(r1["jobs"][0], reply_json([F("Important", "prd.md", "untestable_acceptance")]))
        self.write_reply(r1["jobs"][1], PASS)
        self.assertEqual(self.ingest(run_id)["action"], "REVISE_PLAN")
        (self.repo / tdir / "prd.md").write_text("# PRD\nAcceptance: `python3 -c 'import app'`.\n")
        delta = self.loop("next", "--run", run_id, expected_rc=0)[1]
        self.assertEqual([(j["slot"], j["required_ids"], j["target"]["options"]) for j in delta["jobs"]],
                         [("reviewer_1", ["P1-1"], {"reasoningEffort": "medium"}), ("reviewer_2", [], {"effort": "medium"})])
        self.write_reply(delta["jobs"][0], reply_json(disp={"P1-1": {"status": "fixed"}}))
        self.write_reply(delta["jobs"][1], PASS)
        self.assertEqual(self.ingest(run_id)["action"], "IMPLEMENT")
        cred = self.state(run_id)["task"]["p2_credential"]
        self.assertEqual(set(cred["slot_fps"].values()), {cred["plan_fp"]})
        st = self.state(run_id)
        st["task"]["p2_credential"] = None  # as if `next --peek` ran before the credential was persisted
        self.state_path(run_id).write_text(json.dumps(st))
        before = self.state_path(run_id).read_bytes()
        self.assertEqual(self.loop("next", "--run", run_id, "--peek", expected_rc=0)[1]["action"], "IMPLEMENT")
        self.assertEqual(self.state_path(run_id).read_bytes(), before)
        self.loop("finish-run", "--run", run_id, "--abort", expected_rc=0)
        shutil.rmtree(self.repo / tdir)

        tdir = self.create_task("11-25-late-design")
        run_id = self.start(tdir)["run_id"]
        (self.repo / tdir / "design.md").write_text("# Design\nNew contract.\n")
        (self.repo / "app.py").write_text("late = 1\n")
        self.assertEqual(self.snapshot(run_id, expected_rc=20)["reason"], "DESIGN_ADDED_REQUIRES_P2")
        run_git(self.repo, "checkout", "--", "app.py")
        self.assertEqual(self.loop("next", "--run", run_id, expected_rc=20)[1]["reason"], "DESIGN_ADDED_REQUIRES_P2")  # implement.md missing
        (self.repo / tdir / "implement.md").write_text("# Implementation\n")
        p2 = self.loop("next", "--run", run_id, expected_rc=0)[1]
        self.assertEqual((p2["action"], p2["mode"]), ("REVIEW", "plan"))

    def test_v4_23_split_hardening(self) -> None:
        outside = Path(self._tmp.name) / "outside"
        outside.mkdir()
        (outside / "prd.md").write_text("# PRD\n")
        (self.repo / ".trellis/tasks").mkdir(parents=True, exist_ok=True)
        os.symlink(outside, self.repo / ".trellis/tasks/evil")
        for bad in (".trellis/tasks/evil", ".trellis/tasks/../tasks/evil"):
            self.assertEqual(self.start(bad, expected_rc=20)["reason"], "INVALID_TASK_DIR")
        (self.repo / ".trellis/tasks/evil").unlink()

        parent = self.create_task("11-25-big", with_design=True)
        r1 = self.start(parent, "--risk", "high")
        run_id = r1["run_id"]
        self.write_reply(r1["jobs"][0], reply_json([F("Blocker", "design.md", "irreversible")],
                                                   split={"reason": "big", "slices": [{"name": "a", "acceptance": "x"}, {"name": "b", "acceptance": "y"}]}))
        self.write_reply(r1["jobs"][1], PASS)
        self.assertEqual(self.ingest(run_id)["action"], "REVISE_PLAN")
        kids = [self.create_task(f"11-25-part-{n}", with_design=True) for n in ("a", "b")]
        for k in kids:
            (self.repo / k / "task.json").write_text(json.dumps({"parent": parent}))
        self.assertEqual(self.loop("split", "--run", run_id, "--children", ",".join(kids), expected_rc=20)[1]["reason"], "PARENT_OBLIGATIONS_UNRESOLVED")
        self.assertEqual(self.loop("approve", "--run", run_id, "--target", "dispute:P1-1", "--user-said", "risk accepted", expected_rc=0)[1]["action"], "SPLIT_TASK")
        (self.repo / kids[0] / "implement.md").unlink()
        before = self.state_path(run_id).read_bytes()
        self.assertEqual(self.loop("split", "--run", run_id, "--children", ",".join(kids), expected_rc=20)[1]["reason"], "PLAN_INCOMPLETE")
        events = self.state_path(run_id).with_suffix(".events.jsonl").read_text()
        self.assertEqual(self.state_path(run_id).read_bytes(), before)
        self.assertNotIn('"split"', events)
        self.assertFalse((self.repo / ".trellis/.runtime/dev-loop/stats.jsonl").exists())  # no orphan SPLIT row
        (self.repo / kids[0] / "implement.md").write_text("# Implementation\n")
        first = self.loop("split", "--run", run_id, "--children", ",".join(kids), expected_rc=0)[1]
        self.assertEqual((first["mode"], len(first["jobs"])), ("plan", 2))  # child keeps the parent's high risk
        self.assertEqual(self.state(run_id)["queue_meta"][kids[1]], {"split_parent": parent, "risk": "high", "sensitive_cli": []})
        for j in first["jobs"]:
            self.write_reply(j, PASS)
        self.ingest(run_id)
        for j in self.code_round(run_id, "part = 'a'\n")["jobs"]:
            self.write_reply(j, PASS)
        self.assertEqual(self.ingest(run_id)["action"], "FINISH_TASK")
        self.assertEqual(self.loop("finish-task", "--run", run_id, "--title", "feat: a", "--summary", "s", expected_rc=0)[1]["action"], "START_NEXT")
        second = self.loop("start", "--run", run_id, "--task-dir", kids[1], expected_rc=0)[1]  # no --risk: must not downgrade
        st = self.state(run_id)["task"]
        self.assertEqual((st["risk"], st["split_parent"], len(second["jobs"])), ("high", parent, 2))

    def test_v4_24_p2_r2_evidence_ref_line_and_irreversible_outside_delta(self) -> None:
        tdir = self.create_task("11-25-anchors", with_design=True)
        (self.repo / tdir / "prd.md").write_text("# PRD\nline two\nline three\n")
        r1 = self.start(tdir)
        run_id = r1["run_id"]
        self.write_reply(r1["jobs"][0], reply_json([F("Important", "prd.md", "untestable_acceptance", line=2)]))
        self.ingest(run_id)
        (self.repo / tdir / "prd.md").write_text("# PRD\nline 2 revised\nline three\n")
        delta = self.loop("next", "--run", run_id, expected_rc=0)[1]
        self.write_reply(delta["jobs"][0], reply_json(
            [F("Important", "design.md", "contract_conflict", line=1, evidence_ref=f"{tdir}/prd.md:2"),
             F("Important", "design.md", "irreversible", line=1)],
            {"P1-1": {"status": "fixed"}}))
        council = self.ingest(run_id)
        self.assertEqual((self.finding(run_id, "P2-1")["status"], self.finding(run_id, "P2-2")["status"]), ("deferred_to_p4", "council_pending"))
        self.assertEqual(self.finding(run_id, "P2-1")["evidence_ref"], f"{tdir}/prd.md:2")
        self.assertEqual(council["mode"], "council")

    def test_v4_25_council_rework_shared_by_findings_upheld_together(self) -> None:
        run_id = self.start(self.create_task("11-25-multi"), "--config", self.cfg_file(max_code_review_rounds=1))["run_id"]
        self.code_round(run_id, "m = 1\n", reply_json([F("Important", "app.py", line=1), F("Important", "app.py", line=2)]), PASS)
        council = self.ingest(run_id)
        for j in council["jobs"]:
            self.write_reply(j, '{"votes": {"F1-1": "uphold", "F1-2": "uphold"}}')
        self.assertEqual(self.ingest(run_id)["action"], "REWORK")
        st = self.state(run_id)["task"]
        self.assertEqual(st["budgets"]["council_rework"], 1)
        self.assertFalse(any(f.get("needs_stop") for f in st["findings"]))

    def test_v4_26_batched_extend_is_order_independent(self) -> None:
        for n, order in enumerate(("dispute-first", "extend-first")):
            tdir = self.create_task(f"11-25-order-{n}")
            run_id = self.start(tdir, "--config", self.cfg_file(max_code_review_rounds=1))["run_id"]
            snap = self.code_round(run_id, f"o = {n}\n", reply_json([F("Blocker", "app.py", line=1), F("Blocker", "app.py", line=2)]), PASS)
            self.ingest(run_id, 20)
            targets = ["dispute:F1-1", f"extend:{snap['candidate_tree']}"]
            res = self.loop("approve", "--run", run_id, "--target", ",".join(targets if n == 0 else targets[::-1]), "--user-said", "go", expected_rc=0)[1]
            self.assertEqual((res["action"], [f["id"] for f in res["open_findings"]]), ("REWORK", ["F1-2"]), order)
            self.loop("finish-run", "--run", run_id, "--abort", expected_rc=0)
            run_git(self.repo, "checkout", "--", "app.py")
            shutil.rmtree(self.repo / tdir)

    def test_v4_27_migration_needs_exact_preauthorized_path(self) -> None:
        tdir = self.create_task("11-25-mig", with_design=True)
        r1 = self.start(tdir, "--sensitive-scope", "db/**")
        run_id = r1["run_id"]
        self.write_reply(r1["jobs"][0], PASS)
        self.ingest(run_id)
        for j in self.code_round(run_id, "mig = 1\n", extra_files={"db/migrations/001.sql": "drop table x;\n"})["jobs"]:
            self.write_reply(j, PASS)
        nd = self.ingest(run_id, 20)
        self.assertEqual((nd["gate"], nd["sensitive_hits"]), ("TIER2_SENSITIVE", ["db/migrations/001.sql"]))


    def test_v4_28_p2_recheck_never_certifies_a_revised_plan(self) -> None:
        tdir = self.create_task("11-25-recheck", with_design=True)
        r1 = self.start(tdir)
        run_id = r1["run_id"]
        self.write_reply(r1["jobs"][0], reply_json([F("Blocker", "prd.md", "untestable_acceptance", line=2)]))
        self.ingest(run_id)
        (self.repo / tdir / "prd.md").write_text("# PRD\nRevised, never fully re-reviewed.\n")
        rc = self.loop("dispute", "--run", run_id, "--id", "P1-1", "--evidence", "criterion is testable", expected_rc=0)[1]
        self.assertEqual(rc["jobs"][0]["scope"], "recheck")
        self.write_reply(rc["jobs"][0], reply_json(disp={"P1-1": {"status": "withdrawn", "evidence": "ok"}}))
        nxt = self.ingest(run_id)
        st = self.state(run_id)["task"]
        self.assertIsNone(st["p2_credential"])  # the recheck only judged P1-1, not the revised plan
        self.assertEqual((nxt["action"], nxt["mode"], nxt["jobs"][0]["scope"]), ("REVIEW", "plan", "plan"))

    def test_v4_29_design_added_after_first_snapshot_halts(self) -> None:
        tdir = self.create_task("11-25-late-p4")
        run_id = self.start(tdir)["run_id"]
        self.code_round(run_id, "p4 = 1\n")
        (self.repo / tdir / "design.md").write_text("# Design\n")
        (self.repo / tdir / "implement.md").write_text("# Implementation\n")
        (self.repo / "app.py").write_text("p4 = 2\n")
        self.assertEqual(self.snapshot(run_id, expected_rc=20)["reason"], "DESIGN_ADDED_REQUIRES_P2")

    def test_v4_30_split_refuses_pending_reviews_and_live_findings(self) -> None:
        parent = self.create_task("11-25-split-live", with_design=True)
        r1 = self.start(parent, "--risk", "high")
        run_id = r1["run_id"]
        self.write_reply(r1["jobs"][0], reply_json([F("Important", "prd.md", "contract_conflict")],
                                                   split={"reason": "big", "slices": [{"name": "a", "acceptance": "x"}, {"name": "b", "acceptance": "y"}]}))
        self.assertEqual(self.ingest(run_id)["action"], "AWAIT_REPLIES")
        kids = [f".trellis/tasks/11-25-sl-{n}" for n in ("a", "b")]
        self.assertEqual(self.loop("split", "--run", run_id, "--children", ",".join(kids), expected_rc=20)[1]["reason"], "SPLIT_PENDING_JOBS")
        self.write_reply(r1["jobs"][1], PASS)
        # Route resolves live parent findings first instead of sending a conflicting SPLIT_TASK.
        self.assertEqual(self.ingest(run_id)["action"], "REVISE_PLAN")
        for k in kids:
            self.create_task(k.rsplit("/", 1)[1])
            (self.repo / k / "task.json").write_text(json.dumps({"parent": parent}))
        res = self.loop("split", "--run", run_id, "--children", ",".join(kids), expected_rc=20)[1]
        self.assertEqual((res["reason"], res["findings"]), ("PARENT_OBLIGATIONS_UNRESOLVED", ["P1-1"]))  # open Important too
        waived = self.loop("approve", "--run", run_id, "--target", "dispute:P1-1", "--user-said", "ok", expected_rc=0)[1]
        self.assertEqual(waived["action"], "SPLIT_TASK")

    def test_v4_31_unsaved_route_mutations_never_reach_the_event_log(self) -> None:
        tdir = self.create_task("11-25-events")
        run_id = self.start(tdir)["run_id"]
        self.code_round(run_id, "e = 1\n", reply_json([F("Important", "app.py")]), PASS)
        self.ingest(run_id)
        (self.repo / tdir / "check.jsonl").write_text("not json\n")  # preflight will refuse the delta dispatch
        (self.repo / "app.py").write_text("e = 2\n")
        res = self.snapshot(run_id)
        self.assertEqual(res["action"], "FIX_PREFLIGHT")
        events = self.state_path(run_id).with_suffix(".events.jsonl").read_text()
        self.assertNotIn("regression_only_skipped", events)  # reviewer_2's skip was computed, never saved
        self.assertNotIn("regression_only_skipped", self.state(run_id)["task"]["metrics"])
        self.assertIn('"task_start"', events)

    def test_v4_32_array_reply_rejected_hash_check_and_quoted_task_dir(self) -> None:
        tdir = self.create_task("11-25-O'Brien")
        script = f"{tdir}/check#prod.py"
        run_id = self.start(tdir)["run_id"]
        snap = self.code_round(run_id, "v = 1\n", '[{"new": []}]', PASS,
                               extra_files={script: "print('ok')\n"}, flags=("--check", f'python3 "{script}"'))
        # Prompt diff command must be valid sh syntax even with apostrophe in task dir, and include the `#` check script.
        prompt_text = Path(snap["jobs"][0]["prompt_path"]).read_text()
        diff_line = next(ln for ln in prompt_text.splitlines() if ln.startswith("- Inspect diff:"))
        first_cmd = diff_line.split("`")[1]
        self.assertEqual(subprocess.run(["/bin/sh", "-n", "-c", first_cmd], capture_output=True).returncode, 0, first_cmd)
        self.assertIn("check#prod.py", prompt_text)
        # Array-wrapped reply must hard-reject (exit 40), never pass!
        err = self.ingest(run_id, 40)
        self.assertEqual(err["rejected"][0]["slot"], "reviewer_1")
        # Blocker against registered check#prod.py stays blocking (not demoted to task_artifact).
        self.write_reply(err["next"]["jobs"][0], reply_json([F("Blocker", script, "correctness")]))
        self.assertEqual(self.ingest(run_id)["action"], "REWORK")
        # Replay must match live masking of explicit empty failure_scenario over scenario alias, and `./` empty file.
        self.write_reply(err["next"]["jobs"][0], reply_json([
            {"severity": "Important", "file": "app.py", "summary": "s", "failure_scenario": "", "scenario": "fallback"},
            {"severity": "Important", "file": "./", "summary": "s2", "failure_scenario": "boom"},
        ]))
        rep = self.loop("replay", "--runtime-dir", str(self.repo / ".trellis/.runtime/dev-loop"), expected_rc=0)[1]
        reasons = {(f["v4"], f["reason"]) for f in rep["findings"]}
        self.assertTrue({("unverified_dropped", "missing_failure_scenario"), ("unverified_dropped", "missing_file")} <= reasons)


if __name__ == "__main__":
    unittest.main()
