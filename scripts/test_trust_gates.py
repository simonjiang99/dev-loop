from __future__ import annotations

import importlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

policy = importlib.import_module("devloop.policy")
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


class TrustGatesTests(unittest.TestCase):
    def _setup_repo(self, manifest_obj: dict) -> tuple[tempfile.TemporaryDirectory[str], Path, Path, dict[str, str]]:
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
        (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        (repo / "web").mkdir()
        (repo / "web" / "package.json").write_text(
            json.dumps({
                "name": "demo-web",
                "version": "1.0.0",
                "private": False,
                "scripts": {
                    "test": "vitest run",
                    "lint": "eslint .",
                    "check": "npm run lint && npm test",
                },
                "dependencies": {"vue": "^3.5.0"},
            }, indent=2) + "\n",
            encoding="utf-8",
        )
        (repo / "web" / "app.js").write_text("export const x = 1;\n", encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "init")
        _git(repo, "checkout", "-b", "feat/test")

        env = dict(os.environ)
        env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
        return tmp, repo, bin_dir, env

    def _run_loop(self, repo: Path, env: dict[str, str], *args: str, expected_rc: int | None = None) -> tuple[int, dict]:
        r = subprocess.run(
            [sys.executable, str(LOOP_PY), *args],
            cwd=str(repo), env=env, capture_output=True, text=True,
        )
        if expected_rc is not None:
            self.assertEqual(r.returncode, expected_rc, msg=f"args={args}\nstdout={r.stdout}\nstderr={r.stderr}")
        return r.returncode, json.loads(r.stdout)

    def test_package_json_semantic_guard_and_rc_globs(self) -> None:
        matched_rc = policy.match_globs(
            ["web/.npmrc", ".yarnrc.yml", "pnpm-workspace.yaml", "src/index.ts"],
            policy.HARNESS_GLOBS,
        )
        self.assertEqual(matched_rc, [".yarnrc.yml", "pnpm-workspace.yaml", "web/.npmrc"])

        base_pkg = json.dumps({
            "name": "web",
            "version": "1.0.0",
            "private": False,
            "scripts": {
                "test": "vitest run",
                "lint": "eslint .",
                "check": "npm run lint && npm test",
                "nested": "sh -c 'npm run --if-present opt:inner'",
            },
            "dependencies": {"vue": "^3.5.0"},
        }).encode("utf-8")

        benign_cand = json.dumps({
            "name": "web",
            "version": "1.0.0",
            "private": False,
            "scripts": {
                "test": "vitest run",
                "lint": "eslint .",
                "check": "npm run lint && npm test",
                "nested": "sh -c 'npm run --if-present opt:inner'",
                "server:recover-adjustment": "node dist/recover.js",
                "i18n:export": "tsx scripts/i18n-export.ts",
                "preview": "vite preview",
            },
            "dependencies": {"vue": "^3.5.0"},
        }).encode("utf-8")
        self.assertTrue(policy.package_json_harness_equal(base_pkg, benign_cand, ["cd web && npm run check"]))

        # Nested sh -c --if-present target added -> False (P1-1)
        nested_hit = json.loads(benign_cand.decode("utf-8"))
        nested_hit["scripts"]["opt:inner"] = "true"
        self.assertFalse(policy.package_json_harness_equal(base_pkg, json.dumps(nested_hit).encode("utf-8"), ["npm run nested"]))

        # JSON bool False -> int 0 type change with additive script -> False (P1-2)
        bool_flip = json.loads(benign_cand.decode("utf-8"))
        bool_flip["private"] = 0
        self.assertFalse(policy.package_json_harness_equal(base_pkg, json.dumps(bool_flip).encode("utf-8"), ["npm run check"]))

        # Mutating an existing script -> False
        mutated_test = json.loads(base_pkg.decode("utf-8"))
        mutated_test["scripts"]["test"] = "true"
        self.assertFalse(policy.package_json_harness_equal(base_pkg, json.dumps(mutated_test).encode("utf-8"), ["npm test"]))

        # Lifecycle hooks (pretest, postcheck, postinstall, prepare, or foo + prefoo) -> False
        for hook_scripts in (
            {**json.loads(base_pkg.decode())["scripts"], "pretest": "exit 0"},
            {**json.loads(base_pkg.decode())["scripts"], "postcheck": "true"},
            {**json.loads(base_pkg.decode())["scripts"], "postinstall": "node hijack.js"},
            {**json.loads(base_pkg.decode())["scripts"], "prepare": "true"},
            {**json.loads(base_pkg.decode())["scripts"], "foo": "echo 1", "prefoo": "echo 0"},
        ):
            cand_obj = {**json.loads(base_pkg.decode()), "scripts": hook_scripts}
            self.assertFalse(policy.package_json_harness_equal(base_pkg, json.dumps(cand_obj).encode("utf-8"), ["npm run check"]))

        # --if-present or wildcard runner -> False
        if_present_cand = {**json.loads(base_pkg.decode()), "scripts": {**json.loads(base_pkg.decode())["scripts"], "opt:gate": "true"}}
        self.assertFalse(policy.package_json_harness_equal(
            base_pkg, json.dumps(if_present_cand).encode("utf-8"), ["npm run --if-present opt:gate"]
        ))
        self.assertFalse(policy.package_json_harness_equal(base_pkg, benign_cand, ["npx npm-run-all check:*"]))
        self.assertFalse(policy.package_json_harness_equal(base_pkg, benign_cand, ["pnpm -r run check"]))

        # Dependency / top-level field edit, duplicate keys, or UTF-8 BOM -> False
        dep_cand = {**json.loads(base_pkg.decode()), "dependencies": {"vue": "^3.5.0", "left-pad": "1.3.0"}}
        self.assertFalse(policy.package_json_harness_equal(base_pkg, json.dumps(dep_cand).encode("utf-8"), ["npm test"]))

        dup_cand = b'{"name":"web","version":"1.0.0","private":false,"scripts":{"test":"vitest run","lint":"eslint .","check":"npm run lint && npm test","nested":"sh -c \'npm run --if-present opt:inner\'","a":"1","a":"2"},"dependencies":{"vue":"^3.5.0"}}'
        self.assertFalse(policy.package_json_harness_equal(base_pkg, dup_cand, ["npm test"]))
        self.assertFalse(policy.package_json_harness_equal(base_pkg, b"\xef\xbb\xbf" + benign_cand, ["npm test"]))

    def test_end_to_end_package_json_indirect_vs_tamper_and_explicit(self) -> None:
        tmp, repo, _bin, env = self._setup_repo({
            "schema": 1,
            "gate": [{"name": "web-check", "cmd": "cd web && npm run check"}],
        })
        try:
            _git(repo, "checkout", "main")
            (repo / "ci.sh").write_text("#!/bin/sh\nnpm run --if-present ci:hook\n", encoding="utf-8")
            (repo / ".devloop" / "manifest.json").write_text(json.dumps({
                "schema": 1,
                "gate": [{"name": "web-check", "cmd": "sh ci.sh && cd web && npm run check"}],
            }, indent=2) + "\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "add ci.sh")
            _git(repo, "checkout", "-B", "feat/pkg-e2e")

            _, st = self._run_loop(
                repo, env, "start", "--goal", "Goal: add recovery CLI script",
                "--owner-thread", "th-pkg", "--orchestrator-family", "gemini", expected_rc=0,
            )
            run_id = st["run_id"]

            # 1) Benign additive script in web/package.json passes snapshot without harness drift!
            pkg_path = repo / "web" / "package.json"
            pkg_data = json.loads(pkg_path.read_text(encoding="utf-8"))
            pkg_data["scripts"]["server:recover"] = "node server/dist/recover.js"
            pkg_path.write_text(json.dumps(pkg_data, indent=2) + "\n", encoding="utf-8")

            _, snap1 = self._run_loop(repo, env, "snapshot", "--run", run_id, "--actor-family", "gemini", expected_rc=0)
            self.assertEqual(snap1["action"], "REVIEW")

            # 2) Adding script referenced inside gate script file ci.sh ("ci:hook") triggers drift!
            pkg_data["scripts"]["ci:hook"] = "true"
            pkg_path.write_text(json.dumps(pkg_data, indent=2) + "\n", encoding="utf-8")
            _, snap_ci = self._run_loop(repo, env, "snapshot", "--run", run_id, "--actor-family", "gemini", expected_rc=0)
            self.assertEqual(snap_ci["action"], "FIX_CHECKS")
            self.assertEqual(snap_ci["reason"], "UNAPPROVED_SUPPRESSION_OR_HARNESS")
            self.assertIn("web/package.json", snap_ci["harness"]["unapproved"])
            del pkg_data["scripts"]["ci:hook"]
            pkg_path.write_text(json.dumps(pkg_data, indent=2) + "\n", encoding="utf-8")

            # 3) Mode flip (chmod +x) on web/package.json or mutating "test" triggers UNAPPROVED_SUPPRESSION_OR_HARNESS!
            pkg_path.chmod(pkg_path.stat().st_mode | stat.S_IXUSR)
            _, snap_mode = self._run_loop(repo, env, "snapshot", "--run", run_id, "--actor-family", "gemini", expected_rc=0)
            self.assertEqual(snap_mode["action"], "FIX_CHECKS")
            self.assertEqual(snap_mode["reason"], "UNAPPROVED_SUPPRESSION_OR_HARNESS")
            self.assertIn("web/package.json", snap_mode["harness"]["unapproved"])

            pkg_path.chmod(0o644)
            pkg_data["scripts"]["test"] = "true"
            pkg_path.write_text(json.dumps(pkg_data, indent=2) + "\n", encoding="utf-8")
            _, snap_tamper = self._run_loop(repo, env, "snapshot", "--run", run_id, "--actor-family", "gemini", expected_rc=0)
            self.assertEqual(snap_tamper["action"], "FIX_CHECKS")
            self.assertEqual(snap_tamper["reason"], "UNAPPROVED_SUPPRESSION_OR_HARNESS")
            self.assertIn("web/package.json", snap_tamper["harness"]["unapproved"])
        finally:
            tmp.cleanup()

        # 4) Explicit path reference to web/package.json in gate cmd still flags benign script additions!
        tmp2, repo2, _bin2, env2 = self._setup_repo({
            "schema": 1,
            "gate": [{"name": "pkg-explicit", "cmd": f"{sys.executable} -c \"import json; json.load(open('web/package.json'))\" && npm test"}],
        })
        try:
            _, st2 = self._run_loop(
                repo2, env2, "start", "--goal", "Goal: explicit package.json gate",
                "--owner-thread", "th-pkg2", "--orchestrator-family", "gemini", expected_rc=0,
            )
            pkg2 = repo2 / "web" / "package.json"
            d2 = json.loads(pkg2.read_text(encoding="utf-8"))
            d2["scripts"]["server:recover"] = "node server/dist/recover.js"
            pkg2.write_text(json.dumps(d2, indent=2) + "\n", encoding="utf-8")
            _, snap_exp = self._run_loop(repo2, env2, "snapshot", "--run", st2["run_id"], "--actor-family", "gemini", expected_rc=0)
            self.assertEqual(snap_exp["action"], "FIX_CHECKS")
            self.assertEqual(snap_exp["reason"], "UNAPPROVED_SUPPRESSION_OR_HARNESS")
            self.assertIn("web/package.json", snap_exp["harness"]["unapproved"])
        finally:
            tmp2.cleanup()

    def test_manifest_verify_schema_artifacts_and_close_guard(self) -> None:
        bad_dup, errs_dup = policy.validate_manifest({
            "schema": 1,
            "gate": [{"name": "unit", "cmd": "pytest"}],
            "verify": [{"name": "unit", "cmd": "echo 1", "covers": ["web/**"]}],
        })
        self.assertIsNone(bad_dup)
        self.assertTrue(any("duplicate" in e for e in errs_dup))

        bad_art, errs_art = policy.validate_manifest({
            "schema": 1,
            "verify": [{"name": "smoke", "cmd": "echo 1", "covers": ["web/**"], "artifacts": ["../escape.json"]}],
        })
        self.assertIsNone(bad_art)
        self.assertTrue(errs_art)

        # Trimmed covers normalization (P1-3)
        ok_man, errs_ok = policy.validate_manifest({
            "schema": 1,
            "verify": [{"name": " web-smoke ", "cmd": "sh scripts/smoke.sh", "covers": ["  web/**  "], "artifacts": [" smoke/report.json ", "pytest-probe.jsonl"]}],
        })
        self.assertEqual(errs_ok, [])
        assert ok_man is not None
        self.assertEqual(ok_man["verify"][0]["covers"], ["web/**"])
        self.assertEqual(len(policy.select_verify_rules(ok_man["verify"], ["app.py"])), 0)
        matched = policy.select_verify_rules(ok_man["verify"], ["web/app.js"])
        self.assertEqual(len(matched), 1)
        self.assertEqual(matched[0]["matched"], ["web/app.js"])

        # End-to-end runtime verification with queued sibling dir (P1-9), pytest-probe.jsonl shell artifact (P1-4), & finish recovery (P1-6)
        tmp, repo, _bin, env = self._setup_repo({"schema": 1, "gate": []})
        try:
            _git(repo, "checkout", "main")
            (repo / "scripts").mkdir()
            (repo / "scripts" / "web_verify.py").write_text(
                "import json, os, pathlib\n"
                "app = pathlib.Path('web/app.js').read_text()\n"
                "if 'EMIT_ARTIFACT' in app:\n"
                "    art = pathlib.Path(os.environ['DEVLOOP_ARTIFACT_DIR'])\n"
                "    out = art / 'smoke' / 'report.json'\n"
                "    out.parent.mkdir(parents=True, exist_ok=True)\n"
                "    out.write_text(json.dumps({'ok': True}))\n"
                "    (art / 'pytest-probe.jsonl').write_text('{\"shell\": true}\\n')\n",
                encoding="utf-8",
            )
            (repo / ".devloop" / "manifest.json").write_text(json.dumps({
                "schema": 1,
                "gate": [{"name": "compile", "cmd": f"{sys.executable} -m py_compile app.py"}],
                "verify": [{
                    "name": "web-smoke",
                    "cmd": f"{sys.executable} scripts/web_verify.py",
                    "covers": ["web/**", ".devloop/tasks/**"],
                    "artifacts": ["smoke/report.json", "pytest-probe.jsonl"],
                }],
            }, indent=2) + "\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "add verify rule")
            _git(repo, "checkout", "-B", "feat/verify-test")

            t1_dir = repo / ".devloop" / "tasks" / "t1-main"
            t2_dir = repo / ".devloop" / "tasks" / "t2-queued"
            t1_dir.mkdir(parents=True)
            t2_dir.mkdir(parents=True)
            (t1_dir / "prd.md").write_text("# T1\n", encoding="utf-8")
            (t2_dir / "prd.md").write_text("# T2\n", encoding="utf-8")

            _, st = self._run_loop(
                repo, env, "start", "--task-dir", ".devloop/tasks/t1-main",
                "--queue", ".devloop/tasks/t2-queued", "--max-tasks", "2",
                "--goal", "Goal: verify web runtime smoke",
                "--owner-thread", "th-ver", "--orchestrator-family", "gemini", expected_rc=0,
            )
            run_id = st["run_id"]

            # 1) Editing only app.py does NOT trigger web-smoke even though .devloop/tasks/t2-queued exists in authorized_task_dirs (P1-9)
            (repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
            _, snap_py = self._run_loop(repo, env, "snapshot", "--run", run_id, "--actor-family", "gemini", expected_rc=0)
            self.assertEqual(snap_py["action"], "REVIEW")

            # 2) Editing scripts/web_verify.py (referenced by untriggered verify rule) is caught as harness drift!
            (repo / "scripts" / "web_verify.py").write_text("# tampered\n", encoding="utf-8")
            _, snap_har = self._run_loop(repo, env, "snapshot", "--run", run_id, "--actor-family", "gemini", expected_rc=0)
            self.assertEqual(snap_har["action"], "FIX_CHECKS")
            self.assertEqual(snap_har["reason"], "UNAPPROVED_SUPPRESSION_OR_HARNESS")
            self.assertIn("scripts/web_verify.py", snap_har["harness"]["unapproved"])
            _git(repo, "checkout", "--", "scripts/web_verify.py")

            # 3) Editing web/app.js WITHOUT emitting artifacts fails with VERIFY_ARTIFACTS_MISSING and is non-droppable!
            (repo / "web" / "app.js").write_text("export const x = 2;\n", encoding="utf-8")
            _, snap_miss = self._run_loop(repo, env, "snapshot", "--run", run_id, "--actor-family", "gemini", expected_rc=0)
            self.assertEqual(snap_miss["action"], "FIX_CHECKS")
            self.assertEqual(snap_miss["reason"], "VERIFY_ARTIFACTS_MISSING")
            self.assertEqual(snap_miss["droppable"], [])

            # 4) Emitting artifacts passes snapshot, reviews, close_guard, and finish-stage stale-artifact recovery!
            (repo / "web" / "app.js").write_text("export const x = 'EMIT_ARTIFACT';\n", encoding="utf-8")
            _, snap_ok = self._run_loop(repo, env, "snapshot", "--run", run_id, "--actor-family", "gemini", expected_rc=0)
            self.assertEqual(snap_ok["action"], "REVIEW")
            for j in snap_ok["jobs"]:
                Path(j["reply_path"]).write_text('```json\n{"dispositions": {}, "new": []}\n```\n', encoding="utf-8")
            _, ing = self._run_loop(repo, env, "ingest", "--run", run_id, expected_rc=0)
            self.assertEqual(ing["action"], "FINISH_TASK")

            # Simulate interrupted finish-stage ("commit") with deleted verify artifact -> FIX_CHECKS + snapshot recovery (P1-6)
            state_p = repo / ".git" / "dev-loop" / "runs" / f"{run_id}.json"
            state_obj = json.loads(state_p.read_text(encoding="utf-8"))
            art_dir_p = Path(state_obj["task"]["verification"]["dir"]) / "art"
            shutil.rmtree(art_dir_p)
            state_obj["task"]["finish"]["stage"] = "commit"
            state_p.write_text(json.dumps(state_obj, indent=2) + "\n", encoding="utf-8")

            _, nxt_stale = self._run_loop(repo, env, "next", "--run", run_id, expected_rc=0)
            self.assertEqual(nxt_stale["action"], "FIX_CHECKS")
            self.assertEqual(nxt_stale["reason"], "VERIFICATION_STALE")

            _, re_snap = self._run_loop(repo, env, "snapshot", "--run", run_id, "--actor-family", "gemini", expected_rc=0)
            self.assertEqual(re_snap["action"], "FINISH_TASK")

            _, fin = self._run_loop(
                repo, env, "finish-task", "--run", run_id,
                "--title", "feat: web verify", "--summary", "verified runtime smoke", expected_rc=0,
            )
            self.assertEqual(fin["action"], "START_NEXT")

            ev_json_p = repo / ".git" / "dev-loop" / run_id / "t1" / "evidence.json"
            ev = json.loads(ev_json_p.read_text(encoding="utf-8"))
            self.assertEqual(len(ev["verify"]), 1)
            self.assertEqual(ev["verify"][0]["name"], "web-smoke")
            self.assertEqual(ev["verify"][0]["outcome"], "pass")
            art_rels = [a["rel"] for a in ev["verify"][0]["artifacts"]]
            self.assertEqual(art_rels, ["pytest-probe.jsonl", "smoke/report.json"])
            ev_md = Path(ev["evidence_md"]).read_text(encoding="utf-8")
            self.assertIn("verify:web-smoke", ev_md)
            self.assertIn("smoke/report.json", ev_md)
        finally:
            tmp.cleanup()

    def test_correct_report_clusters_completed_and_active_tasks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rdir = Path(tmp) / "dev-loop"
            (rdir / "runs").mkdir(parents=True)
            (rdir / "dl-1" / "t1").mkdir(parents=True)
            (rdir / "dl-1" / "t2").mkdir(parents=True)

            # t1 rotated out of runs/dl-1.json, preserved only in evidence.json (with nested fixture path that must NOT merge! P1-7)
            (rdir / "dl-1" / "t1" / "evidence.json").write_text(json.dumps({
                "run_id": "dl-1", "task_uid": "t1", "verdict": "PASS",
                "findings": [
                    {"id": "F1-1", "severity": "blocker", "class": "security", "file": "web/deploy.sh", "line": "40", "status": "closed"},
                    {"id": "F2-1", "severity": "important", "class": "security", "file": "web/deploy.sh", "line": "55", "status": "closed"},
                    {"id": "P1-1", "severity": "important", "class": "contract_conflict", "file": ".trellis/tasks/task-a/design.md", "line": "10", "status": "closed"},
                    {"id": "F1-9", "severity": "important", "class": "correctness", "file": ".trellis/tasks/task-a/fixtures/config.json", "line": "1", "status": "closed"},
                ],
            }), encoding="utf-8")

            # t2 active in runs/dl-1.json
            (rdir / "runs" / "dl-1.json").write_text(json.dumps({
                "run_id": "dl-1", "status": "active",
                "task": {
                    "task_uid": "t2",
                    "findings": [
                        {"id": "F1-1", "severity": "blocker", "class": "security", "file": "web/deploy.sh", "line": "88", "status": "closed", "summary": "mktemp mode 0600"},
                        {"id": "P1-1", "severity": "important", "class": "contract_conflict", "file": ".trellis/tasks/task-b/design.md", "line": "22", "status": "closed", "summary": "locale fallback"},
                        {"id": "F1-9", "severity": "important", "class": "correctness", "file": ".trellis/tasks/task-b/fixtures/config.json", "line": "1", "status": "closed", "summary": "task-b fixture"},
                        {"id": "F1-2", "severity": "important", "class": "correctness", "file": "web/once.ts", "line": "5", "status": "closed", "summary": "single task only"},
                    ],
                },
            }), encoding="utf-8")

            r = subprocess.run(
                [sys.executable, str(LOOP_PY), "correct-report", "--runtime-dir", str(rdir), "--min-count", "2"],
                capture_output=True, text=True,
            )
            self.assertEqual(r.returncode, 0, msg=r.stderr)
            out = json.loads(r.stdout)
            self.assertEqual(out["status"], "OK")
            self.assertEqual(out["action"], "CORRECT_REPORT")
            self.assertEqual(out["tasks_scanned"], 2)
            by_key = {(c["class"], c["path"]): c for c in out["clusters"]}
            self.assertIn(("security", "web/deploy.sh"), by_key)
            self.assertEqual(by_key[("security", "web/deploy.sh")]["distinct_tasks"], 2)
            self.assertEqual(by_key[("security", "web/deploy.sh")]["count"], 3)
            self.assertEqual(by_key[("security", "web/deploy.sh")]["promotion_hint"], "manifest.verify")
            self.assertIn(("contract_conflict", "<task_dir>/design.md"), by_key)
            self.assertEqual(by_key[("contract_conflict", "<task_dir>/design.md")]["distinct_tasks"], 2)
            self.assertNotIn(("correctness", "web/once.ts"), by_key)
            self.assertNotIn(("correctness", "<task_dir>/fixtures/config.json"), by_key)


if __name__ == "__main__":
    unittest.main()
