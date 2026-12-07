#!/usr/bin/env python3
"""Behavior tests for Dev-Loop v5.1 detached snapshot-worktree runner, 2-family Opus+Carbon pool, & governance."""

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

from devloop import policy, quota as quota_mod, runner, store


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


def _two_family_roles(*, budget: dict | None = None, threshold: int = 120) -> dict:
    return {
        "schema_version": 5,
        "families": {
            "claude": {
                "family": "claude",
                "cli": {"cmd": [sys.executable, "-c", "print('ok')"], "model": "m-opus", "effort": "medium", "output_mode": "stdout"},
                "quota_sources": [{"provider": "claude", "kind": "subscription"}],
            },
            "gemini": {
                "family": "gemini",
                "cli": {"cmd": [sys.executable, "-c", "print('ok')"], "model": "m-carbon", "effort": "medium", "output_mode": "stdout"},
                "quota_sources": [{"provider": "agy-cli", "kind": "subscription", "pool": "Gemini"}],
            },
        },
        "review_order_by_author_family": {
            "gemini": ["claude"],
            "claude": ["gemini"],
        },
        "default_review_order": ["claude", "gemini"],
        "quota_policy": {
            "role_floors": {"reviewer": {"5h": 10.0, "7d": 8.0}},
        },
        "review_policy": {
            "k_caps": {"smoke": 3, "standard": 5, "strict": 8},
            "regression_recheck_line_threshold": threshold,
            "allow_same_family_second_reviewer_in_strict": True,
        },
        "sensitive_globs": ["**/auth/**"],
        "budget": budget or {"max_wall_time_seconds": 3600, "max_review_jobs_per_branch": 20},
    }


def _three_family_roles(*, budget: dict | None = None) -> dict:
    r = _two_family_roles(budget=budget)
    r["families"]["gpt"] = {
        "family": "gpt",
        "cli": {"cmd": [sys.executable, "-c", "print('ok')"], "model": "m-gpt", "effort": "medium", "output_mode": "stdout"},
        "quota_sources": [{"provider": "codex", "kind": "subscription"}],
    }
    r["review_order_by_author_family"] = {
        "gemini": ["gpt", "claude"],
        "claude": ["gpt", "gemini"],
        "gpt": ["claude", "gemini"],
    }
    return r


