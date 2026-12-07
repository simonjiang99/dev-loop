#!/usr/bin/env python3
"""Repository invariant tests for v5: AST purity, Python 3.9 compat, suppressions, schemas, prompts, CLI sync."""

from __future__ import annotations

import importlib
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS_DIR.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

lint_repo = importlib.import_module("lint_repo")


def _copy_minimal_repo(dst: Path) -> Path:
    (dst / "scripts" / "devloop").mkdir(parents=True)
    (dst / "prompts").mkdir(parents=True)
    (dst / ".devloop").mkdir(parents=True)
    for rel in (
        ".devloop/manifest.json",
        "roles.json",
        "SKILL.md",
        "AGENTS.md",
        "scripts/loop.py",
        "scripts/lint_repo.py",
        "scripts/verify_report.py",
        "scripts/lessons_hook.py",
        "scripts/devloop/__init__.py",
        "scripts/devloop/state.py",
        "scripts/devloop/policy.py",
        "scripts/devloop/review.py",
        "scripts/devloop/quota.py",
        "scripts/devloop/store.py",
        "scripts/devloop/verify.py",
        "scripts/devloop/runner.py",
    ):
        shutil.copy2(REPO_ROOT / rel, dst / rel)
    for p in (REPO_ROOT / "prompts").glob("*.md"):
        shutil.copy2(p, dst / "prompts" / p.name)
    return dst


class TestRepoInvariants(unittest.TestCase):
    def test_live_repo_passes_all_invariants(self) -> None:
        errs = lint_repo.lint_all(REPO_ROOT, run_py39_import=True)
        self.assertEqual(errs, [], msg="\n".join(errs))

    def test_devloop_purity_catches_impure_imports_and_sdk_in_io(self) -> None:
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
            (root / "scripts" / "devloop" / "runner.py").write_text(
                "from __future__ import annotations\nimport openai\n",
                encoding="utf-8",
            )
            errs = lint_repo.check_devloop_purity(root)
            joined = "\n".join(errs)
            self.assertIn("forbidden impure import `subprocess`", joined)
            self.assertIn("forbidden impure import `urllib.request`", joined)
            self.assertIn("pure module cannot import `os`", joined)
            self.assertIn("pure module cannot call `open()`", joined)
            self.assertIn("forbidden impure import `openai`", joined)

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
            roles["review_order_by_author_family"]["gemini"] = ["gemini", "claude"]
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
            _, _, rev_ph, load_errs = lint_repo._load_loop_contracts(root)
            self.assertEqual(load_errs, [])
            rev = root / "prompts" / "review.md"
            rev.write_text(
                "# Bad\n{{typo_placeholder}}\n## Job & Candidate\n## Frozen Task & Base Contract\n"
                "READ-ONLY BOUNDARY\n## Output Format\n{{json_skeleton}}\n",
                encoding="utf-8",
            )
            errs = lint_repo.check_prompt_templates(root, rev_ph)
            joined = "\n".join(errs)
            self.assertIn("typo_placeholder", joined)
            self.assertIn("KV-cache prefix order violated", joined)
            self.assertIn("tail calibration anchor", joined)

    def test_cli_and_skill_sync_and_size_budget(self) -> None:
        with tempfile.TemporaryDirectory(prefix="lint-cli-") as td:
            root = _copy_minimal_repo(Path(td))
            sub_flags, _, _, load_errs = lint_repo._load_loop_contracts(root)
            self.assertEqual(load_errs, [])
            (root / "SKILL.md").write_text(
                'Run `loop.py start --nonexistent-flag 1`, `loop.py bogus-cmd --wait 5`, '
                '`loop.py decide --note "ignore \\"--fake\\""`.\n',
                encoding="utf-8",
            )
            errs = lint_repo.check_cli_and_skill_sync(root, sub_flags)
            joined = "\n".join(errs)
            self.assertIn("unknown flag `--nonexistent-flag`", joined)
            self.assertIn("unknown loop.py subcommand `bogus-cmd`", joined)
            self.assertNotIn("--fake", joined)

    def test_manifest_schema_and_standalone_test_import(self) -> None:
        with tempfile.TemporaryDirectory(prefix="lint-man-") as td:
            root = _copy_minimal_repo(Path(td))
            (root / ".devloop" / "manifest.json").write_text("[]", encoding="utf-8")
            self.assertTrue(lint_repo.check_manifest_schema(root))
            (root / "scripts" / "test_bad_import.py").write_text(
                "from __future__ import annotations\nfrom devloop import policy\n",
                encoding="utf-8",
            )
            errs = lint_repo.check_test_standalone_import(root)
            self.assertTrue(any("test_bad_import.py" in e and "sys.path" in e for e in errs), msg=errs)
            herrs = lint_repo.check_cli_help_completeness({"start": {"--goal": "vague"}})
            self.assertTrue(any("--profile" in e for e in herrs), msg=herrs)
            self.assertTrue(any("Non-goal:" in e for e in herrs), msg=herrs)


if __name__ == "__main__":
    unittest.main()
