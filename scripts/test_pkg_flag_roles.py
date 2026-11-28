from __future__ import annotations

import importlib
import json
import sys
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

policy = importlib.import_module("devloop.policy")


class TestPkgFlagRoles(unittest.TestCase):
    def test_space_separated_code_loading_flags_fail_closed_while_boolean_and_builtin_flags_pass(self) -> None:
        for opaque_cmd in (
            "eslint --rulesdir ./rules src/",
            "eslint --rulesdir=./rules src/",
            "eslint --rules-dir ./rules src/",
            "eslint --rulesdir rules src/",
            "prettier --plugin ./plugins/fmt --check src/",
            "prettier --plugin=./plugins/fmt --check src/",
            "eslint --resolve-plugins-relative-to ./tools src/",
            "eslint -c ./tools/cfg src/",
            "eslint -c./tools/cfg src/",
            "eslint --config ./tools/cfg src/",
            "eslint -f ./tools/formatter src/",
            "eslint --format ./tools/formatter src/",
            "vitest --reporter ./tools/rep run src/",
            "prettier --parser ./tools/parser --check src/",
            "jest --testEnvironment ./tools/env src/",
        ):
            base_pkg = json.dumps({"name": "w", "scripts": {"test": opaque_cmd}}).encode("utf-8")
            cand_pkg = json.dumps({"name": "w", "scripts": {"test": opaque_cmd, "extra": "echo ok"}}).encode("utf-8")
            self.assertFalse(policy.package_json_harness_equal(base_pkg, cand_pkg, ["npm test"]), msg=opaque_cmd)

        for benign_cmd in (
            "eslint --quiet src/",
            "vitest --run src/",
            "eslint -f stylish src/",
            "eslint --format=stylish src/",
            "vitest --reporter dot run src/",
            "vitest --reporter=dot run src/",
            "prettier --parser typescript --check src/",
            "jest --testEnvironment jsdom src/",
        ):
            base_pkg = json.dumps({"name": "w", "scripts": {"test": benign_cmd}}).encode("utf-8")
            cand_pkg = json.dumps({"name": "w", "scripts": {"test": benign_cmd, "extra": "echo ok"}}).encode("utf-8")
            self.assertTrue(policy.package_json_harness_equal(base_pkg, cand_pkg, ["npm test"]), msg=benign_cmd)


if __name__ == "__main__":
    unittest.main()