def _init_repo(root: Path, *, roles: dict | None = None, budget: dict | None = None) -> tuple[Path, Path, Path]:
    repo = root / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "dev@example.com")
    _git(repo, "config", "user.name", "Dev")
    (repo / ".gitignore").write_text("__pycache__/\n*.pyc\n", encoding="utf-8")
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / ".devloop").mkdir(parents=True, exist_ok=True)
    (repo / ".devloop" / "manifest.json").write_text(
        json.dumps({"schema": 1, "gate": [{"name": "ok", "cmd": "true"}]}),
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    _git(repo, "checkout", "-b", "feat/review-test")
    qfile = root / "quota.json"
    qfile.write_text(json.dumps(_quota_payload()), encoding="utf-8")
    rfile = root / "engine_roles.json"
    rfile.write_text(json.dumps(roles or _two_family_roles(budget=budget)), encoding="utf-8")
    return repo, qfile, rfile


def _clean_host_env() -> dict[str, str]:
    return {
        k: v for k, v in os.environ.items()
        if not k.startswith(("ANTIGRAVITY_", "AGY_", "CLAUDECODE", "CLAUDE_CODE_", "CODEX_"))
        and k not in ("DEV_LOOP_AUTHOR_FAMILY", "DEV_LOOP_ROLES_FILE", "DEV_LOOP_REVIEWER_CMD")
    }


def _loop5(
    repo: Path,
    qfile: Path,
    rfile: Path,
    *args: str,
    extra_env: dict[str, str] | None = None,
    clean_host: bool = False,
) -> tuple[int, dict]:
    env = _clean_host_env() if clean_host else dict(os.environ)
    env["DEV_LOOP_QUOTA_FILE"] = str(qfile)
    env["DEV_LOOP_ROLES_FILE"] = str(rfile)
    env["DEV_LOOP_RETRY_BACKOFF_S"] = "0.1"
    if not clean_host and "DEV_LOOP_AUTHOR_FAMILY" not in (extra_env or {}):
        env.setdefault("DEV_LOOP_AUTHOR_FAMILY", "gemini")
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "loop.py"), *args],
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
            repo, qfile, rfile = _init_repo(Path(td))
            rc, _ = _loop5(repo, qfile, rfile, "start", "--goal", "Goal: edit app", "--author-family", "gemini")
            self.assertEqual(rc, 0)
            (repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
            rc, out = _loop5(repo, qfile, rfile, "review")
            self.assertEqual(rc, 20)
            self.assertEqual(out["reason"], "VERIFY_REQUIRED")

    def test_two_family_opus_carbon_pool_l1_and_l2(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v5-2fam-") as td:
            root = Path(td)
            repo, qfile, rfile = _init_repo(root)
            # Gemini author -> L1 picks claude (Opus single-review)
            rc, _ = _loop5(repo, qfile, rfile, "start", "--goal", "Goal: L1 opus", "--author-family", "gemini")
            self.assertEqual(rc, 0)
            (repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
            rc, _ = _loop5(repo, qfile, rfile, "verify")
            self.assertEqual(rc, 0)
            rc, r1 = _loop5(repo, qfile, rfile, "review", "--mode", "external")
            self.assertEqual(rc, 0, msg=r1)
            self.assertEqual([j["family"] for j in r1["jobs"]], ["claude"])
            self.assertFalse(r1["jobs"][0]["same_family_blind"])
            rc, _ = _loop5(repo, qfile, rfile, "finish", "--abort")
            self.assertEqual(rc, 0)

            # Gemini author -> L2 picks claude (cross-family) + gemini (same-family blind 2nd reviewer)
            rc, _ = _loop5(
                repo, qfile, rfile, "start",
                "--goal", "Goal: L2 dual",
                "--profile", "strict",
                "--user-requested-strict",
                "--author-family", "gemini",
            )
            self.assertEqual(rc, 0)
            rc, _ = _loop5(repo, qfile, rfile, "verify")
            self.assertEqual(rc, 0)
            rc, r2 = _loop5(repo, qfile, rfile, "review", "--mode", "external")
            self.assertEqual(rc, 0, msg=r2)
            self.assertEqual([(j["family"], j["same_family_blind"]) for j in r2["jobs"]], [("claude", False), ("gemini", True)])
            for j in r2["jobs"]:
                Path(j["reply_path"]).write_text(json.dumps({"verdict": "ok", "summary": "ok", "findings": []}), encoding="utf-8")
            rc, r2_done = _loop5(repo, qfile, rfile, "review", "--mode", "external")
            self.assertEqual(rc, 0, msg=r2_done)
            rc, fin = _loop5(repo, qfile, rfile, "finish")
            self.assertEqual(rc, 0, msg=fin)
            self.assertIn("[same-family blind]", fin["report"])
            self.assertIn("--mode external", fin["report"])

            # Claude author -> L1 picks gemini (Carbon cross-family); L2 picks gemini + claude
            rc, _ = _loop5(repo, qfile, rfile, "start", "--goal", "Goal: claude author L1", "--author-family", "claude")
            self.assertEqual(rc, 0)
            (repo / "app.py").write_text("VALUE = 3\n", encoding="utf-8")
            rc, _ = _loop5(repo, qfile, rfile, "verify")
            self.assertEqual(rc, 0)
            rc, rc1 = _loop5(repo, qfile, rfile, "review", "--mode", "external")
            self.assertEqual(rc, 0, msg=rc1)
            self.assertEqual([j["family"] for j in rc1["jobs"]], ["gemini"])

    def test_author_family_autodetect_and_target_repo_roles_ignored(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v5-af-") as td:
            root = Path(td)
            repo, qfile, rfile = _init_repo(root)
            # Put an unrelated business RBAC roles.json inside the target repo root!
            (repo / "roles.json").write_text(json.dumps({"admin": ["read", "write"]}), encoding="utf-8")

            # Clean host env without --author-family MUST halt (never silently default to gemini!)
            rc, err = _loop5(repo, qfile, rfile, "start", "--goal", "Goal: missing af", clean_host=True)
            self.assertEqual(rc, 20, msg=err)
            self.assertEqual(err["reason"], "AUTHOR_FAMILY_REQUIRED")

            # CLAUDECODE=1 auto-detects `claude` -> L1 picks `gemini` (never self-reviews) and ignores repo roles.json!
            rc, s_out = _loop5(repo, qfile, rfile, "start", "--goal", "Goal: claude host", clean_host=True, extra_env={"CLAUDECODE": "1"})
            self.assertEqual(rc, 0, msg=s_out)
            self.assertEqual(s_out["author_family"], "claude")
            (repo / "app.py").write_text("VALUE = 10\n", encoding="utf-8")
            rc, _ = _loop5(repo, qfile, rfile, "verify", clean_host=True)
            self.assertEqual(rc, 0)
            rc, rev = _loop5(repo, qfile, rfile, "review", "--mode", "external", clean_host=True)
            self.assertEqual(rc, 0, msg=rev)
            self.assertEqual([j["family"] for j in rev["jobs"]], ["gemini"])

    def test_detached_bounded_wait_attach_snapshot_isolation_and_k_cap(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v5-detach-") as td:
            root = Path(td)
            repo, qfile, rfile = _init_repo(root)
            helper = root / "fake_reviewer.py"
            helper.write_text(
                "import json, pathlib, time\n"
                "time.sleep(0.8)\n"
                "seen = pathlib.Path('app.py').read_text(encoding='utf-8').strip()\n"
                "findings = [\n"
                "  {'severity': 'important', 'file': 'app.py', 'line': 1, 'summary': f'seen={seen} #{i}', 'failure_scenario': 'boom'}\n"
                "  for i in range(1, 9)\n"
                "]\n"
                "print(json.dumps({'verdict': 'issues_found', 'summary': 'checked', 'findings': findings}))\n",
                encoding="utf-8",
            )
            rc, _ = _loop5(repo, qfile, rfile, "start", "--goal", "Goal: bump value", "--author-family", "gemini")
            self.assertEqual(rc, 0)
            (repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
            rc, _ = _loop5(repo, qfile, rfile, "verify")
            self.assertEqual(rc, 0)

            env = {"DEV_LOOP_REVIEWER_CMD": f"{sys.executable} {helper}"}
            rc, r1 = _loop5(repo, qfile, rfile, "review", "--wait", "0", extra_env=env)
            self.assertEqual(rc, 0, msg=r1)
            self.assertEqual(r1["status"], "RUNNING")
            self.assertEqual(r1["pending_slots"], ["reviewer_1"])

            (repo / "app.py").write_text("VALUE = 999\n", encoding="utf-8")
            (repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")

            rc, r2 = _loop5(repo, qfile, rfile, "review", "--wait", "10", extra_env=env)
            self.assertEqual(rc, 0, msg=r2)
            self.assertEqual(r2["review_status"], "COMPLETED")
            self.assertEqual(len(r2["findings"]), 5)
            self.assertEqual(r2["truncated_count"], 3)
            self.assertIn("seen=VALUE = 2", r2["findings"][0]["summary"])

            rc, fin = _loop5(repo, qfile, rfile, "finish")
            self.assertEqual(rc, 0, msg=fin)
            self.assertIn("defer (default)", fin["report"])
            self.assertIn("Truncated 3 lower-priority finding(s)", fin["report"])

    def test_429_retry_and_401_circuit_break_fallback(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v5-fb-") as td:
            root = Path(td)
            repo, qfile, rfile = _init_repo(root, roles=_three_family_roles())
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
                "    sys.stderr.write('HTTP 429 Too Many Requests while checking oauth line 401\\n')\n"
                "    raise SystemExit(1)\n"
                "print(json.dumps({'verdict': 'ok', 'summary': 'fallback ok', 'findings': []}))\n",
                encoding="utf-8",
            )
            rc, _ = _loop5(repo, qfile, rfile, "start", "--goal", "Goal: test fallback", "--author-family", "gemini")
            self.assertEqual(rc, 0)
            (repo / "app.py").write_text("VALUE = 3\n", encoding="utf-8")
            rc, _ = _loop5(repo, qfile, rfile, "verify")
            self.assertEqual(rc, 0)

            env = {"DEV_LOOP_REVIEWER_CMD": f"{sys.executable} {helper} {{family}} {counter}"}
            rc, r = _loop5(repo, qfile, rfile, "review", "--wait", "15", extra_env=env)
            self.assertEqual(rc, 0, msg=r)
            self.assertEqual(r["review_status"], "COMPLETED")
            # gpt hit 401 -> circuit broke -> claude hit 429 (even with word 'oauth'!) -> retried 429 FIRST -> OK!
            self.assertEqual(r["reviewers"]["reviewer_1"]["status"], "AUTH_ERROR")
            self.assertEqual(r["reviewers"]["reviewer_1_fb"]["family"], "claude")
            self.assertEqual(r["reviewers"]["reviewer_1_fb"]["status"], "OK")

    def test_strict_l2_plan_code_delta_isolation_monotonic_ids_and_adopt_guard(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v5-l2-iso-") as td:
            root = Path(td)
            repo, qfile, rfile = _init_repo(root, roles=_two_family_roles(threshold=1))
            rc, _ = _loop5(
                repo, qfile, rfile, "start",
                "--goal", "Goal: auth refactor",
                "--profile", "strict",
                "--user-requested-strict",
                "--author-family", "gemini",
            )
            self.assertEqual(rc, 0)

            # 1. Run plan review first -> MUST NOT satisfy code review!
            rc, p1 = _loop5(repo, qfile, rfile, "review", "--phase", "plan", "--mode", "external")
            self.assertEqual(rc, 0, msg=p1)
            self.assertEqual(len(p1["jobs"]), 1)
            Path(p1["jobs"][0]["reply_path"]).write_text(
                json.dumps({
                    "verdict": "issues_found",
                    "summary": "plan note",
                    "findings": [{"severity": "medium", "file": "app.py", "line": 1, "summary": "plan tip", "failure_scenario": "none"}],
                }),
                encoding="utf-8",
            )
            rc, p2 = _loop5(repo, qfile, rfile, "review", "--phase", "plan", "--mode", "external")
            self.assertEqual(rc, 0, msg=p2)
            self.assertEqual(p2["findings"][0]["id"], "P1")

            (repo / "src" / "auth").mkdir(parents=True)
            (repo / "src" / "auth" / "token.py").write_text("SECRET = 'x'\n", encoding="utf-8")
            rc, v1 = _loop5(repo, qfile, rfile, "verify")
            self.assertEqual(rc, 0, msg=v1)
            self.assertEqual(v1["next"]["action"], "REVIEW")

            # Attempting finish after ONLY plan review MUST halt REVIEW_REQUIRED!
            rc, f_skip = _loop5(repo, qfile, rfile, "finish")
            self.assertEqual(rc, 20, msg=f_skip)
            self.assertEqual(f_skip["reason"], "REVIEW_REQUIRED")

            # 2. Run L2 code review (2 reviewers: claude + gemini) -> F1 Blocker
            rc, c1 = _loop5(repo, qfile, rfile, "review", "--mode", "external")
            self.assertEqual(rc, 0, msg=c1)
            self.assertEqual(len(c1["jobs"]), 2)
            Path(c1["jobs"][0]["reply_path"]).write_text(
                json.dumps({
                    "verdict": "issues_found",
                    "summary": "secret leak",
                    "findings": [{"severity": "blocker", "file": "src/auth/token.py", "line": 1, "summary": "hardcoded secret", "failure_scenario": "leak"}],
                }),
                encoding="utf-8",
            )
            Path(c1["jobs"][1]["reply_path"]).write_text(
                json.dumps({"verdict": "ok", "summary": "ok", "findings": []}),
                encoding="utf-8",
            )
            rc, c2 = _loop5(repo, qfile, rfile, "review", "--mode", "external")
            self.assertEqual(rc, 0, msg=c2)
            self.assertEqual(c2["findings"][0]["id"], "F1")

            # Re-running plan review MUST NOT wipe code Blocker F1!
            rc, p_again = _loop5(repo, qfile, rfile, "review", "--phase", "plan", "--mode", "external", "--force")
            self.assertEqual(rc, 0, msg=p_again)
            Path(p_again["jobs"][0]["reply_path"]).write_text(json.dumps({"verdict": "ok", "summary": "ok", "findings": []}), encoding="utf-8")
            rc, _ = _loop5(repo, qfile, rfile, "review", "--phase", "plan", "--mode", "external")
            self.assertEqual(rc, 0)

            # decide rejects unknown finding ID
            rc, bad_d = _loop5(repo, qfile, rfile, "decide", "--finding", "F99", "--action", "adopt")
            self.assertEqual(rc, 20)
            self.assertEqual(bad_d["reason"], "UNKNOWN_FINDING")

            # Zero-edit adopt on L2 Blocker MUST NOT bypass STRICT_BLOCKER_DECISION_REQUIRED!
            rc, _ = _loop5(repo, qfile, rfile, "decide", "--finding", "F1", "--action", "adopt", "--note", "will fix")
            self.assertEqual(rc, 0)
            rc, f_zero = _loop5(repo, qfile, rfile, "finish")
            self.assertEqual(rc, 20, msg=f_zero)
            self.assertEqual(f_zero["reason"], "STRICT_BLOCKER_DECISION_REQUIRED")

            # 3. Edit auth file -> verify -> triggers L2 delta review; new Blocker MUST get monotonic ID F2 (no F1 collision!)
            (repo / "src" / "auth" / "token.py").write_text("import os\nSECRET = os.environ.get('TOK', '')\n", encoding="utf-8")
            rc, v2 = _loop5(repo, qfile, rfile, "verify")
            self.assertEqual(rc, 0, msg=v2)
            rc, f_need_delta = _loop5(repo, qfile, rfile, "finish")
            self.assertEqual(rc, 20, msg=f_need_delta)
            self.assertEqual(f_need_delta["reason"], "STRICT_DELTA_REVIEW_REQUIRED")

            rc, d1 = _loop5(repo, qfile, rfile, "review", "--mode", "external")
            self.assertEqual(rc, 0, msg=d1)
            Path(d1["jobs"][0]["reply_path"]).write_text(
                json.dumps({
                    "verdict": "issues_found",
                    "summary": "empty default",
                    "findings": [{"severity": "blocker", "file": "src/auth/token.py", "line": 2, "summary": "empty default token", "failure_scenario": "auth bypass"}],
                }),
                encoding="utf-8",
            )
            Path(d1["jobs"][1]["reply_path"]).write_text(json.dumps({"verdict": "ok", "summary": "ok", "findings": []}), encoding="utf-8")
            rc, d2 = _loop5(repo, qfile, rfile, "review", "--mode", "external")
            self.assertEqual(rc, 0, msg=d2)
            self.assertEqual(d2["findings"][0]["id"], "F2")

            # F2 Blocker still blocks finish (old F1 adopt cannot leak onto F2!)
            rc, f_f2 = _loop5(repo, qfile, rfile, "finish")
            self.assertEqual(rc, 20, msg=f_f2)
            self.assertEqual(f_f2["reason"], "STRICT_BLOCKER_DECISION_REQUIRED")

            rc, _ = _loop5(repo, qfile, rfile, "approve", "--kind", "strict_blocker", "--target", "F2", "--user-said", "ok dev default")
            self.assertEqual(rc, 0)
            rc, f_ok = _loop5(repo, qfile, rfile, "finish")
            self.assertEqual(rc, 0, msg=f_ok)
            # Report includes approvals, plan review, AND both F1 and F2 across rounds!
            self.assertIn("ok dev default", f_ok["report"])
            self.assertIn("Plan Review", f_ok["report"])
            self.assertIn("F1", f_ok["report"])
            self.assertIn("F2", f_ok["report"])

    def test_l1_upgrade_to_strict_and_l2_quorum_pause_unlock(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v5-upg-") as td:
            root = Path(td)
            repo, qfile, rfile = _init_repo(root)
            rc, _ = _loop5(repo, qfile, rfile, "start", "--goal", "Goal: edit app", "--author-family", "gemini")
            self.assertEqual(rc, 0)
            (repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
            rc, _ = _loop5(repo, qfile, rfile, "verify")
            self.assertEqual(rc, 0)
            # Complete 1-reviewer L1 review
            rc, r1 = _loop5(repo, qfile, rfile, "review", "--mode", "external")
            self.assertEqual(rc, 0)
            Path(r1["jobs"][0]["reply_path"]).write_text(json.dumps({"verdict": "ok", "summary": "ok", "findings": []}), encoding="utf-8")
            rc, _ = _loop5(repo, qfile, rfile, "review", "--mode", "external")
            self.assertEqual(rc, 0)

            # Now touch sensitive auth path -> verify escalates to strict -> finish MUST reject old L1 review!
            (repo / "src" / "auth").mkdir(parents=True)
            (repo / "src" / "auth" / "check.py").write_text("OK = True\n", encoding="utf-8")
            rc, v2 = _loop5(repo, qfile, rfile, "verify")
            self.assertEqual(rc, 0)
            self.assertEqual(v2["effective_profile"], "strict")
            rc, f_upg = _loop5(repo, qfile, rfile, "finish")
            self.assertEqual(rc, 20, msg=f_upg)
            self.assertEqual(f_upg["reason"], "REVIEW_PROFILE_UPGRADED")

            # Run L2 review where 1 reviewer succeeds and 1 returns unparseable output -> MUST pause INSUFFICIENT_STRICT_REVIEWERS!
            rc, r2 = _loop5(repo, qfile, rfile, "review", "--mode", "external")
            self.assertEqual(rc, 0, msg=r2)
            Path(r2["jobs"][0]["reply_path"]).write_text(json.dumps({"verdict": "ok", "summary": "ok", "findings": []}), encoding="utf-8")
            Path(r2["jobs"][1]["reply_path"]).write_text("not json", encoding="utf-8")
            rc, r2_res = _loop5(repo, qfile, rfile, "review", "--mode", "external")
            self.assertEqual(rc, 20, msg=r2_res)
            self.assertEqual(r2_res["status"], "PAUSED_FOR_DECISION")
            self.assertEqual(r2_res["reason"], "INSUFFICIENT_STRICT_REVIEWERS")

            # status MUST guide `approve --kind review` (not loop on `review`)!
            rc, st_out = _loop5(repo, qfile, rfile, "status")
            self.assertEqual(rc, 0)
            self.assertEqual(st_out["next"]["action"], "PAUSED_FOR_DECISION")
            self.assertIn("approve --kind review", st_out["next"]["command"])

            # Human approves waiver -> finish succeeds and discloses waiver in report!
            rc, _ = _loop5(repo, qfile, rfile, "approve", "--kind", "review", "--target", "insufficient_strict_reviewers", "--user-said", "1 reviewer ok")
            self.assertEqual(rc, 0)
            rc, fin = _loop5(repo, qfile, rfile, "finish")
            self.assertEqual(rc, 0, msg=fin)
            self.assertIn("approve --kind review", fin["report"])

    def test_same_tree_force_fresh_job_dir_and_abort_cleanup(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v5-force-") as td:
            root = Path(td)
            repo, qfile, rfile = _init_repo(root)
            counter = root / "n.txt"
            rev_py = root / "rev.py"
            rev_py.write_text(
                "import json, pathlib, sys\n"
                "p = pathlib.Path(sys.argv[1])\n"
                "n = int(p.read_text()) + 1 if p.exists() else 1\n"
                "p.write_text(str(n))\n"
                "print(json.dumps({'verdict': 'issues_found', 'summary': f'run {n}', 'findings': [{'severity': 'low', 'file': 'app.py', 'line': 1, 'summary': f'run-{n}', 'failure_scenario': 'x'}]}))\n",
                encoding="utf-8",
            )
            rc, _ = _loop5(repo, qfile, rfile, "start", "--goal", "Goal: force test", "--author-family", "gemini")
            self.assertEqual(rc, 0)
            (repo / "app.py").write_text("VALUE = 20\n", encoding="utf-8")
            rc, _ = _loop5(repo, qfile, rfile, "verify")
            self.assertEqual(rc, 0)

            env = {"DEV_LOOP_REVIEWER_CMD": f"{sys.executable} {rev_py} {counter}"}
            rc, r1 = _loop5(repo, qfile, rfile, "review", "--wait", "10", extra_env=env)
            self.assertEqual(rc, 0, msg=r1)
            self.assertEqual(r1["findings"][0]["summary"], "run-1")

            # Same-tree --force MUST NOT read stale Round 1 reply!
            rc, r2 = _loop5(repo, qfile, rfile, "review", "--force", "--wait", "10", extra_env=env)
            self.assertEqual(rc, 0, msg=r2)
            self.assertEqual(r2["findings"][0]["summary"], "run-2")
            self.assertEqual(r2["findings"][0]["id"], "F2")

            # Launch slow running review, then finish --abort -> MUST kill supervisor & remove snap worktree!
            slow = root / "slow.py"
            slow.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
            rc, r_run = _loop5(repo, qfile, rfile, "review", "--force", "--wait", "0", extra_env={"DEV_LOOP_REVIEWER_CMD": f"{sys.executable} {slow}"})
            self.assertEqual(rc, 0)
            self.assertEqual(r_run["status"], "RUNNING")
            state_before = store.load_slice_state(repo)
            assert state_before is not None
            snap_dir = Path(state_before["review"]["snap_dir"])
            self.assertTrue(snap_dir.exists())

            rc, ab = _loop5(repo, qfile, rfile, "finish", "--abort")
            self.assertEqual(rc, 0, msg=ab)
            self.assertFalse(snap_dir.exists())

    def test_missing_cli_fallback_syspath_isolation_and_channel_quota(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v5-syspath-") as td:
            root = Path(td)
            roles = _three_family_roles()
            roles["families"]["gpt"]["cli"]["cmd"] = ["definitely-missing-cli-binary-v5", "{prompt_ptr}"]
            ok_helper = root / "ok_rev.py"
            ok_helper.write_text(
                "import json\nprint(json.dumps({'verdict': 'ok', 'summary': 'clean', 'findings': []}))\n",
                encoding="utf-8",
            )
            roles["families"]["claude"]["cli"]["cmd"] = [sys.executable, str(ok_helper)]
            repo, qfile, rfile = _init_repo(root, roles=roles)

            # Put a poisonous json.py at target repo root -> supervisor (cwd=job_dir) MUST NOT import it!
            (repo / "json.py").write_text("raise RuntimeError('HIJACKED BY CANDIDATE REPO')\n", encoding="utf-8")
            rc, _ = _loop5(repo, qfile, rfile, "start", "--goal", "Goal: isolation test", "--author-family", "gemini")
            self.assertEqual(rc, 0)
            rc, _ = _loop5(repo, qfile, rfile, "verify")
            self.assertEqual(rc, 0)

            # gpt binary missing -> skipped immediately, claude succeeds cleanly despite repo/json.py!
            rc, rev = _loop5(repo, qfile, rfile, "review", "--wait", "10")
            self.assertEqual(rc, 0, msg=rev)
            self.assertEqual(rev["review_status"], "COMPLETED")
            self.assertEqual(rev["reviewers"]["reviewer_1"]["family"], "claude")

            # Channel-aware quota check: when only agy-cli returned data (magpie unavailable), claude MUST NOT be killed!
            agy_only = [{"provider": "agy-cli", "kind": "subscription", "windows": [{"name": "5 hours", "pool": "Gemini", "remaining": 90.0}]}]
            ok_cl, why_cl = policy.eval_family_quota_ok(
                roles["families"]["claude"],
                agy_only,
                roles["quota_policy"],
                parse_balance_fn=quota_mod.parse_balance,
                metered_channels={"agy-cli"},
            )
            self.assertTrue(ok_cl, msg=why_cl)

    def test_branch_budget_cap_timeout_killpg_and_pause_next_step(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v5-bgt-") as td:
            root = Path(td)
            repo, qfile, rfile = _init_repo(root, budget={"max_wall_time_seconds": 3600, "max_review_jobs_per_branch": 1})
            sleeper = root / "hang.py"
            sleeper.write_text("import subprocess, time\nsubprocess.Popen(['sleep', '30'])\ntime.sleep(30)\n", encoding="utf-8")
            rc, _ = _loop5(repo, qfile, rfile, "start", "--goal", "Goal: timeout test", "--author-family", "gemini")
            self.assertEqual(rc, 0)
            (repo / "app.py").write_text("VALUE = 7\n", encoding="utf-8")
            rc, _ = _loop5(repo, qfile, rfile, "verify")
            self.assertEqual(rc, 0)
            env = {
                "DEV_LOOP_REVIEWER_CMD": f"{sys.executable} {sleeper}",
                "DEV_LOOP_REVIEW_TIMEOUT_S": "1",
            }
            rc, r1 = _loop5(repo, qfile, rfile, "review", "--wait", "10", extra_env=env)
            self.assertEqual(rc, 0, msg=r1)
            self.assertEqual(r1["reviewers"]["reviewer_1"]["status"], "TIMEOUT")
            rc, _ = _loop5(repo, qfile, rfile, "finish")
            self.assertEqual(rc, 0)

            rc, _ = _loop5(repo, qfile, rfile, "start", "--goal", "Goal: slice 2", "--author-family", "gemini")
            self.assertEqual(rc, 0)
            (repo / "app.py").write_text("VALUE = 8\n", encoding="utf-8")
            rc, _ = _loop5(repo, qfile, rfile, "verify")
            self.assertEqual(rc, 0)
            rc, r2 = _loop5(repo, qfile, rfile, "review", "--wait", "5", extra_env=env)
            self.assertEqual(rc, 20)
            self.assertEqual(r2["reason"], "BRANCH_BUDGET_EXCEEDED")
            self.assertIn("approve --kind budget", r2["next"]["command"])
            # status MUST also return PAUSED_FOR_DECISION with `approve --kind budget`!
            rc, st_out = _loop5(repo, qfile, rfile, "status")
            self.assertEqual(rc, 0)
            self.assertEqual(st_out["next"]["action"], "PAUSED_FOR_DECISION")
            self.assertIn("approve --kind budget", st_out["next"]["command"])

    def test_supervise_slot_handles_missing_cli_without_crash(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v5-sup-miss-") as td:
            d = Path(td)
            meta = d / "meta.json"
            status_p = d / "slot_status.json"
            meta.write_text(
                json.dumps({
                    "argv": ["no-such-binary-999999"],
                    "snap_dir": str(d),
                    "out_path": str(d / "o"),
                    "err_path": str(d / "e"),
                    "reply_path": str(d / "r"),
                    "status_path": str(status_p),
                    "timeout_s": 5,
                }),
                encoding="utf-8",
            )
            rc = runner.supervise_slot(meta)
            self.assertEqual(rc, 1)
            sdata = json.loads(status_p.read_text(encoding="utf-8"))
            self.assertEqual(sdata["status"], "CLI_UNAVAILABLE")
            self.assertTrue(sdata["circuit_break"])

    def test_live_roles_cli_readonly_sandbox_without_plan_mode(self) -> None:
        roles = json.loads((SCRIPTS_DIR.parent / "roles.json").read_text(encoding="utf-8"))
        snap_dir = Path("/tmp/snap")
        job_dir = Path("/tmp/job")
        prompt_path = job_dir / "prompt.md"
        reply_path = job_dir / "reply.txt"

        cl_argv, _, _, _ = runner.build_cli_command(
            "claude",
            roles["families"]["claude"],
            strict=True,
            snap_dir=snap_dir,
            job_dir=job_dir,
            prompt_path=prompt_path,
            reply_path=reply_path,
        )
        self.assertNotIn("plan", cl_argv)
        self.assertEqual(cl_argv[cl_argv.index("--permission-mode") + 1], "bypassPermissions")
        tools = set(cl_argv[cl_argv.index("--tools") + 1].split(","))
        self.assertTrue({"Read", "Glob", "Grep", "WebFetch", "WebSearch"}.issubset(tools))
        self.assertTrue(tools.isdisjoint({"Edit", "Write", "NotebookEdit", "Bash"}))
        disallowed = set(cl_argv[cl_argv.index("--disallowedTools") + 1].split(","))
        self.assertTrue({"Edit", "Write", "NotebookEdit", "Bash", "mcp__magpie__run_code"}.issubset(disallowed))

        gy_argv, _, _, _ = runner.build_cli_command(
            "gemini",
            roles["families"]["gemini"],
            strict=True,
            snap_dir=snap_dir,
            job_dir=job_dir,
            prompt_path=prompt_path,
            reply_path=reply_path,
        )
        self.assertNotIn("--mode", gy_argv)
        self.assertNotIn("plan", gy_argv)
        self.assertIn("--sandbox", gy_argv)
        self.assertIn("--disable-slash-commands", gy_argv)
        settings = json.loads(gy_argv[gy_argv.index("--settings") + 1])
        self.assertTrue(settings["enableTerminalSandbox"])
        self.assertEqual(settings["toolPermission"], "proceed-in-sandbox")
        self.assertTrue({"read_file(*)", "mcp(*)", "read_url(*)"}.issubset(set(settings["permissions"]["allow"])))
        self.assertTrue({"write_file(*)", "execute_url(*)", "mcp(magpie/run_code)"}.issubset(set(settings["permissions"]["deny"])))


if __name__ == "__main__":
    unittest.main()
