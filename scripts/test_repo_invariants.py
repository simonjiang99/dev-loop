#!/usr/bin/env python3
"""Repository invariant tests: AST purity, Python 3.9 compat, suppressions, schemas, prompt & CLI contracts."""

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
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

lint_repo = importlib.import_module("lint_repo")


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=str(repo), text=True, capture_output=True, check=True)


def _copy_minimal_repo(dst: Path) -> Path:
    (dst / "scripts" / "devloop").mkdir(parents=True)
    (dst / "scripts" / "probe").mkdir(parents=True)
    (dst / "prompts").mkdir(parents=True)
    (dst / ".devloop").mkdir(parents=True)
    for rel in (
        ".devloop/manifest.json",
        "roles.json",
        "scripts/loop.py",
        "scripts/lint_repo.py",
        "scripts/devloop/__init__.py",
        "scripts/devloop/kernel.py",
        "scripts/devloop/ledger.py",
        "scripts/devloop/policy.py",
        "scripts/devloop/quota.py",
        "scripts/probe/devloop_probe.py",
    ):
        shutil.copy2(REPO_ROOT / rel, dst / rel)
    for p in (REPO_ROOT / "prompts").glob("*.md"):
        shutil.copy2(p, dst / "prompts" / p.name)
    if (REPO_ROOT / "SKILL.md").is_file():
        shutil.copy2(REPO_ROOT / "SKILL.md", dst / "SKILL.md")
    return dst


