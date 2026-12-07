#!/usr/bin/env python3
"""Behavior tests for Dev-Loop v5.1 S1 skeleton (pure core + real-git CLI)."""

from __future__ import annotations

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

from devloop import policy, review, state as st, store


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(["git", *args], cwd=str(repo), text=True, capture_output=True, check=True)
    return res.stdout.strip()


def _init_repo(root: Path, *, manifest: dict | None = None) -> Path:
    repo = root / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "dev@example.com")
    _git(repo, "config", "user.name", "Dev")
    (repo / ".gitignore").write_text("__pycache__/\n*.pyc\n", encoding="utf-8")
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (repo / "test_app.py").write_text(
        "import unittest\nfrom app import add\n\n"
        "class T(unittest.TestCase):\n"
        "    def test_add(self):\n"
        "        self.assertEqual(add(1, 2), 3)\n",
        encoding="utf-8",
    )
    if manifest is not None:
        (repo / ".devloop").mkdir(parents=True, exist_ok=True)
        (repo / ".devloop" / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    _git(repo, "checkout", "-b", "feat/v5-test")
    return repo


def _loop(repo: Path, *args: str, extra_env: dict[str, str] | None = None) -> tuple[int, dict]:
    env = {
        **os.environ,
        "DEV_LOOP_QUOTA_FILE": str(repo / ".git" / "empty_quota.json"),
        "DEV_LOOP_AUTHOR_FAMILY": "gemini",
    }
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


_loop5 = _loop


class TestV5PureCore(unittest.TestCase):
    def test_agent_cannot_self_select_strict(self) -> None:
        prof, notes = st.initial_profile("strict", user_requested_strict=False)
        self.assertEqual(prof, "standard")
        self.assertTrue(notes)
        prof2, _ = st.initial_profile("strict", user_requested_strict=True)
        self.assertEqual(prof2, "strict")

    def test_mechanical_profile_floors_and_smoke_eligibility(self) -> None:
        # Purely added script + md edit -> eligible for smoke
        p, _ = st.compute_effective_profile(
            "smoke",
            user_requested_strict=False,
            status_entries=[("A", "scripts/eval_once.py"), ("M", "README.md")],
            manifest_protect=["roles.json"],
            sensitive_globs=["**/auth/**"],
        )
        self.assertEqual(p, "smoke")
        # Modifying existing .py file -> auto-elevates to standard
        p2, r2 = st.compute_effective_profile(
            "smoke",
            user_requested_strict=False,
            status_entries=[("M", "app.py")],
            manifest_protect=[],
            sensitive_globs=[],
        )
        self.assertEqual(p2, "standard")
        self.assertTrue(any("smoke_ineligible_modified" in x for x in r2))
        # Adding conftest.py -> auto-elevates to standard
        p3, _ = st.compute_effective_profile(
            "smoke",
            user_requested_strict=False,
            status_entries=[("A", "tests/conftest.py")],
            manifest_protect=[],
            sensitive_globs=[],
        )
        self.assertEqual(p3, "standard")
        # Touching sensitive path or .devloop/manifest.json -> strict
        p4, _ = st.compute_effective_profile(
            "smoke",
            user_requested_strict=False,
            status_entries=[("M", "src/auth/login.py")],
            manifest_protect=[],
            sensitive_globs=["**/auth/**"],
        )
        self.assertEqual(p4, "strict")
        p5, _ = st.compute_effective_profile(
            "standard",
            user_requested_strict=False,
            status_entries=[("M", ".devloop/manifest.json")],
            manifest_protect=[],
            sensitive_globs=[],
        )
        self.assertEqual(p5, "strict")

    def test_examiner_disclosure_ignores_new_tests_and_flags_existing(self) -> None:
        res = policy.classify_examiner_changes(
            status_entries=[
                ("A", "tests/test_brand_new.py"),
                ("M", "tests/test_existing.py"),
                ("D", "tests/test_old.py"),
                ("M", "pytest.ini"),
                ("M", "scripts/lint_repo.py"),
            ],
            gate_cmds=["python3 scripts/lint_repo.py"],
            repo_files={"tests/test_existing.py", "tests/test_old.py", "pytest.ini", "scripts/lint_repo.py"},
        )
        self.assertEqual(res["modified_or_renamed"], ["tests/test_existing.py"])
        self.assertEqual(res["deleted_tests"], ["tests/test_old.py"])
        self.assertEqual(res["config_changed"], ["pytest.ini", "scripts/lint_repo.py"])

    def test_k_cap_and_parse_failure_never_passes(self) -> None:
        findings = [
            {"severity": "low", "file": "a.py", "line": i, "summary": f"low {i}"}
            for i in range(6)
        ] + [{"severity": "blocker", "file": "b.py", "line": 1, "summary": "real crash"}]
        capped, trunc = policy.truncate_findings(findings, 3)
        self.assertEqual(len(capped), 3)
        self.assertEqual(trunc, 4)
        self.assertEqual(capped[0]["severity"], "blocker")

        parsed, err = review.parse_review_reply("not json at all", reviewer_slot="r1", family="gpt")
        self.assertIsNone(parsed)
        self.assertIsNotNone(err)

    def test_report_pins_unaddressed_and_includes_unverified_surface(self) -> None:
        s = st.new_slice_state(
            slice_id="sl-1",
            branch="feat/x",
            base_sha="abc1234567",
            goal="Add specimen",
            mechanism="simple cli",
            non_goals=["OS sandbox"],
            acceptance=[{"id": "A1", "kind": "show", "cmd": "echo hi"}],
            requested_profile="standard",
            effective_profile="standard",
            user_requested_strict=False,
            author_family="gemini",
            created_at="2026-12-06T00:00:00+00:00",
        )
        s["verify"] = {
            "tree_sha": "tree111111",
            "manifest_hash": "mh",
            "passed": True,
            "results": [{"kind": "gate", "name": "unit", "cmd": "true", "rc": 0, "elapsed_s": 0.1, "ok": True}],
            "specimens": [{"id": "A1", "cmd": "echo hi", "rc": 0, "elapsed_s": 0.05, "output": "hi"}],
            "examiner_changes": {"modified_or_renamed": ["test_a.py"], "deleted_tests": [], "config_changed": []},
        }
        s["review"] = {
            "status": "COMPLETED",
            "tree_sha": "tree000000",
            "findings": [
                {"id": "F1", "severity": "important", "file": "a.py", "line": 10, "summary": "edge case", "failure_scenario": "empty input"},
                {"id": "F2", "severity": "low", "file": "a.py", "line": 20, "summary": "naming", "failure_scenario": "none"},
            ],
            "truncated_count": 2,
            "reviewers": {"r1": {"family": "gpt", "status": "OK"}},
        }
        s["dispositions"] = {"F2": {"action": "adopt", "note": "renamed"}}
        md = review.render_final_report(s, {"slices_completed": 1, "review_jobs": 1, "reviewer_seconds": 12.0}, commit_sha="def9876543")
        self.assertIn("## 1. Contract & Outcome", md)
        self.assertIn("## 3. Specimens (`show:`)", md)
        self.assertIn("### Rejected / Unaddressed Findings (Pinned)", md)
        self.assertIn("defer (default)", md)
        self.assertIn("## 5. Unverified Surface", md)
        self.assertIn("Post-review edits verified by deterministic tests only", md)
        self.assertIn("Truncated 2 lower-priority finding(s)", md)


class TestV5EndToEndGit(unittest.TestCase):
    def test_smoke_lifecycle_specimen_cache_and_zero_repo_dirt(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v5-e2e-") as td:
            manifest = {
                "schema": 1,
                "gate": [{"name": "unit", "cmd": f"{sys.executable} -m unittest -q"}],
                "protect": ["app.py"],
            }
            repo = _init_repo(Path(td), manifest=manifest)
            rc, out = _loop5(
                repo, "start",
                "--goal", "Goal: Add standalone note script\nNon-goal: touching app.py",
                "--mechanism", "single helper script",
                "--profile", "smoke",
                "--accept", f"pass: {sys.executable} helper.py",
                "--accept", f"show: {sys.executable} helper.py",
            )
            self.assertEqual(rc, 0, msg=out)
            self.assertEqual(out["effective_profile"], "smoke")

            (repo / "helper.py").write_text('print("specimen-output-ok")\n', encoding="utf-8")
            (repo / "icon.bin").write_bytes(b"\xcb\x00\xffbinary-blob")
            rc, v1 = _loop5(repo, "verify")
            self.assertEqual(rc, 0, msg=v1)
            self.assertFalse(v1["cached"])
            self.assertEqual(v1["effective_profile"], "smoke")
            self.assertEqual(len(v1["verify"]["specimens"]), 1)
            self.assertIn("specimen-output-ok", v1["verify"]["specimens"][0]["output"])

            # Second verify on unchanged tree hits 0s cache
            rc, v2 = _loop5(repo, "verify")
            self.assertEqual(rc, 0, msg=v2)
            self.assertTrue(v2["cached"])

            # Smoke profile requires 0 reviewers so finish succeeds without --skip-review
            rc, fin = _loop5(repo, "finish", "--message", "add helper")
            self.assertEqual(rc, 0, msg=fin)
            self.assertFalse(fin["adopted_existing_commit"])
            self.assertIn("## 5. Unverified Surface", fin["report"])
            self.assertIn("specimen-output-ok", fin["report"])
            # Zero untracked runtime dirt in repo!
            self.assertEqual(_git(repo, "status", "--porcelain"), "")
            # stats.jsonl recorded
            stats_lines = store.stats_jsonl_path(repo).read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(stats_lines), 1)
            self.assertEqual(json.loads(stats_lines[0])["terminal_state"], "DONE")

    def test_base_manifest_self_protect_and_fast_static_halt(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v5-prot-") as td:
            marker_file = Path(td) / "gate_ran.txt"
            manifest = {
                "schema": 1,
                "gate": [{"name": "touch", "cmd": f"{sys.executable} -c \"open('{marker_file}', 'w').write('ran')\""}],
                "protect": ["app.py"],
            }
            repo = _init_repo(Path(td), manifest=manifest)
            rc, _ = _loop5(repo, "start", "--goal", "Goal: edit manifest", "--profile", "smoke", "--accept", "show: echo ok")
            self.assertEqual(rc, 0)
            # Attacker tries to clear gates in candidate manifest.json
            (repo / ".devloop" / "manifest.json").write_text(json.dumps({"schema": 1, "gate": []}), encoding="utf-8")
            rc, v = _loop5(repo, "verify")
            self.assertEqual(rc, 20)
            self.assertEqual(v["status"], "PAUSED_FOR_DECISION")
            self.assertEqual(v["reason"], "PROTECT_APPROVAL_REQUIRED")
            self.assertIn(".devloop/manifest.json", v["paths"])
            self.assertEqual(v["effective_profile"], "strict")
            # Slow gate MUST NOT have run during 50ms static halt!
            self.assertFalse(marker_file.exists())

            # Approve protected manifest edit -> base gate still runs (candidate gate=[] ignored!)
            rc, _ = _loop5(repo, "approve", "--kind", "protect", "--target", ".devloop/manifest.json", "--user-said", "approved")
            self.assertEqual(rc, 0)
            rc, v2 = _loop5(repo, "verify")
            self.assertEqual(rc, 0, msg=v2)
            self.assertTrue(marker_file.exists())

    def test_unauthorized_suppression_halts_before_gates(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v5-slop-") as td:
            marker_file = Path(td) / "gate_ran.txt"
            manifest = {
                "schema": 1,
                "gate": [{"name": "touch", "cmd": f"{sys.executable} -c \"open('{marker_file}', 'w').write('ran')\""}],
            }
            repo = _init_repo(Path(td), manifest=manifest)
            rc, _ = _loop5(repo, "start", "--goal", "Goal: add fn")
            self.assertEqual(rc, 0)
            (repo / "app.py").write_text("def add(a, b):\n    try:\n        return a + b\n    except Exception:\n        pass\n", encoding="utf-8")
            rc, v = _loop5(repo, "verify")
            self.assertEqual(rc, 20)
            self.assertEqual(v["reason"], "UNAUTHORIZED_SUPPRESSIONS")
            self.assertFalse(marker_file.exists())

    def test_red_acceptance_language_agnostic(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v5-red-") as td:
            repo = _init_repo(Path(td))
            rc, _ = _loop5(
                repo, "start",
                "--goal", "Goal: add sub",
                "--profile", "standard",
                "--accept", f"red: {sys.executable} -m unittest test_sub.py",
            )
            self.assertEqual(rc, 0)
            # First write a bogus test that already passes at base -> must fail ACCEPTANCE_NOT_RED_AT_BASE
            (repo / "test_sub.py").write_text("import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n", encoding="utf-8")
            rc, v_bad = _loop5(repo, "verify")
            self.assertEqual(rc, 20)
            self.assertEqual(v_bad["reason"], "ACCEPTANCE_NOT_RED_AT_BASE")

            # Now write a genuine failing test + implementation -> red at base, green on candidate!
            (repo / "test_sub.py").write_text(
                "import unittest\nfrom app import sub\nclass T(unittest.TestCase):\n    def test_sub(self): self.assertEqual(sub(5, 2), 3)\n",
                encoding="utf-8",
            )
            (repo / "app.py").write_text("def add(a, b):\n    return a + b\n\ndef sub(a, b):\n    return a - b\n", encoding="utf-8")
            rc, v_ok = _loop5(repo, "verify")
            self.assertEqual(rc, 0, msg=v_ok)
            self.assertTrue(v_ok["verify"]["passed"])

    def test_deleted_test_requires_decide_and_idempotent_finish_and_branch_budget(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v5-del-") as td:
            repo = _init_repo(Path(td))
            rc, _ = _loop5(repo, "start", "--goal", "Goal: replace test_app", "--profile", "smoke", "--accept", "pass: true")
            self.assertEqual(rc, 0)
            (repo / "test_app.py").unlink()
            (repo / "test_new.py").write_text("import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n", encoding="utf-8")
            rc, v = _loop5(repo, "verify")
            self.assertEqual(rc, 0, msg=v)
            # Deleting existing test elevates smoke -> standard
            self.assertEqual(v["effective_profile"], "standard")
            self.assertEqual(v["verify"]["examiner_changes"]["deleted_tests"], ["test_app.py"])

            # Complete external 1-round review (standard profile requires 1 reviewer)
            rc, rev1 = _loop5(repo, "review", "--mode", "external")
            self.assertEqual(rc, 0, msg=rev1)
            for job in rev1.get("jobs") or []:
                Path(job["reply_path"]).write_text(json.dumps({"verdict": "ok", "summary": "ok", "findings": []}), encoding="utf-8")
            rc, rev2 = _loop5(repo, "review", "--mode", "external")
            self.assertEqual(rc, 0, msg=rev2)

            # Finish blocks until deleted-test reason recorded
            rc, f1 = _loop5(repo, "finish")
            self.assertEqual(rc, 20)
            self.assertEqual(f1["reason"], "DELETED_TEST_REASON_REQUIRED")

            rc, _ = _loop5(repo, "decide", "--deleted-test", "test_app.py", "--note", "superseded by test_new.py")
            self.assertEqual(rc, 0)

            # Pre-commit matching candidate_tree manually -> finish adopts idempotently!
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "pre-committed slice 1")
            rc, f2 = _loop5(repo, "finish")
            self.assertEqual(rc, 0, msg=f2)
            self.assertTrue(f2["adopted_existing_commit"])

            # Slice 2 on same branch accumulates branch budget!
            rc, _ = _loop5(repo, "start", "--goal", "Goal: add doc", "--profile", "smoke", "--accept", "show: cat NOTES.md")
            self.assertEqual(rc, 0)
            (repo / "NOTES.md").write_text("# Notes\n", encoding="utf-8")
            rc, _ = _loop5(repo, "verify")
            self.assertEqual(rc, 0)
            rc, f3 = _loop5(repo, "finish")
            self.assertEqual(rc, 0, msg=f3)
            budget = store.load_branch_budget(repo, "feat/v5-test")
            self.assertEqual(budget["slices_started"], 2)
            self.assertEqual(budget["slices_completed"], 2)
            self.assertEqual(budget["verify_runs"], 2)

    def test_worktree_lock_blocks_mutation_but_status_is_lock_free(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v5-lock-") as td:
            repo = _init_repo(Path(td))
            rc, _ = _loop5(repo, "start", "--goal", "Goal: lock test")
            self.assertEqual(rc, 0)
            with store.WorktreeLock(repo):
                rc_s, st_out = _loop5(repo, "status")
                self.assertEqual(rc_s, 0, msg=st_out)
                self.assertEqual(st_out["status"], "OK")
                rc_v, v_out = _loop5(repo, "verify")
                self.assertEqual(rc_v, 20)
                self.assertEqual(v_out["reason"], "WORKTREE_LOCKED")

    def test_glob_doublestar_first_level_and_dir_protect(self) -> None:
        self.assertEqual(
            policy.match_globs(["src/index.ts", "src/sub/index.ts", "other/index.ts"], ["src/**/*.ts"]),
            ["src/index.ts", "src/sub/index.ts"],
        )
        self.assertEqual(
            policy.check_protect_hits(["src/auth/token.py", "src/auth", "src/other.py"], ["src/auth"]),
            ["src/auth", "src/auth/token.py"],
        )
        p_cfg, _ = st.compute_effective_profile(
            "smoke",
            user_requested_strict=False,
            status_entries=[("A", "web/vite.config.ts")],
            manifest_protect=[],
            sensitive_globs=[],
        )
        self.assertEqual(p_cfg, "standard")
        p_ci, _ = st.compute_effective_profile(
            "smoke",
            user_requested_strict=False,
            status_entries=[("A", ".circleci/config.yml")],
            manifest_protect=[],
            sensitive_globs=[],
        )
        self.assertEqual(p_ci, "standard")

    def test_red_new_source_plus_new_test_and_revalidation_on_test_edit(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v5-red-new-") as td:
            repo = _init_repo(Path(td))
            rc, _ = _loop5(
                repo, "start",
                "--goal", "Goal: add calc module",
                "--accept", f"red: {sys.executable} -m unittest test_calc.py",
            )
            self.assertEqual(rc, 0)
            # Add BOTH new source file (A) and new test file (A): source MUST NOT leak into base!
            (repo / "calc.py").write_text("def mul(a, b):\n    return a * b\n", encoding="utf-8")
            (repo / "test_calc.py").write_text(
                "import unittest\nfrom calc import mul\nclass T(unittest.TestCase):\n"
                "    def test_mul(self): self.assertEqual(mul(3, 4), 12)\n",
                encoding="utf-8",
            )
            rc, v1 = _loop5(repo, "verify")
            self.assertEqual(rc, 0, msg=v1)
            self.assertTrue(v1["verify"]["passed"])
            # Now weaken test_calc.py to pass trivially -> red baseline MUST re-run and fail!
            (repo / "test_calc.py").write_text(
                "import unittest\nclass T(unittest.TestCase):\n    def test_mul(self): self.assertTrue(True)\n",
                encoding="utf-8",
            )
            rc, v2 = _loop5(repo, "verify")
            self.assertEqual(rc, 20, msg=v2)
            self.assertEqual(v2["reason"], "ACCEPTANCE_NOT_RED_AT_BASE")

    def test_git_mv_suppression_no_false_positive_excuse_audit_and_waiver(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v5-mv-") as td:
            repo = _init_repo(Path(td))
            (repo / "legacy.py").write_text("X = 1  # noqa: F401\n", encoding="utf-8")
            _git(repo, "add", "legacy.py")
            _git(repo, "commit", "-m", "add legacy with noqa")

            rc, _ = _loop5(repo, "start", "--goal", "Goal: rename legacy and add workaround note")
            self.assertEqual(rc, 0)
            _git(repo, "mv", "legacy.py", "renamed.py")
            # Legitimate workaround comment -> warn-only audit, MUST NOT hard-block verify!
            (repo / "app.py").write_text(
                "# Safari flexbox workaround for layout\ndef add(a, b):\n    return a + b\n",
                encoding="utf-8",
            )
            rc, v1 = _loop5(repo, "verify")
            self.assertEqual(rc, 0, msg=v1)
            self.assertTrue(any("excuse-comment" in a.get("text", "") for a in v1["verify"]["suppression_audits"]))

            # Platform skipif blocks by default, and human `approve --kind suppression` unlocks cleanly!
            (repo / "test_app.py").write_text(
                "import sys, unittest\nfrom app import add\n\n"
                "class T(unittest.TestCase):\n"
                "    @unittest.skipIf(sys.platform == 'win32', 'posix only')\n"
                "    def test_add(self):\n"
                "        self.assertEqual(add(1, 2), 3)\n",
                encoding="utf-8",
            )
            rc, v2 = _loop5(repo, "verify")
            self.assertEqual(rc, 20, msg=v2)
            self.assertEqual(v2["reason"], "UNAUTHORIZED_SUPPRESSIONS")
            rc, ap = _loop5(
                repo, "approve",
                "--kind", "suppression",
                "--target", "test_app.py:test-skip:unittest.skipIf",
                "--user-said", "approved platform guard",
            )
            self.assertEqual(rc, 0, msg=ap)
            rc, v3 = _loop5(repo, "verify")
            self.assertEqual(rc, 0, msg=v3)

    def test_main_branch_guard_acceptance_floor_mutated_tree_and_absolute_next_cmd(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v5-guards-") as td:
            manifest = {
                "schema": 1,
                "gate": [{"name": "dirty", "cmd": f"{sys.executable} -c \"open('dirty_out.txt', 'w').write('x')\""}],
                "verify": [{
                    "name": "art-check",
                    "cmd": "true",
                    "covers": ["app.py"],
                    "artifacts": ["report.json"],
                }],
            }
            repo = _init_repo(Path(td), manifest=manifest)
            # Refuses starting on main branch
            _git(repo, "checkout", "main")
            rc, m_out = _loop5(repo, "start", "--goal", "Goal: on main")
            self.assertEqual(rc, 20)
            self.assertEqual(m_out["reason"], "MAIN_BRANCH_FORBIDDEN")

            _git(repo, "checkout", "feat/v5-test")
            # L0 smoke without pass:/show: rejected
            rc, s_bad = _loop5(repo, "start", "--goal", "Goal: no accept", "--profile", "smoke")
            self.assertEqual(rc, 20)
            self.assertEqual(s_bad["reason"], "ACCEPTANCE_REQUIRED_FOR_PROFILE")

            # Valid start returns absolute loop.py path in next.command
            rc, s_ok = _loop5(repo, "start", "--goal", "Goal: check verify guards")
            self.assertEqual(rc, 0, msg=s_ok)
            self.assertIn(str((SCRIPTS_DIR / "loop.py").resolve()), s_ok["next"]["command"])

            # Missing verify artifact fails verify
            (repo / "app.py").write_text("def add(a, b):\n    return a + b + 0\n", encoding="utf-8")
            rc, v_art = _loop5(repo, "verify")
            self.assertEqual(rc, 20, msg=v_art)
            self.assertEqual(v_art["failed_stage"], "verify:art-check")
            if (repo / "dirty_out.txt").exists():
                (repo / "dirty_out.txt").unlink()

            # Mutated tree by gate (without failing verify rule) triggers VERIFY_MUTATED_TREE
            (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
            (repo / "new_file.py").write_text("X = 1\n", encoding="utf-8")
            rc, v_mut = _loop5(repo, "verify")
            self.assertEqual(rc, 20, msg=v_mut)
            self.assertEqual(v_mut["reason"], "VERIFY_MUTATED_TREE")


if __name__ == "__main__":
    unittest.main()
