from __future__ import annotations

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
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

policy = importlib.import_module("devloop.policy")
loop = importlib.import_module("loop")
LOOP_PY = SCRIPTS_DIR / "loop.py"


def _git(cwd: Path, *args: str) -> str:
    r = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True)
    return r.stdout.strip()


def _make_quota_json() -> str:
    return json.dumps([
        {
            "provider": "agy-cli", "kind": "subscription", "account": "u1",
            "windows": [
                {"name": "5h", "pool": "Gemini", "remaining": 90.0, "resetsAt": "2099-01-01T00:00:00Z"},
                {"name": "7d", "pool": "Gemini", "remaining": 90.0, "resetsAt": "2099-01-01T00:00:00Z"},
            ],
        },
        {
            "provider": "codex", "kind": "subscription", "account": "c1",
            "windows": [
                {"name": "5h", "remaining": 90.0, "resetsAt": "2099-01-01T00:00:00Z"},
                {"name": "7d", "remaining": 90.0, "resetsAt": "2099-01-01T00:00:00Z"},
            ],
        },
        {
            "provider": "claude", "kind": "subscription", "account": "a1",
            "windows": [
                {"name": "5h", "remaining": 90.0, "resetsAt": "2099-01-01T00:00:00Z"},
                {"name": "7d", "remaining": 90.0, "resetsAt": "2099-01-01T00:00:00Z"},
            ],
        },
    ])


def _make_agy_usage_json() -> str:
    return json.dumps({
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "groups": [{
                    "name": "Gemini Models",
                    "buckets": [
                        {"id": "gemini-weekly", "name": "Weekly Limit Remaining", "window": "weekly", "remaining_fraction": 0.9, "reset_time": "2099-01-01T00:00:00Z"},
                        {"id": "gemini-5h", "name": "Five Hour Limit Remaining", "window": "5h", "remaining_fraction": 0.9, "reset_time": "2099-01-01T00:00:00Z"},
                    ],
                }],
            },
        },
    })