class TestRepoInvariants(unittest.TestCase):
    def test_live_repo_passes_all_invariants(self) -> None:
        errs = lint_repo.lint_all(REPO_ROOT, run_py39_import=True)
        self.assertEqual(errs, [], msg="\n".join(errs))

    def test_devloop_purity_catches_impure_imports_and_io(self) -> None:
        with tempfile.TemporaryDirectory(prefix="lint-purity-") as td:
            root = _copy_minimal_repo(Path(td))
            (root / "scripts" / "devloop" / "policy.py").write_text(
                "from __future__ import annotations\nimport subprocess\nfrom urllib import request\n",
                encoding="utf-8",
            )
            (root / "scripts" / "devloop" / "quota.py").write_text(
                "from __future__ import annotations\nimport os\ndef f() -> None:\n    open('x')\n",
                encoding="utf-8",
            )
            (root / "scripts" / "probe" / "devloop_probe.py").write_text(
                "from scripts.devloop import policy\n",
                encoding="utf-8",
            )
            errs = lint_repo.check_devloop_purity(root)
            joined = "\n".join(errs)
            self.assertIn("forbidden impure import `subprocess`", joined)
            self.assertIn("forbidden impure import `urllib.request`", joined)
            self.assertIn("pure module cannot import `os`", joined)
            self.assertIn("pure module cannot call `open()`", joined)
            self.assertIn("probe module must stay decoupled from `scripts.devloop`", joined)

    def test_py39_compat_catches_missing_future_and_310_runtime_apis(self) -> None:
        with tempfile.TemporaryDirectory(prefix="lint-py39-") as td:
            root = _copy_minimal_repo(Path(td))
            (root / "scripts" / "bad_py310.py").write_text(
                "import datetime as dt\n"
                "import tomllib\n"
                "from typing import Self\n"
                "def f(x: int | str) -> bool:\n"
                "    _ = dt.UTC\n"
                "    _ = list(zip([1], [2], strict=True))\n"
                "    return isinstance(x, int | str)\n",
                encoding="utf-8",
            )
            errs = lint_repo.check_py39_compat(root, run_py39_import=False)
            joined = "\n".join(errs)
            self.assertIn("from __future__ import annotations", joined)
            self.assertIn("`tomllib` requires Python 3.11+", joined)
            self.assertIn("`typing.Self` requires Python 3.10+", joined)
            self.assertIn("`dt.UTC` requires Python 3.11+", joined)
            self.assertIn("`zip(..., strict=...)` requires Python 3.10+", joined)
            self.assertIn("`isinstance(..., A | B)` requires Python 3.10+", joined)

    def test_roles_schema_and_hardcoded_model_detection(self) -> None:
        with tempfile.TemporaryDirectory(prefix="lint-roles-") as td:
            root = _copy_minimal_repo(Path(td))
            roles = json.loads((root / "roles.json").read_text(encoding="utf-8"))
            roles["review_order_by_author_family"]["gemini"] = ["gemini", "gpt"]
            (root / "roles.json").write_text(json.dumps(roles), encoding="utf-8")
            errs = lint_repo.check_roles_schema(root)
            self.assertTrue(any("self-review forbidden" in e for e in errs), msg=errs)

            p = root / "prompts" / "review.md"
            p.write_text(p.read_text(encoding="utf-8") + "\nUse claude-opus-5-5 here.\n", encoding="utf-8")
            (root / "SKILL.md").write_text("# Skill\nExample: gemini-4-carbon\n", encoding="utf-8")
            merrs = lint_repo.check_no_hardcoded_models_or_hosts(root)
            self.assertTrue(any("claude-opus-5-5" in e for e in merrs), msg=merrs)
            self.assertTrue(any("SKILL.md" in e and "gemini-4-carbon" in e for e in merrs), msg=merrs)

    def test_repo_suppressions_catches_unauthorized_markers(self) -> None:
        with tempfile.TemporaryDirectory(prefix="lint-suppr-") as td:
            root = _copy_minimal_repo(Path(td))
            (root / "scripts" / "slop_sample.py").write_text(
                "from __future__ import annotations\n"
                "x = 1  # noqa: F401\n"
                "try:\n"
                "    y = 1\n"
                "except Exception:\n"
                "    pass\n",
                encoding="utf-8",
            )
            errs = lint_repo.check_repo_suppressions(root)
            joined = "\n".join(errs)
            self.assertIn("noqa:F401", joined)
            self.assertIn("silent-except", joined)

    def test_prompt_templates_catch_placeholder_kv_and_tail_violations(self) -> None:
        with tempfile.TemporaryDirectory(prefix="lint-prompts-") as td:
            root = _copy_minimal_repo(Path(td))
            _, _, imp_ph, job_ph, load_errs = lint_repo._load_loop_contracts(root)
            self.assertEqual(load_errs, [])
            rev = root / "prompts" / "review.md"
            rev.write_text(
                "# Bad\n{{typo_placeholder}}\n## Job & Candidate\n## Frozen Task & Base Contract\n"
                "READ-ONLY BOUNDARY\n## Output Format\n{{json_skeleton}}\n{{required_findings_block}}\n",
                encoding="utf-8",
            )
            errs = lint_repo.check_prompt_templates(root, imp_ph, job_ph)
            joined = "\n".join(errs)
            self.assertIn("typo_placeholder", joined)
            self.assertIn("KV-cache prefix order violated", joined)
            self.assertIn("attention tail order violated", joined)

    def test_cli_and_skill_sync_catches_stale_flags_and_commands(self) -> None:
        with tempfile.TemporaryDirectory(prefix="lint-cli-") as td:
            root = _copy_minimal_repo(Path(td))
            sub_flags, _, _, _, load_errs = lint_repo._load_loop_contracts(root)
            self.assertEqual(load_errs, [])
            (root / "SKILL.md").write_text(
                'Run `loop.py start --nonexistent-flag 1`, `loop.py start --risk_bad`, '
                '`loop.py dispute --evidence "output includes \\"--bogus\\""`, '
                "`loop.py dispute --evidence 'ends in \\\\' --still-bad 'v'`, and `loop.py bogus-cmd --run x`.\n",
                encoding="utf-8",
            )
            errs = lint_repo.check_cli_and_skill_sync(root, sub_flags)
            joined = "\n".join(errs)
            self.assertIn("unknown flag `--nonexistent-flag`", joined)
            self.assertIn("unknown flag `--risk_bad`", joined)
            self.assertIn("unknown flag `--still-bad`", joined)
            self.assertNotIn("--bogus", joined)
            self.assertIn("unknown loop.py subcommand `bogus-cmd`", joined)

    def test_manifest_schema_catches_non_object_duplicates_and_bad_verify(self) -> None:
        with tempfile.TemporaryDirectory(prefix="lint-manifest-") as td:
            root = _copy_minimal_repo(Path(td))
            (root / ".devloop" / "manifest.json").write_text("[]", encoding="utf-8")
            self.assertTrue(lint_repo.check_manifest_schema(root))
            (root / ".devloop" / "manifest.json").write_text(
                json.dumps({
                    "schema": 1,
                    "gate": [{"name": "x", "cmd": "true"}],
                    "verify": [{"name": "x", "cmd": 123, "covers": []}],
                }),
                encoding="utf-8",
            )
            errs = lint_repo.check_manifest_schema(root)
            joined = "\n".join(errs)
            self.assertIn("non-empty string name and cmd", joined)
            self.assertIn("covers", joined)
            (root / ".devloop" / "manifest.json").write_text(
                json.dumps({"schema": 1, "gate": [{"name": "x", "cmd": "true"}], "verify": None}),
                encoding="utf-8",
            )
            self.assertTrue(any("verify must be a list" in e for e in lint_repo.check_manifest_schema(root)))

    def test_standalone_test_import_and_cli_help_completeness(self) -> None:
        with tempfile.TemporaryDirectory(prefix="lint-timport-") as td:
            root = _copy_minimal_repo(Path(td))
            (root / "scripts" / "test_bad_import.py").write_text(
                "from __future__ import annotations\nfrom devloop import policy\n",
                encoding="utf-8",
            )
            errs = lint_repo.check_test_standalone_import(root)
            self.assertTrue(any("test_bad_import.py" in e and "sys.path" in e for e in errs), msg=errs)
            herrs = lint_repo.check_cli_help_completeness({"start": {"--goal": "vague"}})
            self.assertTrue(any("--risk" in e for e in herrs), msg=herrs)
            self.assertTrue(any("Goal:" in e for e in herrs), msg=herrs)

    def test_legacy_inflight_v4_state_peek_backward_compat(self) -> None:
        with tempfile.TemporaryDirectory(prefix="lint-compat-") as td:
            root = Path(td).resolve()
            repo = root / "repo"
            repo.mkdir()
            _git(repo, "init", "-b", "main")
            _git(repo, "config", "user.email", "test@example.com")
            _git(repo, "config", "user.name", "Test User")
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")
            _git(repo, "checkout", "-b", "feat/compat")
            reset_iso = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=3600)).isoformat(timespec="seconds")
            qfile = root / "quota.json"
            qfile.write_text(json.dumps([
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
            ]), encoding="utf-8")
            env = {**os.environ, "DEV_LOOP_QUOTA_FILE": str(qfile)}
            st_res = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "loop.py"), "start",
                 "--goal", "Goal: Compat check\nReq: keep x", "--owner-thread", "th-c", "--orchestrator-family", "gemini"],
                cwd=str(repo), env=env, text=True, capture_output=True, check=True,
            )
            run_id = json.loads(st_res.stdout)["run_id"]
            st_path = repo / ".git" / "dev-loop" / "runs" / f"{run_id}.json"
            state = json.loads(st_path.read_text(encoding="utf-8"))
            # Strip newer optional fields to simulate an older in-flight v4 state.json
            for k in ("verify_rev", "p4_progress_rev", "council_rev", "auto_rounds"):
                state["task"].pop(k, None)
            st_path.write_text(json.dumps(state), encoding="utf-8")
            peek_res = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "loop.py"), "next", "--run", run_id, "--peek"],
                cwd=str(repo), env=env, text=True, capture_output=True, check=True,
            )
            self.assertEqual(json.loads(peek_res.stdout)["action"], "IMPLEMENT")
            subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "loop.py"), "finish-run", "--run", run_id, "--abort"],
                cwd=str(repo), env=env, text=True, capture_output=True, check=True,
            )


if __name__ == "__main__":
    unittest.main()