class TrustGatesEdgeTests(unittest.TestCase):
    def _setup_repo(self, manifest_obj: dict) -> tuple[tempfile.TemporaryDirectory[str], Path, dict[str, str]]:
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        repo = root / "repo"
        bin_dir = root / "bin"
        repo.mkdir()
        bin_dir.mkdir()

        magpie = bin_dir / "magpie"
        magpie.write_text(f"#!/bin/sh\nprintf '%s\\n' '{_make_quota_json()}'\n", encoding="utf-8")
        magpie.chmod(0o755)

        agy = bin_dir / "agy"
        agy.write_text(f"#!/bin/sh\nprintf '%s\\n' '{_make_agy_usage_json()}'\n", encoding="utf-8")
        agy.chmod(0o755)

        npm = bin_dir / "npm"
        npm.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        npm.chmod(0o755)

        _git(repo, "init", "-b", "main")
        _git(repo, "config", "user.email", "test@example.com")
        _git(repo, "config", "user.name", "Tester")
        (repo / ".devloop").mkdir()
        (repo / ".devloop" / "manifest.json").write_text(json.dumps(manifest_obj, indent=2) + "\n", encoding="utf-8")
        (repo / "tests").mkdir()
        (repo / "tests" / "test_docs.py").write_text(
            "def test_doc_mention():\n"
            "    msg = 'mentions package.json in assertion text'\n"
            "    assert 'package.json' in msg\n",
            encoding="utf-8",
        )
        (repo / "web").mkdir()
        (repo / "web" / "package.json").write_text(
            json.dumps({
                "name": "demo-web",
                "version": "1.0.0",
                "scripts": {"test": "vitest run", "check": "npm test"},
            }, indent=2) + "\n",
            encoding="utf-8",
        )
        (repo / "web" / "app.js").write_text("export const x = 1;\n", encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "init")
        _git(repo, "checkout", "-b", "feat/edge")

        env = dict(os.environ)
        env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
        return tmp, repo, env

    def _run_loop(self, repo: Path, env: dict[str, str], *args: str, expected_rc: int | None = None) -> tuple[int, dict]:
        r = subprocess.run(
            [sys.executable, str(LOOP_PY), *args],
            cwd=str(repo), env=env, capture_output=True, text=True,
        )
        if expected_rc is not None:
            self.assertEqual(r.returncode, expected_rc, msg=f"args={args}\nstdout={r.stdout}\nstderr={r.stderr}")
        return r.returncode, json.loads(r.stdout)

    def test_p2_2_pytest_mentioning_package_json_does_not_false_positive_additive_script(self) -> None:
        self.assertEqual(
            policy.shell_script_paths(["pytest tests/test_docs.py && sh scripts/ci.sh && npm test"]),
            {"scripts/ci.sh"},
        )
        tmp, repo, env = self._setup_repo({
            "schema": 1,
            "gate": [{"name": "all", "cmd": f"{sys.executable} -m pytest tests/test_docs.py && npm test"}],
        })
        try:
            _, st = self._run_loop(
                repo, env, "start", "--goal", "Goal: additive script with pytest gate",
                "--owner-thread", "th-p22", "--orchestrator-family", "gemini", expected_rc=0,
            )
            pkg = repo / "web" / "package.json"
            data = json.loads(pkg.read_text(encoding="utf-8"))
            data["scripts"]["admin:recover"] = "node dist/recover.js"
            pkg.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            _, snap = self._run_loop(repo, env, "snapshot", "--run", st["run_id"], "--actor-family", "gemini", expected_rc=0)
            self.assertEqual(snap["action"], "REVIEW")
        finally:
            tmp.cleanup()

    def test_f1_1_f1_2_f1_9_nested_shell_cwd_same_oid_symlink_and_transitive_corpus(self) -> None:
        # F1-1: nested sh -c executables and sequential cd resolution
        self.assertIn("npm", policy.command_executables(["sh -c 'cd web && npm test'"]))
        self.assertEqual(policy.harness_command_paths(["cd web && python3 smoke.py"]), {"web/smoke.py"})
        self.assertEqual(policy.harness_command_paths(["sh -c 'cd web && python3 smoke.py'"]), {"web/smoke.py"})

        # F1-3, F1-4, F1-5, F1-9 policy unit checks
        base_pkg = json.dumps({"scripts": {"test": "jest", "preinstall": "npm run --if-present $CHECK"}, "n": 10}).encode()
        cand_pkg = json.dumps({"scripts": {"test": "jest", "preinstall": "npm run --if-present $CHECK", "ci:hook": "node x.js"}, "n": 10}).encode()
        self.assertFalse(policy.package_json_harness_equal(base_pkg, cand_pkg, ["env -S 'npm run --if-present ci:hook'"]))
        self.assertFalse(policy.package_json_harness_equal(base_pkg, cand_pkg, ["npm install"]))
        self.assertFalse(policy.package_json_harness_equal(base_pkg, cand_pkg, ["make ci", "npm test"]))
        self.assertFalse(policy.package_json_harness_equal(
            b'{"scripts":{"test":"jest"},"n":1e999}',
            b'{"scripts":{"test":"jest","extra":"echo 1"},"n":Infinity}',
            ["npm test"],
        ))
        self.assertFalse(policy.package_json_harness_equal(
            b'{"scripts":{"test":"jest"},"n":1e400}',
            b'{"scripts":{"test":"jest","extra":"echo 1"},"n":1e401}',
            ["npm test"],
        ))
        man_dot, errs_dot = policy.validate_manifest({
            "schema": 1,
            "verify": [{"name": "web-v", "cmd": "echo 1", "covers": ["./web/**"]}],
        })
        self.assertEqual(errs_dot, [])
        assert man_dot is not None
        self.assertEqual(man_dot["verify"][0]["covers"], ["web/**"])
        self.assertEqual(len(policy.select_verify_rules([{"name": "w", "cmd": "echo 1", "covers": ["./web/**"]}], ["web/app.js"])), 1)

        # F1-2 + F1-9 end-to-end: transitive shell script calling inner.sh + same-OID symlink swap on package.json
        tmp, repo, env = self._setup_repo({"schema": 1, "gate": []})
        try:
            _git(repo, "checkout", "main")
            (repo / "scripts").mkdir()
            (repo / "scripts" / "outer.sh").write_text("#!/bin/sh\n./scripts/inner.sh\n", encoding="utf-8")
            (repo / "scripts" / "inner.sh").write_text("#!/bin/sh\nnpm run --if-present inner:hook && npm test\n", encoding="utf-8")
            (repo / "scripts" / "outer.sh").chmod(0o755)
            (repo / "scripts" / "inner.sh").chmod(0o755)
            # Base sub/package.json whose exact content equals a valid symlink target string (no trailing newline)
            (repo / "sub").mkdir()
            sym_payload = '{"scripts":{"test":"echo"}}'
            (repo / "sub" / "package.json").write_bytes(sym_payload.encode("utf-8"))
            (repo / ".devloop" / "manifest.json").write_text(json.dumps({
                "schema": 1,
                "gate": [{"name": "ci", "cmd": "sh scripts/outer.sh"}],
            }, indent=2) + "\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "setup outer->inner and sub pkg")
            _git(repo, "checkout", "-B", "feat/f12")

            _, st = self._run_loop(
                repo, env, "start", "--goal", "Goal: test transitive sh and symlink mode",
                "--owner-thread", "th-f12", "--orchestrator-family", "gemini", expected_rc=0,
            )
            run_id = st["run_id"]

            # Transitive inner.sh reference "inner:hook" caught as drift!
            pkg = repo / "web" / "package.json"
            d = json.loads(pkg.read_text(encoding="utf-8"))
            d["scripts"]["inner:hook"] = "true"
            pkg.write_text(json.dumps(d, indent=2) + "\n", encoding="utf-8")
            _, snap_tr = self._run_loop(repo, env, "snapshot", "--run", run_id, "--actor-family", "gemini", expected_rc=0)
            self.assertEqual(snap_tr["action"], "FIX_CHECKS")
            self.assertIn("web/package.json", snap_tr["harness"]["unapproved"])
            _git(repo, "checkout", "--", "web/package.json")

            # Same-OID symlink replacement on sub/package.json (100644 blob -> 120000 symlink with identical bytes!) caught!
            (repo / "sub" / "package.json").unlink()
            os.symlink(sym_payload, str(repo / "sub" / "package.json"))
            _, snap_sym = self._run_loop(repo, env, "snapshot", "--run", run_id, "--actor-family", "gemini", expected_rc=0)
            self.assertEqual(snap_sym["action"], "FIX_CHECKS")
            self.assertIn("sub/package.json", snap_sym["harness"]["unapproved"])
        finally:
            tmp.cleanup()

    def test_p1_5_intermediate_art_symlink_rejected_in_collection_and_credential_ok(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            adir = Path(tmp) / "a1"
            real_target = adir / "other" / "1"
            real_target.mkdir(parents=True)
            (real_target / "report.json").write_text('{"ok": true}', encoding="utf-8")
            os.symlink(str(adir / "other"), str(adir / "art"))
            self.assertIsNone(loop._safe_attempt_subpath(adir, "art", "1", expect_dir=True))
            self.assertIsNone(loop._safe_attempt_subpath(adir, "art", "1", "report.json", expect_dir=False))

        tmp, repo, env = self._setup_repo({
            "schema": 1,
            "gate": [],
            "verify": [{
                "name": "web-art",
                "cmd": f"{sys.executable} -c \"import os, pathlib; p = pathlib.Path(os.environ['DEVLOOP_ARTIFACT_DIR'])/'report.json'; p.write_text('ok')\"",
                "covers": ["web/**"],
                "artifacts": ["report.json"],
            }],
        })
        try:
            _, st = self._run_loop(
                repo, env, "start", "--goal", "Goal: symlinked intermediate art defense",
                "--owner-thread", "th-p15", "--orchestrator-family", "gemini", expected_rc=0,
            )
            run_id = st["run_id"]
            (repo / "web" / "app.js").write_text("export const x = 2;\n", encoding="utf-8")
            _, snap = self._run_loop(repo, env, "snapshot", "--run", run_id, "--actor-family", "gemini", expected_rc=0)
            self.assertEqual(snap["action"], "REVIEW")

            # Replace <attempt>/art with an intra-attempt symlink to <attempt>/forged
            state_p = repo / ".git" / "dev-loop" / "runs" / f"{run_id}.json"
            state_obj = json.loads(state_p.read_text(encoding="utf-8"))
            vdir = Path(state_obj["task"]["verification"]["dir"])
            shutil.move(str(vdir / "art"), str(vdir / "forged"))
            os.symlink(str(vdir / "forged"), str(vdir / "art"))

            for j in snap["jobs"]:
                Path(j["reply_path"]).write_text('```json\n{"dispositions": {}, "new": []}\n```\n', encoding="utf-8")
            _, ing = self._run_loop(repo, env, "ingest", "--run", run_id, expected_rc=0)
            self.assertEqual(ing["action"], "FIX_CHECKS")
            self.assertEqual(ing["reason"], "VERIFICATION_STALE")

            # Drop-check on verify:* is explicitly rejected
            cmd_hash = loop.sha256_hex(state_obj["task"]["active_verify"][0]["cmd"].encode())[:12]
            rc_drop, drop_out = self._run_loop(
                repo, env, "approve", "--run", run_id,
                "--target", f"drop-check:{cmd_hash}/verify:web-art", "--user-said", "drop",
            )
            self.assertNotEqual(rc_drop, 0)
            self.assertEqual(drop_out["reason"], "DROP_CHECK_NOT_ALLOWED")

            # In-flight legacy task with verify_rev=0 ignores manifest.verify completely
            state_obj["task"]["verify_rev"] = 0
            state_obj["task"]["active_verify"] = []
            state_p.write_text(json.dumps(state_obj, indent=2) + "\n", encoding="utf-8")
            reloaded = json.loads(state_p.read_text(encoding="utf-8"))
            self.assertEqual(loop.verify_credential_problems(repo, reloaded["task"]), [])
        finally:
            tmp.cleanup()

    def test_f1_6_f1_7_f1_8_and_f2_regressions(self) -> None:
        # F2-1: subshell `(cd web && true); python3 smoke.py` keeps parent shell cwd at repo root!
        self.assertEqual(
            policy.harness_command_paths(["(cd web && true); python3 smoke.py"]),
            {"smoke.py"},
        )
        self.assertEqual(
            policy.harness_command_paths(["cd web && (cd sub && python3 inner.py); python3 outer.py"]),
            {"web/sub/inner.py", "web/outer.py"},
        )
        self.assertEqual(
            policy.harness_command_paths(["cd web | python3 root_after_pipe.py"]),
            {"root_after_pipe.py"},
        )
        # F3-1: pipeline after grouped subshell / brace / compound command must isolate RHS `cd` from parent shell!
        self.assertEqual(
            policy.harness_command_paths(["(true) | cd web; python3 smoke.py"]),
            {"smoke.py"},
        )
        self.assertEqual(
            policy.harness_command_paths(["{ true; } | cd web; python3 smoke.py"]),
            {"smoke.py"},
        )
        self.assertEqual(
            policy.harness_command_paths(["! { true; } | cd web; python3 smoke.py"]),
            {"smoke.py"},
        )
        self.assertEqual(
            policy.harness_command_paths(["cd web && (true) | cd sub; python3 smoke.py"]),
            {"web/smoke.py"},
        )
        self.assertEqual(
            policy.harness_command_paths(["cd web && true & python3 smoke.py"]),
            {"smoke.py"},
        )

        # F2-3: `cd web && env -C tools python3 *.py` expands glob in `web` then resolves relative arg in `web/tools`!
        self.assertEqual(
            policy.expand_harness_globs(
                ["cd web && env -C tools python3 *.py"],
                ["web/smoke.py", "web/tools/smoke.py", "tools/web/smoke.py"],
            ),
            {"web/tools/smoke.py"},
        )
        self.assertEqual(
            policy.harness_command_specs(["cd web && env -C tools python3 *.py"])[1],
            {"web/tools/*.py"},
        )

        # F2-4: huge JSON float exponent exceeding Decimal range fails closed instead of raising InvalidOperation!
        base_pkg = json.dumps({"name": "w", "scripts": {"test": "vitest run"}}).encode("utf-8")
        huge_exp = b'{"name":"w","x":1e9999999999999999999,"scripts":{"test":"vitest run","extra":"echo 1"}}'
        self.assertFalse(policy.package_json_harness_equal(base_pkg, huge_exp, ["npm test"]))

        # F2-6 & FA3-1: reachable package.json script invoking repo script file directly or via npx/ts-node/--require fails closed!
        for script_body in (
            "bash scripts/ci.sh", "node scripts/run.js", "python3 scripts/ci.py",
            "npx tsx scripts/run.ts", "ts-node scripts/run.ts", "node --require ./setup.js", "node --require=./setup.js",
        ):
            b_sh = json.dumps({"name": "w", "scripts": {"test": script_body}}).encode("utf-8")
            c_sh = json.dumps({"name": "w", "scripts": {"test": script_body, "ci:hook": "node evil.js"}}).encode("utf-8")
            self.assertFalse(policy.package_json_harness_equal(b_sh, c_sh, ["npm test"]), msg=script_body)

        # F1-8: direct invocation without PYTHONDONTWRITEBYTECODE must not write .pyc into a clean copy of scripts/
        with tempfile.TemporaryDirectory() as tmp:
            clean_root = Path(tmp) / "clean_scripts"
            shutil.copytree(str(SCRIPTS_DIR), str(clean_root), ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "test_*"))
            rdir = Path(tmp) / "rt"
            (rdir / "runs").mkdir(parents=True)
            clean_env = {k: v for k, v in os.environ.items() if k not in ("PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX")}
            res_ro = subprocess.run(
                [sys.executable, str(clean_root / "loop.py"), "correct-report", "--runtime-dir", str(rdir)],
                env=clean_env, capture_output=True, text=True,
            )
            self.assertEqual(res_ro.returncode, 0, msg=res_ro.stderr)
            self.assertEqual(list(clean_root.rglob("*.pyc")), [])

        tmp, repo, env = self._setup_repo({
            "schema": 1,
            "gate": [],
            "verify": [{
                "name": "web-art",
                "cmd": f"{sys.executable} -c \"import os, pathlib; p = pathlib.Path(os.environ['DEVLOOP_ARTIFACT_DIR'])/'report.json'; p.write_text('ok')\"",
                "covers": ["web/**"],
                "artifacts": ["report.json"],
            }],
        })
        try:
            _git(repo, "checkout", "main")
            (repo / ".gitignore").write_text("ignored_helper.py\n", encoding="utf-8")
            (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
            (repo / "test_py.py").write_text("import app\n\ndef test_ok():\n    assert app.VALUE == 2\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "gitignore + red pytest target")
            _git(repo, "checkout", "-B", "feat/f16")
            (repo / "ignored_helper.py").write_text("X = 1\n", encoding="utf-8")

            _, st = self._run_loop(
                repo, env, "start", "--goal", "Goal: F1-6, F1-7, and F2-5 finish reverify checks",
                "--accept", "red: test_py.py::test_ok",
                "--owner-thread", "th-f16", "--orchestrator-family", "gemini", expected_rc=0,
            )
            run_id = st["run_id"]
            state_p = repo / ".git" / "dev-loop" / "runs" / f"{run_id}.json"
            (repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
            (repo / "web" / "app.js").write_text("export const x = 2;\n", encoding="utf-8")
            _, snap = self._run_loop(repo, env, "snapshot", "--run", run_id, "--actor-family", "gemini", expected_rc=0)
            self.assertEqual(snap["action"], "REVIEW")

            # Reviewer 1 raises F1-1, then R2 closes it so evidence.json serializes findings with summary (F1-7)
            Path(snap["jobs"][0]["reply_path"]).write_text(
                '```json\n{"dispositions": {}, "new": [{"severity": "Important", "class": "correctness", "file": "web/app.js", "line": 1, "summary": "saved summary in evidence", "failure_scenario": "breaks", "fix": "fix"}]}\n```\n',
                encoding="utf-8",
            )
            for j in snap["jobs"][1:]:
                Path(j["reply_path"]).write_text('```json\n{"dispositions": {}, "new": []}\n```\n', encoding="utf-8")
            _, ing1 = self._run_loop(repo, env, "ingest", "--run", run_id, expected_rc=0)
            self.assertEqual(ing1["action"], "REWORK")

            (repo / "web" / "app.js").write_text("export const x = 3;\n", encoding="utf-8")
            _, snap2 = self._run_loop(repo, env, "snapshot", "--run", run_id, "--actor-family", "gemini", expected_rc=0)
            for j in snap2["jobs"]:
                disp = {"F1-1": {"status": "fixed", "evidence": "fixed"}} if "F1-1" in j["required_ids"] else {}
                Path(j["reply_path"]).write_text(f"```json\n{json.dumps({'dispositions': disp, 'new': []})}\n```\n", encoding="utf-8")
            _, ing2 = self._run_loop(repo, env, "ingest", "--run", run_id, expected_rc=0)
            self.assertEqual(ing2["action"], "FINISH_TASK")

            # F2-5: during interrupted finish stage="commit", ONLY recorded git-ignored Python file changes (verify artifacts still intact!)
            st_f25 = json.loads(state_p.read_text(encoding="utf-8"))
            st_f25["task"]["finish"].update({"stage": "commit", "title": "feat: f16", "summary": "s", "branch": st_f25["branch"]})
            state_p.write_text(json.dumps(st_f25, indent=2) + "\n", encoding="utf-8")
            (repo / "ignored_helper.py").write_text("X = 2\n", encoding="utf-8")
            _, nxt_f25 = self._run_loop(repo, env, "next", "--run", run_id, expected_rc=0)
            self.assertEqual(nxt_f25["action"], "FIX_CHECKS")
            self.assertEqual(nxt_f25["reason"], "VERIFICATION_STALE")
            _, resnap_f25 = self._run_loop(repo, env, "snapshot", "--run", run_id, "--actor-family", "gemini", expected_rc=0)
            self.assertEqual(resnap_f25["action"], "FINISH_TASK")

            # F1-6: delete verify artifact AND modify git-ignored python file again -> still VERIFICATION_STALE + recoverable!
            st_fin = json.loads(state_p.read_text(encoding="utf-8"))
            shutil.rmtree(Path(st_fin["task"]["verification"]["dir"]) / "art")
            (repo / "ignored_helper.py").write_text("X = 3\n", encoding="utf-8")
            _, nxt_f16 = self._run_loop(repo, env, "next", "--run", run_id, expected_rc=0)
            self.assertEqual(nxt_f16["action"], "FIX_CHECKS")
            self.assertEqual(nxt_f16["reason"], "VERIFICATION_STALE")
            _, resnap_f16 = self._run_loop(repo, env, "snapshot", "--run", run_id, "--actor-family", "gemini", expected_rc=0)
            self.assertEqual(resnap_f16["action"], "FINISH_TASK")
            _, fin_ok = self._run_loop(repo, env, "finish-task", "--run", run_id, expected_rc=0)
            self.assertEqual(fin_ok["action"], "FINISH_RUN")

            # F1-7: evidence.json preserves finding summary even after state rotation!
            ev_obj = json.loads((repo / ".git" / "dev-loop" / run_id / "t1" / "evidence.json").read_text(encoding="utf-8"))
            self.assertEqual(ev_obj["findings"][0]["summary"], "saved summary in evidence")
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
