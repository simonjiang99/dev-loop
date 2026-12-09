#!/usr/bin/env python3
"""Dev-Loop v6 End-to-End, Chaos, and Benchmark Integration Tests.

Verifies all 5 merged subsystems wired through `scripts/loop.py`:
- `start` (`--isolate`, `--profile spike|plan`), `ship` (50ms precheck + speculative parallel review || verify DAG + stale cancel),
- monotonic manifest enhancement vs weakened pause,
- non-blocking strict L2 secondary timeout degradation (`degrade_strict_on_secondary_failure`),
- duplicate command dedupe + parallel verify speedup,
- Merkle covers cache hit/miss + Tier 3 boundary mutation replays (`http://` vs `https://`, `inputWords`, `EX_TEMPFAIL`),
- `probe`, `boundary`, `dag`, `worktree`, and `lessons` CLI delegation.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS_DIR.parent
LOOP_PY = SCRIPTS_DIR / "loop.py"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import verify_report
import lessons_hook
from devloop import boundary, dag, policy, probe, runner, state as st, store, verify as verify_mod, worktree


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(["git", *args], cwd=str(repo), text=True, capture_output=True, check=True)
    return res.stdout.strip()


def _init_repo(
    root: Path,
    *,
    manifest: dict[str, Any] | None = None,
    extra_files: dict[str, str] | None = None,
    branch: str = "feat/v6-int",
) -> Path:
    repo = root / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "dev@example.com")
    _git(repo, "config", "user.name", "Dev")
    (repo / ".gitignore").write_text("__pycache__/\n*.pyc\n", encoding="utf-8")
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    for rel, content in (extra_files or {}).items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    if manifest is not None:
        (repo / ".devloop").mkdir(parents=True, exist_ok=True)
        (repo / ".devloop" / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    if branch != "main":
        _git(repo, "checkout", "-b", branch)
    return repo


def _write_test_roles(
    root: Path,
    reviewer_script: Path,
    *,
    degrade_strict: bool = True,
    primary_timeout_s: int = 30,
    secondary_timeout_s: int = 30,
    idle_timeout_s: int = 30,
) -> tuple[Path, Path]:
    roles_path = root / "roles.json"
    quota_path = root / "quota.json"
    roles = {
        "schema_version": 5,
        "families": {
            "claude": {
                "family": "claude",
                "cli": {
                    "cmd": [sys.executable, str(reviewer_script), "{family}", "{prompt_path}"],
                    "model": "mock-claude",
                    "strict_model": "mock-claude",
                    "effort": "medium",
                    "strict_effort": "high",
                    "output_mode": "stdout",
                },
                "quota_sources": [{"provider": "claude", "kind": "subscription"}],
            },
            "gemini": {
                "family": "gemini",
                "cli": {
                    "cmd": [sys.executable, str(reviewer_script), "{family}", "{prompt_path}"],
                    "model": "mock-gemini",
                    "strict_model": "mock-gemini",
                    "effort": "medium",
                    "strict_effort": "high",
                    "output_mode": "stdout",
                },
                "quota_sources": [{"provider": "agy-cli", "kind": "subscription", "pool": "Gemini"}],
            },
        },
        "review_order_by_author_family": {"gemini": ["claude"], "claude": ["gemini"]},
        "default_review_order": ["claude", "gemini"],
        "quota_policy": {
            "ignored_windows": [],
            "role_floors": {"reviewer": {"5h": 10.0, "7d": 8.0}},
            "balance_floors": {"USD": 2.0, "default": 0.0},
            "provider_overrides": {},
        },
        "review_policy": {
            "k_caps": {"spike": 5, "smoke": 3, "standard": 5, "strict": 8},
            "regression_recheck_line_threshold": 120,
            "allow_same_family_second_reviewer_in_strict": True,
            "primary_timeout_s": primary_timeout_s,
            "secondary_timeout_s": secondary_timeout_s,
            "idle_timeout_s": idle_timeout_s,
            "degrade_strict_on_secondary_failure": degrade_strict,
        },
        "sensitive_globs": ["**/auth/**"],
        "budget": {"max_wall_time_seconds": 3600, "max_review_jobs_per_branch": 20},
    }
    quota = [
        {"provider": "claude", "kind": "subscription", "windows": [{"label": "5h", "remaining_pct": 90.0}]},
        {"provider": "agy-cli", "kind": "subscription", "pool": "Gemini", "windows": [{"label": "5h", "remaining_pct": 90.0}]},
    ]
    roles_path.write_text(json.dumps(roles, indent=2), encoding="utf-8")
    quota_path.write_text(json.dumps(quota, indent=2), encoding="utf-8")
    return roles_path, quota_path


def _run_loop(
    repo: Path,
    args: list[str],
    *,
    env_extra: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("ANTIGRAVITY_", "AGY_", "CLAUDECODE", "CLAUDE_CODE_", "CODEX_"))
    }
    env["DEV_LOOP_AUTHOR_FAMILY"] = "gemini"
    env.pop("DEV_LOOP_REVIEWER_CMD", None)
    env.pop("DEV_LOOP_QUOTA_FILE", None)
    env.pop("DEV_LOOP_ROLES_FILE", None)
    env.pop("DEV_LOOP_VERIFY_SERIAL", None)
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        [sys.executable, str(LOOP_PY), *args],
        cwd=str(repo),
        env=env,
        text=True,
        capture_output=True,
        timeout=60,
    )
    raw = proc.stdout.strip()
    try:
        payload = json.loads(raw) if raw else {}
    except json.JSONDecodeError as exc:
        raise AssertionError(f"Non-JSON output from loop.py {args}: rc={proc.returncode}\nstdout={proc.stdout}\nstderr={proc.stderr}") from exc
    return proc.returncode, payload


class TestV6EndToEndAndChaos(unittest.TestCase):
    def test_e2e_start_ship_speculative_parallel_and_stale_cancel_then_finish(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v6-e2e-ship-") as td:
            root = Path(td)
            rev_log = root / "reviewer.log"
            reviewer_py = root / "mock_reviewer.py"
            reviewer_py.write_text(
                "import json, os, sys, time\n"
                "fam = sys.argv[1]\n"
                "delay = float(os.environ.get('MOCK_REV_DELAY', '0.45'))\n"
                "with open(os.environ['MOCK_REV_LOG'], 'a', encoding='utf-8') as fh:\n"
                "    fh.write(f'start:{fam}:{time.monotonic():.4f}\\n')\n"
                "time.sleep(delay)\n"
                "with open(os.environ['MOCK_REV_LOG'], 'a', encoding='utf-8') as fh:\n"
                "    fh.write(f'end:{fam}:{time.monotonic():.4f}\\n')\n"
                "print(json.dumps({\n"
                "    'verdict': 'issues_found',\n"
                "    'summary': 'One minor finding.',\n"
                "    'findings': [{\n"
                "        'severity': 'low',\n"
                "        'file': 'app.py',\n"
                "        'line': 2,\n"
                "        'summary': 'Consider type annotations on add()',\n"
                "        'failure_scenario': 'Caller passes mismatched types.',\n"
                "    }],\n"
                "}))\n",
                encoding="utf-8",
            )
            roles_path, quota_path = _write_test_roles(root, reviewer_py)
            gate_log = root / "gate.log"
            gate_cmd = (
                f"{sys.executable} -c \"import time; "
                f"open({str(gate_log)!r}, 'a').write(f'start:{{time.monotonic():.4f}}\\n'); "
                f"time.sleep(0.45); "
                f"open({str(gate_log)!r}, 'a').write(f'end:{{time.monotonic():.4f}}\\n')\""
            )
            manifest = {"schema": 1, "gate": [{"name": "slow-check", "cmd": gate_cmd}]}
            repo = _init_repo(root, manifest=manifest)
            env = {
                "DEV_LOOP_ROLES_FILE": str(roles_path),
                "DEV_LOOP_QUOTA_FILE": str(quota_path),
                "MOCK_REV_LOG": str(rev_log),
                "MOCK_REV_DELAY": "0.45",
            }

            rc, started = _run_loop(repo, ["start", "--goal", "Goal: add helper", "--profile", "standard"], env_extra=env)
            self.assertEqual(rc, 0, msg=started)
            (repo / "app.py").write_text("def add(a, b):\n    return a + b + 1\n", encoding="utf-8")

            # 1) ship overlaps 0.45s verify + 0.45s speculative detached review in parallel!
            t0 = time.monotonic()
            rc, shipped = _run_loop(repo, ["ship", "--wait", "30"], env_extra=env)
            elapsed = time.monotonic() - t0
            self.assertEqual(rc, 0, msg=shipped)
            self.assertEqual(shipped["status"], "OK", msg=shipped)
            self.assertTrue(shipped["speculative"], msg=shipped)
            self.assertTrue(shipped["verify"]["verify"]["passed"])
            self.assertEqual(shipped["review"]["review_status"], "COMPLETED")
            self.assertEqual(len(shipped["review"]["findings"]), 1)

            # Verify true overlap: reviewer started BEFORE verify gate ended!
            rev_events = [ln.split(":") for ln in rev_log.read_text(encoding="utf-8").strip().splitlines()]
            gate_events = [ln.split(":") for ln in gate_log.read_text(encoding="utf-8").strip().splitlines()]
            rev_start = float(rev_events[0][2])
            gate_end = float(gate_events[1][1])
            self.assertLess(rev_start, gate_end, msg=f"Expected speculative review to overlap verify: {rev_events} vs {gate_events}")
            self.assertLess(elapsed, 2.5)

            # 2) decide + finish idempotently and verify honest 6-section report
            fid = shipped["review"]["findings"][0]["id"]
            rc, dec = _run_loop(repo, ["decide", "--finding", fid, "--action", "defer", "--note", "tracked"], env_extra=env)
            self.assertEqual(rc, 0, msg=dec)

            rc, fin = _run_loop(repo, ["finish", "--message", "feat: v6 ship test"], env_extra=env)
            self.assertEqual(rc, 0, msg=fin)
            self.assertEqual(fin["phase"], "DONE")
            self.assertIn("speculative_review=true", fin["report"])
            self.assertIn("## 5. Unverified Surface", fin["report"])

            # 3) Stale speculative review cancellation when Stage B verify FAILS
            fail_manifest = {
                "schema": 1,
                "gate": [{"name": "fail-gate", "cmd": f"{sys.executable} -c \"import time, sys; time.sleep(0.15); sys.exit(1)\""}],
            }
            repo2 = _init_repo(root / "cancel_sub", manifest=fail_manifest)
            cancel_env = {**env, "MOCK_REV_DELAY": "8.0"}
            rc, _ = _run_loop(repo2, ["start", "--goal", "Goal: failing check", "--profile", "standard"], env_extra=cancel_env)
            self.assertEqual(rc, 0)
            (repo2 / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")

            t_fail = time.monotonic()
            rc, failed_ship = _run_loop(repo2, ["ship", "--wait", "30"], env_extra=cancel_env)
            fail_elapsed = time.monotonic() - t_fail
            self.assertEqual(rc, 20, msg=failed_ship)
            self.assertEqual(failed_ship["stage"], "verify")
            self.assertTrue(failed_ship["review_cancelled"], msg=failed_ship)
            self.assertLess(fail_elapsed, 5.0, msg="Cancelled speculative review must not stall for 8s")
            sl2 = store.load_slice_state(repo2)
            assert sl2 is not None
            self.assertEqual(sl2["review"]["status"], "ABORTED")
            self.assertEqual(sl2["review"].get("snap_dir"), "")

    def test_chaos_a_monotonic_manifest_auto_passes_while_weakened_pauses(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v6-chaos-mono-") as td:
            root = Path(td)
            base_manifest = {
                "schema": 1,
                "gate": [{"name": "unit", "cmd": "true"}],
                "protect": ["app.py"],
                "suppressions": {"allow": []},
            }
            repo = _init_repo(root, manifest=base_manifest)
            rc, _ = _run_loop(repo, ["start", "--goal", "Goal: strengthen manifest", "--profile", "standard"])
            self.assertEqual(rc, 0)

            # Strictly monotonic strengthening -> auto-passes without pause
            stronger = {
                "schema": 1,
                "gate": [{"name": "unit", "cmd": "true"}, {"name": "extra", "cmd": "true"}],
                "protect": ["app.py", "README.md"],
                "boundaries": [{"name": "pay", "cmd": "true", "covers": ["payments/**"]}],
                "suppressions": {"allow": []},
            }
            (repo / ".devloop" / "manifest.json").write_text(json.dumps(stronger, indent=2), encoding="utf-8")
            rc, v_ok = _run_loop(repo, ["verify"])
            self.assertEqual(rc, 0, msg=v_ok)
            self.assertTrue(v_ok["verify"]["monotonic_manifest_auto_approved"])

            # Weakened manifest (removed gate) -> pauses with red risk tier
            weaker = {
                "schema": 1,
                "gate": [],
                "protect": ["app.py"],
                "suppressions": {"allow": []},
            }
            (repo / ".devloop" / "manifest.json").write_text(json.dumps(weaker, indent=2), encoding="utf-8")
            rc, v_pause = _run_loop(repo, ["verify"])
            self.assertEqual(rc, 20, msg=v_pause)
            self.assertEqual(v_pause["status"], "PAUSED_FOR_DECISION")
            self.assertEqual(v_pause["reason"], "PROTECT_APPROVAL_REQUIRED")
            self.assertEqual(v_pause["next"]["risk_tier"], "red")

    def test_chaos_b_strict_secondary_timeout_degrades_cleanly_through_finish(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v6-chaos-strict-") as td:
            root = Path(td)
            reviewer_py = root / "strict_reviewer.py"
            reviewer_py.write_text(
                "import json, sys, time\n"
                "fam = sys.argv[1]\n"
                "if fam == 'gemini':\n"
                "    time.sleep(20)\n"
                "print(json.dumps({'verdict': 'ok', 'summary': 'primary clean', 'findings': []}))\n",
                encoding="utf-8",
            )
            roles_path, quota_path = _write_test_roles(
                root, reviewer_py, degrade_strict=True, primary_timeout_s=15, secondary_timeout_s=15, idle_timeout_s=1
            )
            repo = _init_repo(root, manifest={"schema": 1, "gate": [{"name": "ok", "cmd": "true"}]})
            env = {
                "DEV_LOOP_ROLES_FILE": str(roles_path),
                "DEV_LOOP_QUOTA_FILE": str(quota_path),
                "DEV_LOOP_REVIEW_IDLE_TIMEOUT_S": "1.0",
            }

            rc, s = _run_loop(
                repo,
                ["start", "--goal", "Goal: strict change", "--profile", "strict", "--user-requested-strict"],
                env_extra=env,
            )
            self.assertEqual(rc, 0, msg=s)
            (repo / "app.py").write_text("def add(a, b):\n    return a + b + 2\n", encoding="utf-8")

            rc, v = _run_loop(repo, ["verify"], env_extra=env)
            self.assertEqual(rc, 0, msg=v)

            rc, rev = _run_loop(repo, ["review", "--wait", "30"], env_extra=env)
            self.assertEqual(rc, 0, msg=rev)
            self.assertEqual(rev["review_status"], "COMPLETED")
            self.assertTrue(rev["partial_quorum"], msg=rev)
            self.assertEqual(rev["next"]["action"], "FINISH")

            # status and finish both respect degrade_strict_on_secondary_failure=True without stalling human!
            rc, st_out = _run_loop(repo, ["status"], env_extra=env)
            self.assertEqual(rc, 0, msg=st_out)
            self.assertEqual(st_out["next"]["action"], "FINISH")

            rc, fin = _run_loop(repo, ["finish"], env_extra=env)
            self.assertEqual(rc, 0, msg=fin)
            self.assertEqual(fin["phase"], "DONE")
            self.assertIn("partial quorum", fin["report"].lower())
            self.assertIn("IDLE_TIMEOUT", fin["report"])

    def test_chaos_c_dedupe_and_parallel_verify_speedup_benchmark(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v6-chaos-par-") as td:
            root = Path(td)
            counter = root / "dup.cnt"
            dup_cmd = f"{sys.executable} -c \"import time; time.sleep(0.35); open({str(counter)!r}, 'a').write('1')\""
            manifest = {
                "schema": 1,
                "gate": [
                    {"name": "g1", "cmd": dup_cmd},
                    {"name": "g2", "cmd": f"{sys.executable} -c \"import time; time.sleep(0.35); print(2)\""},
                    {"name": "g3", "cmd": f"{sys.executable} -c \"import time; time.sleep(0.35); print(3)\""},
                ],
                "verify": [
                    {"name": "v-dup", "cmd": f"rm -rf dist &&   {dup_cmd}", "covers": ["app.py"]},
                ],
            }
            repo = _init_repo(root, manifest=manifest)
            rc, _ = _run_loop(
                repo,
                [
                    "start",
                    "--goal",
                    "Goal: parallel benchmark",
                    "--profile",
                    "smoke",
                    "--accept",
                    f"pass:   {dup_cmd}  ",
                ],
            )
            self.assertEqual(rc, 0)
            (repo / "app.py").write_text("def add(a, b):\n    return a + b + 3\n", encoding="utf-8")

            t0 = time.monotonic()
            rc, v_par = _run_loop(repo, ["verify"])
            par_s = time.monotonic() - t0
            self.assertEqual(rc, 0, msg=v_par)
            self.assertLess(par_s, 0.95, msg=f"3x0.35s parallel + dedupe should finish < 0.95s, got {par_s:.3f}s")
            self.assertEqual(counter.read_text(encoding="utf-8"), "1")
            by_name = {(r["kind"], r["name"]): r for r in v_par["verify"]["results"]}
            self.assertEqual(by_name[("verify", "v-dup")]["deduped_from"], "gate:g1")
            self.assertEqual(by_name[("pass", "A1")]["deduped_from"], "gate:g1")

    def test_chaos_d_merkle_covers_cache_hit_unrelated_and_miss_covered(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v6-chaos-merkle-") as td:
            root = Path(td)
            cnt = root / "web.cnt"
            cmd = f"{sys.executable} -c \"open({str(cnt)!r}, 'a').write('w')\""
            manifest = {
                "schema": 1,
                "gate": [{"name": "web", "cmd": cmd, "covers": ["web/**"]}],
            }
            repo = _init_repo(root, manifest=manifest, extra_files={"web/index.ts": "export const x = 1;\n"})
            rc, _ = _run_loop(repo, ["start", "--goal", "Goal: merkle cache", "--profile", "smoke", "--accept", "show: echo ok"])
            self.assertEqual(rc, 0)

            # Cold run
            rc, v1 = _run_loop(repo, ["verify"])
            self.assertEqual(rc, 0, msg=v1)
            self.assertEqual(cnt.read_text(encoding="utf-8"), "w")

            # Unrelated edit -> full tree changes, Merkle covers cache HITS!
            (repo / "README.md").write_text("# Unrelated doc edit\n", encoding="utf-8")
            rc, v2 = _run_loop(repo, ["verify"])
            self.assertEqual(rc, 0, msg=v2)
            self.assertFalse(v2["cached"])
            self.assertEqual(cnt.read_text(encoding="utf-8"), "w")
            self.assertTrue(v2["verify"]["results"][0].get("cached_subtree"))

            # Covered edit -> Merkle cache MISSES and re-executes!
            (repo / "web" / "index.ts").write_text("export const x = 2;\n", encoding="utf-8")
            rc, v3 = _run_loop(repo, ["verify"])
            self.assertEqual(rc, 0, msg=v3)
            self.assertEqual(cnt.read_text(encoding="utf-8"), "ww")
            self.assertFalse(v3["verify"]["results"][0].get("cached_subtree", False))

    def test_chaos_e_tier3_boundary_mutation_replays_and_unconfigured_surface(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v6-chaos-bound-") as td:
            root = Path(td)
            repo = _init_repo(
                root,
                manifest={
                    "schema": 1,
                    "gate": [{"name": "ok", "cmd": "true"}],
                    "boundaries": [
                        {
                            "name": "xorpay-live",
                            "cmd": f"{sys.executable} -c \"import sys; sys.stderr.write('offline'); sys.exit(75)\"",
                            "covers": ["payments/xorpay.py"],
                            "on_env_unavailable": "warn_unverified",
                        }
                    ],
                },
                extra_files={
                    "payments/xorpay.py": "URL = 'http://qr.example/pay'\n",
                    "clients/webhook_client.py": "def send():\n    pass\n",
                },
            )

            # 1) XorPay mutation replay: golden recorded from live http:// catches mock assuming https://
            xorpay_golden = root / "xorpay.golden.json"
            live_cmd = f"{sys.executable} -c \"import json; print(json.dumps({{'status': 'ok', 'qr_url': 'http://xorpay.example/qr/1', 'token': 'sk_live_secret'}}))\""
            rc, upd = _run_loop(repo, ["boundary", "probe", "--cmd", live_cmd, "--vcr-fixture", str(xorpay_golden), "--update-golden"])
            self.assertEqual(rc, 0, msg=upd)
            self.assertNotIn("sk_live_secret", xorpay_golden.read_text(encoding="utf-8"))

            bad_mock = root / "xorpay_https_mock.json"
            bad_mock.write_text(json.dumps({"status": "ok", "qr_url": "https://xorpay.example/qr/1", "token": "mock"}), encoding="utf-8")
            rc, mock_chk = _run_loop(repo, ["boundary", "check-mock", "--mock", str(bad_mock), "--golden", str(xorpay_golden)])
            self.assertEqual(rc, 1, msg=mock_chk)
            self.assertTrue(any("url scheme" in d.lower() for d in mock_chk["diffs"]), msg=mock_chk)

            # 2) Goofish suggest mutation replay: missing `inputWords` caught as drift
            goofish_golden = root / "goofish.golden.json"
            gf_ok_cmd = f"{sys.executable} -c \"import json; print(json.dumps({{'inputWords': 'iphone', 'suggestions': ['iphone 16']}}))\""
            rc, _ = _run_loop(repo, ["boundary", "probe", "--cmd", gf_ok_cmd, "--vcr-fixture", str(goofish_golden), "--update-golden"])
            self.assertEqual(rc, 0)
            gf_drift_cmd = f"{sys.executable} -c \"import json; print(json.dumps({{'query': 'iphone', 'suggestions': ['iphone 16']}}))\""
            rc, drift = _run_loop(repo, ["boundary", "probe", "--cmd", gf_drift_cmd, "--vcr-fixture", str(goofish_golden)])
            self.assertEqual(rc, 1, msg=drift)
            self.assertEqual(drift["status"], "drift_detected")
            self.assertTrue(any("inputWords" in d for d in drift["diffs"]), msg=drift)

            # 3) EX_TEMPFAIL boundary + unconfigured boundary both surface in final report Section 5
            rc, _ = _run_loop(
                repo,
                ["start", "--goal", "Goal: payment update", "--profile", "smoke", "--accept", "pass: true"],
            )
            self.assertEqual(rc, 0)
            (repo / "payments" / "xorpay.py").write_text("URL = 'http://qr.example/pay2'\n", encoding="utf-8")
            (repo / "clients" / "webhook_client.py").write_text("def send():\n    return 1\n", encoding="utf-8")
            rc, vres = _run_loop(repo, ["verify"])
            self.assertEqual(rc, 0, msg=vres)
            self.assertEqual(vres["verify"]["boundary_warnings"][0]["name"], "xorpay-live")
            self.assertIn("clients/webhook_client.py", vres["verify"]["unconfigured_boundaries"])

            # Verify final report surfaces both boundary warning and unconfigured boundary file
            sl = store.load_slice_state(repo)
            assert sl is not None
            rep = _render_report_for_state(sl)
            self.assertIn("xorpay-live", rep)
            self.assertIn("clients/webhook_client.py", rep)

    def test_chaos_f_spike_profile_skips_code_gates_and_elevates_on_code(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v6-chaos-spike-") as td:
            root = Path(td)
            manifest = {
                "schema": 1,
                "gate": [{"name": "failing-code-gate", "cmd": "exit 1"}],
            }
            repo = _init_repo(root, manifest=manifest)
            rc, started = _run_loop(
                repo,
                ["start", "--goal", "Goal: write architecture RFC", "--profile", "plan", "--accept", "show: echo rfc-ready"],
            )
            self.assertEqual(rc, 0, msg=started)
            self.assertEqual(started["effective_profile"], "spike")

            # Doc-only change stays in `spike` and skips failing code gate!
            (repo / "docs").mkdir()
            (repo / "docs" / "rfc.md").write_text("# RFC\n", encoding="utf-8")
            rc, v_doc = _run_loop(repo, ["verify"])
            self.assertEqual(rc, 0, msg=v_doc)
            self.assertEqual(v_doc["effective_profile"], "spike")
            self.assertEqual(v_doc["verify"]["results"], [])
            self.assertEqual(v_doc["verify"]["specimens"][0]["output"], "rfc-ready")

            # Touching Python code auto-elevates `spike` -> `standard` and triggers the code gate!
            (repo / "app.py").write_text("def add(a, b):\n    return a + b + 9\n", encoding="utf-8")
            rc, v_code = _run_loop(repo, ["verify"])
            self.assertEqual(rc, 20, msg=v_code)
            self.assertEqual(v_code["effective_profile"], "standard")
            self.assertEqual(v_code["failed_stage"], "gate:failing-code-gate")

    def test_chaos_g_dag_overlap_rejection_start_isolate_probe_and_lessons(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v6-chaos-dag-") as td:
            root = Path(td)
            repo = _init_repo(root, manifest={"schema": 1, "gate": [{"name": "ok", "cmd": "true"}]}, branch="main")

            # 1) DAG rejects concurrent overlapping owns, accepts disjoint owns & emits briefs
            bad_dag = root / "bad_dag.json"
            bad_dag.write_text(
                json.dumps({
                    "id": "overlap-dag",
                    "slices": [
                        {"id": "a", "goal": "Edit core", "owns": ["src/**"], "depends_on": []},
                        {"id": "b", "goal": "Also edit core", "owns": ["src/api.py"], "depends_on": []},
                    ],
                }),
                encoding="utf-8",
            )
            rc, bad_res = _run_loop(repo, ["dag", "validate", str(bad_dag)])
            self.assertEqual(rc, 20, msg=bad_res)
            self.assertFalse(bad_res["ok"])
            self.assertTrue(any("overlapping owns" in e for e in bad_res["errors"]), msg=bad_res)

            good_dag = root / "good_dag.json"
            good_dag.write_text(
                json.dumps({
                    "id": "clean-dag",
                    "slices": [
                        {"id": "core", "goal": "Build core", "owns": ["core/**"], "depends_on": []},
                        {"id": "ui", "goal": "Build UI", "owns": ["ui/**"], "depends_on": []},
                        {"id": "wire", "goal": "Wire together", "owns": ["app.py"], "depends_on": ["core", "ui"]},
                    ],
                }),
                encoding="utf-8",
            )
            rc, good_res = _run_loop(repo, ["dag", "plan", str(good_dag)])
            self.assertEqual(rc, 0, msg=good_res)
            self.assertEqual(good_res["waves"], [["core", "ui"], ["wire"]])

            rc, briefs = _run_loop(repo, ["dag", "briefs", str(good_dag), "--repo", str(repo)])
            self.assertEqual(rc, 0, msg=briefs)
            self.assertEqual(len(briefs["briefs"]), 3)

            # 2) `start --isolate` from `main` provisions isolated CoW worktree & runs full smoke lifecycle
            wt_root = root / "wt_pool"
            rc, iso = _run_loop(
                repo,
                [
                    "start",
                    "--goal",
                    "Goal: isolated feature",
                    "--profile",
                    "smoke",
                    "--accept",
                    "pass: true",
                    "--isolate",
                    "--slug",
                    "iso-demo",
                    "--worktree-root",
                    str(wt_root),
                ],
            )
            self.assertEqual(rc, 0, msg=iso)
            iso_path = Path(iso["worktree"])
            self.assertTrue(iso_path.is_dir())
            self.assertTrue(iso["branch"].startswith("feat/dl-iso-demo-"))
            self.assertEqual(_git(repo, "symbolic-ref", "--short", "HEAD"), "main")

            (iso_path / "notes.md").write_text("# Isolated slice\n", encoding="utf-8")
            rc, iso_v = _run_loop(iso_path, ["verify"])
            self.assertEqual(rc, 0, msg=iso_v)
            rc, iso_f = _run_loop(iso_path, ["finish"])
            self.assertEqual(rc, 0, msg=iso_f)
            self.assertEqual(iso_f["phase"], "DONE")

            # Preflight merge + cleanup via `loop.py worktree`
            rc, pre = _run_loop(repo, ["worktree", "preflight", iso["branch"], "--repo", str(repo)])
            self.assertEqual(rc, 0, msg=pre)
            self.assertTrue(pre["ok"])

            rc, clean = _run_loop(repo, ["worktree", "cleanup", str(iso_path), "--delete-branch", "--repo", str(repo)])
            self.assertEqual(rc, 0, msg=clean)
            self.assertTrue(clean["removed"])

            # 3) `loop.py probe validate` delegation check
            (repo / "features").mkdir()
            (repo / "features" / "health.probe.json").write_text(
                json.dumps({
                    "journey": "health",
                    "driver": "http",
                    "base_url": "http://127.0.0.1:18080",
                    "steps": [{"id": "S1", "action": "assert_http", "path": "/health", "expect_status": 200}],
                }),
                encoding="utf-8",
            )
            rc, pval = _run_loop(repo, ["probe", "validate", "health", "--repo", str(repo)])
            self.assertEqual(rc, 0, msg=pval)
            self.assertTrue(pval["ok"])

            # 4) `loop.py lessons` closed-loop digest + auto off-tree runbook
            inbox = root / "lessons.inbox.jsonl"
            rec_a = {"ts": "2026-12-09T00:00:00Z", "repo": str(repo), "signal": "repeated_tool_error", "error_signature": "pytest failed missing fixture"}
            inbox.write_text(json.dumps(rec_a) + "\n" + json.dumps(rec_a) + "\n", encoding="utf-8")
            rc, dig = _run_loop(repo, ["lessons", "--inbox", str(inbox), "--out", "auto"])
            self.assertEqual(rc, 0, msg=dig)
            self.assertGreaterEqual(dig["totals"]["proposals"], 1)
            self.assertTrue(Path(dig["runbook_path"]).is_file())


class TestV6AuditRegressions(unittest.TestCase):
    """Regression suite covering every P0 and P1 finding from audit #16."""

    def test_p0_1_default_roles_disables_idle_kill_for_buffered_text(self) -> None:
        roles = json.loads((REPO_ROOT / "roles.json").read_text(encoding="utf-8"))
        rpol = roles["review_policy"]
        self.assertEqual(rpol["primary_timeout_s"], 360)
        self.assertEqual(rpol["secondary_timeout_s"], 240)
        self.assertEqual(rpol["idle_timeout_s"], 0)
        with tempfile.TemporaryDirectory(prefix="v6-p01-") as td:
            d = Path(td)
            silent_py = d / "silent.py"
            silent_py.write_text(
                "import json, time\ntime.sleep(0.6)\nprint(json.dumps({'verdict': 'ok', 'summary': 'done', 'findings': []}))\n",
                encoding="utf-8",
            )
            status_p = d / "st.json"
            meta_p = d / "meta.json"
            meta_p.write_text(
                json.dumps({
                    "argv": [sys.executable, str(silent_py)],
                    "snap_dir": str(d),
                    "out_path": str(d / "o"),
                    "err_path": str(d / "e"),
                    "reply_path": str(d / "r"),
                    "status_path": str(status_p),
                    "timeout_s": 10.0,
                    "idle_timeout_s": rpol["idle_timeout_s"],
                    "watchdog_poll_s": 0.1,
                }),
                encoding="utf-8",
            )
            self.assertEqual(runner.supervise_slot(meta_p), 0)
            self.assertEqual(json.loads(status_p.read_text(encoding="utf-8"))["status"], "DONE")

    def test_p0_2_cancel_supervisor_kills_child_and_grandchild_no_orphans(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v6-p02-") as td:
            d = Path(td)
            pids_file = d / "pids.json"
            child_py = d / "child_cli.py"
            child_py.write_text(
                "import json, os, pathlib, subprocess, time\n"
                "gc = subprocess.Popen(['sleep', '30'])\n"
                f"pathlib.Path({str(pids_file)!r}).write_text(json.dumps({{'child': os.getpid(), 'gc': gc.pid}}))\n"
                "time.sleep(30)\n",
                encoding="utf-8",
            )
            meta_p = d / "meta.json"
            status_p = d / "status.json"
            meta_p.write_text(
                json.dumps({
                    "argv": [sys.executable, str(child_py)],
                    "snap_dir": str(d),
                    "out_path": str(d / "o"),
                    "err_path": str(d / "e"),
                    "reply_path": str(d / "r"),
                    "status_path": str(status_p),
                    "timeout_s": 30.0,
                    "idle_timeout_s": 0.0,
                    "watchdog_poll_s": 0.05,
                }),
                encoding="utf-8",
            )
            sup_pid = runner._spawn_supervisor(meta_p, d)
            deadline = time.monotonic() + 5.0
            while not pids_file.is_file() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(pids_file.is_file(), "child CLI never started")
            pids = json.loads(pids_file.read_text(encoding="utf-8"))
            child_pid = int(pids["child"])
            gc_pid = int(pids["gc"])

            runner._kill_process_group(sup_pid)
            time.sleep(0.3)
            self.assertFalse(runner._pid_alive(sup_pid), "supervisor still alive")
            self.assertFalse(runner._pid_alive(child_pid), "child reviewer CLI orphaned!")
            self.assertFalse(runner._pid_alive(gc_pid), "grandchild process orphaned!")

    def test_p0_3_legacy_build_gates_serialize_and_run_before_verify_waves(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v6-p03-") as td:
            root = Path(td)
            log_file = root / "events.log"

            def _mk_cmd(tag: str, marker: str, delay: float) -> str:
                return (
                    f"{sys.executable} -c \"import time; "
                    f"open({str(log_file)!r}, 'a').write('{tag}:start\\n'); "
                    f"time.sleep({delay}); "
                    f"open({str(log_file)!r}, 'a').write('{tag}:end\\n')\" # {marker}"
                )

            # Mirrors real `刻章小程序` legacy v5 manifest (no `reads_only`, no `depends_on`)
            manifest = {
                "schema": 1,
                "gate": [
                    {"name": "web-check", "cmd": _mk_cmd("g1", "vue-tsc -b && npm run server:build", 0.12)},
                    {"name": "web-build", "cmd": _mk_cmd("g2", "cd web && rm -rf dist && npm run build", 0.12)},
                ],
                "verify": [
                    {"name": "e2e-pay", "cmd": _mk_cmd("e1", "npx tsx e2e-pay.ts", 0.05), "covers": ["app.py"]},
                    {"name": "e2e-admin", "cmd": _mk_cmd("e2", "npx tsx e2e-admin.ts", 0.05), "covers": ["app.py"]},
                ],
            }
            norm, errs = policy.validate_manifest(manifest)
            self.assertEqual(errs, [], msg=errs)
            assert norm is not None
            self.assertFalse(norm["gate"][0]["reads_only"])
            self.assertFalse(norm["gate"][1]["reads_only"])
            self.assertTrue(norm["verify"][0]["reads_only"])

            repo = _init_repo(root, manifest=manifest)
            rc, _ = _run_loop(repo, ["start", "--goal", "Goal: build before e2e", "--profile", "smoke", "--accept", "pass: true"])
            self.assertEqual(rc, 0)
            (repo / "app.py").write_text("def add(a, b):\n    return a + b + 42\n", encoding="utf-8")
            rc, vres = _run_loop(repo, ["verify"])
            self.assertEqual(rc, 0, msg=vres)

            events = log_file.read_text(encoding="utf-8").strip().splitlines()
            # Mutating build gates MUST NOT overlap each other, and BOTH must finish before any E2E starts!
            self.assertLess(events.index("g1:end"), events.index("g2:start"), msg=events)
            self.assertLess(events.index("g2:end"), events.index("e1:start"), msg=events)
            self.assertLess(events.index("g2:end"), events.index("e2:start"), msg=events)

    def test_p0_4_and_p1_5_worktree_cleanup_safety_and_start_isolate_rollback(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v6-p04-") as td:
            root = Path(td)
            repo = _init_repo(root, manifest={"schema": 1, "gate": [{"name": "ok", "cmd": "true"}]}, branch="main")

            # 1) Unregistered arbitrary path MUST NOT be deleted!
            innocent_dir = root / "do-not-delete"
            innocent_dir.mkdir()
            (innocent_dir / "keep.txt").write_text("precious\n", encoding="utf-8")
            with self.assertRaises(store.StoreError) as ctx_unreg:
                worktree.cleanup_worktree(repo, innocent_dir)
            self.assertEqual(ctx_unreg.exception.code, "UNMANAGED_WORKTREE")
            self.assertTrue((innocent_dir / "keep.txt").is_file())

            # 2) Foreign/manual git worktree (missing worktree_meta.json) MUST be refused!
            manual_wt = root / "manual-wt"
            _git(repo, "worktree", "add", "-b", "feat/manual-branch", str(manual_wt), "HEAD")
            with self.assertRaises(store.StoreError) as ctx_man:
                worktree.cleanup_worktree(repo, manual_wt, delete_branch=True)
            self.assertEqual(ctx_man.exception.code, "UNMANAGED_WORKTREE")
            self.assertTrue(manual_wt.is_dir())
            self.assertIn("feat/manual-branch", _git(repo, "branch", "--list", "feat/manual-branch"))

            # 3) Dirty dev-loop worktree rejected unless force=True
            wt = worktree.provision_worktree(repo, "dirty-check", clone_deps=False, worktree_root=root / "pool")
            wt_path = Path(wt["path"])
            (wt_path / "wip.txt").write_text("uncommitted\n", encoding="utf-8")
            with self.assertRaises(store.StoreError) as ctx_dirty:
                worktree.cleanup_worktree(repo, wt_path, delete_branch=True)
            self.assertEqual(ctx_dirty.exception.code, "DIRTY_WORKTREE")
            self.assertTrue((wt_path / "wip.txt").is_file())
            clean_res = worktree.cleanup_worktree(repo, wt_path, delete_branch=True, force=True)
            self.assertTrue(clean_res["removed"])
            self.assertTrue(clean_res["branch_deleted"])

            # 4) `start --isolate` rolls back provisioned worktree & branch if base manifest is invalid!
            bad_repo = _init_repo(root / "bad_man", branch="main")
            (bad_repo / ".devloop").mkdir()
            (bad_repo / ".devloop" / "manifest.json").write_text("{broken json", encoding="utf-8")
            _git(bad_repo, "add", ".")
            _git(bad_repo, "commit", "-m", "bad manifest")
            bad_pool = root / "bad_pool"
            rc, out = _run_loop(
                bad_repo,
                ["start", "--goal", "Goal: invalid manifest", "--isolate", "--slug", "rollback-me", "--worktree-root", str(bad_pool)],
            )
            self.assertEqual(rc, 20, msg=out)
            self.assertEqual(out["reason"], "INVALID_BASE_MANIFEST")
            self.assertEqual(list(bad_pool.glob("*")) if bad_pool.exists() else [], [])
            self.assertEqual(_git(bad_repo, "branch", "--list", "feat/dl-rollback-me-*"), "")

    def test_p0_5_ship_speculative_review_discloses_examiner_changes(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v6-p05-") as td:
            root = Path(td)
            prompt_copy = root / "captured_prompt.md"
            reviewer_py = root / "cap_rev.py"
            reviewer_py.write_text(
                "import json, pathlib, sys\n"
                f"pathlib.Path({str(prompt_copy)!r}).write_text(pathlib.Path(sys.argv[2]).read_text(encoding='utf-8'), encoding='utf-8')\n"
                "print(json.dumps({'verdict': 'ok', 'summary': 'checked', 'findings': []}))\n",
                encoding="utf-8",
            )
            roles_path, quota_path = _write_test_roles(root, reviewer_py)
            repo = _init_repo(
                root,
                manifest={"schema": 1, "gate": [{"name": "ok", "cmd": "true"}]},
                extra_files={"tests/test_app.py": "def test_ok():\n    assert True\n"},
            )
            env = {"DEV_LOOP_ROLES_FILE": str(roles_path), "DEV_LOOP_QUOTA_FILE": str(quota_path)}
            rc, _ = _run_loop(repo, ["start", "--goal", "Goal: update test", "--profile", "standard"], env_extra=env)
            self.assertEqual(rc, 0)
            (repo / "tests" / "test_app.py").write_text("def test_ok():\n    assert 1 == 1\n", encoding="utf-8")

            rc, shipped = _run_loop(repo, ["ship", "--wait", "20"], env_extra=env)
            self.assertEqual(rc, 0, msg=shipped)
            self.assertTrue(prompt_copy.is_file())
            prompt_txt = prompt_copy.read_text(encoding="utf-8")
            self.assertIn("EXAMINER DISCLOSURE", prompt_txt)
            self.assertIn("tests/test_app.py", prompt_txt)

    def test_p1_1_unified_covers_hash_and_subdir_lockfiles(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v6-p11-") as td:
            root = Path(td)
            repo = _init_repo(
                root,
                extra_files={
                    "frontend/src/App.tsx": "export const App = 1;\n",
                    "frontend/package-lock.json": '{"lockfileVersion": 3}\n',
                    "pyproject.toml": '[project]\nname = "demo"\n',
                },
            )
            _, tree1 = store.compute_candidate_tree(repo)
            h_store_1 = store.compute_covers_hash(repo, tree1, ["frontend/src/**"])
            h_vr_1, err1 = verify_report.compute_covers_hash(repo, ["frontend/src/**"], tree_sha=tree1)
            self.assertIsNone(err1)
            self.assertEqual(h_store_1, h_vr_1)
            self.assertEqual(len(h_store_1), 64)

            # Edit subdirectory lockfile -> BOTH store and verify_report invalidate identically!
            (repo / "frontend" / "package-lock.json").write_text('{"lockfileVersion": 3, "v": 2}\n', encoding="utf-8")
            _, tree2 = store.compute_candidate_tree(repo)
            h_store_2 = store.compute_covers_hash(repo, tree2, ["frontend/src/**"])
            h_vr_2, _ = verify_report.compute_covers_hash(repo, ["frontend/src/**"], tree_sha=tree2)
            self.assertEqual(h_store_2, h_vr_2)
            self.assertNotEqual(h_store_2, h_store_1)

            # Edit pyproject.toml -> BOTH invalidate identically!
            (repo / "pyproject.toml").write_text('[project]\nname = "demo2"\n', encoding="utf-8")
            _, tree3 = store.compute_candidate_tree(repo)
            h_store_3 = store.compute_covers_hash(repo, tree3, ["frontend/src/**"])
            h_vr_3, _ = verify_report.compute_covers_hash(repo, ["frontend/src/**"], tree_sha=tree3)
            self.assertEqual(h_store_3, h_vr_3)
            self.assertNotEqual(h_store_3, h_store_2)

    def test_p1_2_stale_artifact_cleanup_dep_cache_invalidation_wave_skip_and_dir_collision(self) -> None:
        self.assertNotEqual(verify_mod._safe_rule_dir_name("a:b"), verify_mod._safe_rule_dir_name("a/b"))
        with tempfile.TemporaryDirectory(prefix="v6-p12-") as td:
            root = Path(td)
            toggle = root / "write_art.flag"
            toggle.write_text("1", encoding="utf-8")
            art_cmd = (
                f"{sys.executable} -c \"import os, pathlib; "
                f"pathlib.Path({str(toggle)!r}).read_text() == '1' and "
                f"pathlib.Path(os.environ['DEVLOOP_ARTIFACT_DIR'], 'out.json').write_text('{{\\\"ok\\\":true}}')\""
            )
            e2e_cnt = root / "e2e.cnt"
            e2e_cmd = f"{sys.executable} -c \"open({str(e2e_cnt)!r}, 'a').write('e')\""
            manifest = {
                "schema": 1,
                "gate": [{"name": "srv", "cmd": "true", "covers": ["srv/**"]}],
                "verify": [
                    {"name": "art-check", "cmd": art_cmd, "covers": ["app.py"], "artifacts": ["out.json"]},
                    {"name": "dep-e2e", "cmd": e2e_cmd, "covers": ["ui/**"], "depends_on": ["srv"]},
                ],
            }
            repo = _init_repo(
                root,
                manifest=manifest,
                extra_files={"srv/api.py": "V = 1\n", "ui/view.ts": "export const v = 1;\n"},
            )
            rc, _ = _run_loop(repo, ["start", "--goal", "Goal: p1-2 cache & artifacts", "--profile", "smoke", "--accept", "pass: true"])
            self.assertEqual(rc, 0)

            # Run 1: passes and writes out.json; dep-e2e runs once.
            (repo / "app.py").write_text("def add(a, b):\n    return a + b + 1\n", encoding="utf-8")
            (repo / "ui" / "view.ts").write_text("export const v = 2;\n", encoding="utf-8")
            rc, v1 = _run_loop(repo, ["verify"])
            self.assertEqual(rc, 0, msg=v1)
            self.assertEqual(e2e_cnt.read_text(encoding="utf-8"), "e")

            # Run 2: edit upstream `srv/api.py` -> dep-e2e depends_on `srv`, so dep-e2e MUST invalidate & re-run!
            (repo / "srv" / "api.py").write_text("V = 2\n", encoding="utf-8")
            rc, v2 = _run_loop(repo, ["verify"])
            self.assertEqual(rc, 0, msg=v2)
            self.assertEqual(e2e_cnt.read_text(encoding="utf-8"), "ee")

            # Run 3: broken verify run exits 0 WITHOUT writing out.json -> stale out.json MUST be wiped & check MUST fail!
            toggle.write_text("0", encoding="utf-8")
            (repo / "app.py").write_text("def add(a, b):\n    return a + b + 2\n", encoding="utf-8")
            rc, v3 = _run_loop(repo, ["verify"])
            self.assertEqual(rc, 20, msg=v3)
            self.assertEqual(v3["failed_stage"], "verify:art-check")

            # Run 4: Wave 1 gate failure skips Wave 2 dependent verify rule!
            w2_cnt = root / "w2.cnt"
            fail_man = {
                "schema": 1,
                "gate": [{"name": "build", "cmd": "exit 1"}],
                "verify": [{"name": "e2e", "cmd": f"{sys.executable} -c \"open({str(w2_cnt)!r}, 'a').write('x')\"", "covers": ["app.py"]}],
            }
            repo2 = _init_repo(root / "wskip", manifest=fail_man)
            rc, _ = _run_loop(repo2, ["start", "--goal", "Goal: wave skip", "--profile", "smoke", "--accept", "pass: true"])
            self.assertEqual(rc, 0)
            (repo2 / "app.py").write_text("def add(a, b):\n    return a + b + 5\n", encoding="utf-8")
            rc, v_fail = _run_loop(repo2, ["verify"])
            self.assertEqual(rc, 20, msg=v_fail)
            self.assertFalse(w2_cnt.exists(), "Wave 2 verify must be skipped after Wave 1 gate failure")
            by_name = {r["name"]: r for r in v_fail["verify"]["results"]}
            self.assertEqual(by_name["e2e"].get("skipped_due_to_dependency"), "build")

    def test_p1_3_phase3_aborted_guard_does_not_clobber_cancelled_round(self) -> None:
        import threading

        with tempfile.TemporaryDirectory(prefix="v6-p13-") as td:
            root = Path(td)
            reviewer_py = root / "slow_rev.py"
            reviewer_py.write_text(
                "import json, time\ntime.sleep(3.0)\nprint(json.dumps({'verdict': 'ok', 'summary': 'ok', 'findings': []}))\n",
                encoding="utf-8",
            )
            roles_path, quota_path = _write_test_roles(root, reviewer_py)
            roles = json.loads(roles_path.read_text(encoding="utf-8"))
            repo = _init_repo(root, manifest={"schema": 1, "gate": [{"name": "ok", "cmd": "true"}]})
            env = {"DEV_LOOP_ROLES_FILE": str(roles_path), "DEV_LOOP_QUOTA_FILE": str(quota_path)}
            rc, _ = _run_loop(repo, ["start", "--goal", "Goal: p1-3 abort guard", "--profile", "standard"], env_extra=env)
            self.assertEqual(rc, 0)
            (repo / "app.py").write_text("def add(a, b):\n    return a + b + 1\n", encoding="utf-8")
            rc, _ = _run_loop(repo, ["verify"], env_extra=env)
            self.assertEqual(rc, 0)

            res_box: list[dict[str, Any]] = []
            prev_q = os.environ.get("DEV_LOOP_QUOTA_FILE")
            os.environ["DEV_LOOP_QUOTA_FILE"] = str(quota_path)
            try:
                def _worker() -> None:
                    res_box.append(runner.run_review(repo, roles, wait_s=10))

                th = threading.Thread(target=_worker)
                th.start()
                deadline = time.monotonic() + 5.0
                cancelled = False
                while time.monotonic() < deadline:
                    sl = store.load_slice_state(repo)
                    if sl and (sl.get("review") or {}).get("status") == "RUNNING":
                        with store.WorktreeLock(repo):
                            sl2 = store.load_slice_state(repo)
                            assert sl2 is not None
                            cancelled = runner.cancel_review_if_stale(repo, sl2, "new-tree-sha")
                            store.save_slice_state(repo, sl2)
                        break
                    time.sleep(0.05)
                th.join(timeout=10.0)
            finally:
                if prev_q is None:
                    os.environ.pop("DEV_LOOP_QUOTA_FILE", None)
                else:
                    os.environ["DEV_LOOP_QUOTA_FILE"] = prev_q

            self.assertTrue(cancelled)
            self.assertEqual(len(res_box), 1)
            self.assertEqual(res_box[0]["status"], "ABORTED", msg=res_box[0])
            final_sl = store.load_slice_state(repo)
            assert final_sl is not None
            self.assertEqual(final_sl["review"]["status"], "ABORTED")

    def test_p1_4_p1_6_p1_7_quota_corrupt_insufficient_blocker_and_monotonic_profile(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v6-p1467-") as td:
            root = Path(td)
            # P1-4: binary corrupt quota cache recovers cleanly without crashing
            bad_cache = root / "quota-cache.json"
            bad_cache.write_bytes(b"\xff\xfe\x00not-utf8")
            self.assertEqual(runner._load_quota_cache(bad_cache), {})

            # P1-7: monotonic `.devloop/manifest.json` stays `standard` (does NOT escalate to `strict`!)
            base_man = {"schema": 1, "gate": [{"name": "ok", "cmd": "true"}], "protect": ["app.py"]}
            repo_m = _init_repo(root / "mono", manifest=base_man)
            rc, _ = _run_loop(repo_m, ["start", "--goal", "Goal: monotonic", "--profile", "standard"])
            self.assertEqual(rc, 0)
            stronger_man = {"schema": 1, "gate": [{"name": "ok", "cmd": "true"}, {"name": "ok2", "cmd": "true"}], "protect": ["app.py"]}
            (repo_m / ".devloop" / "manifest.json").write_text(json.dumps(stronger_man), encoding="utf-8")
            rc, vm = _run_loop(repo_m, ["verify"])
            self.assertEqual(rc, 0, msg=vm)
            self.assertEqual(vm["effective_profile"], "standard")
            self.assertTrue(vm["verify"]["monotonic_manifest_auto_approved"])

            # P1-6: L2 INSUFFICIENT review preserves surviving reviewer's blocker findings!
            blocker_rev = root / "blk_rev.py"
            blocker_rev.write_text(
                "import json, sys\n"
                "if sys.argv[1] == 'gemini':\n"
                "    print('not json')\n"
                "    sys.exit(0)\n"
                "print(json.dumps({'verdict': 'issues_found', 'summary': 'has blocker', 'findings': [{"
                "'severity': 'blocker', 'file': 'app.py', 'line': 1, 'summary': 'SQL injection', 'failure_scenario': 'Exploit'"
                "}]}))\n",
                encoding="utf-8",
            )
            roles_path, quota_path = _write_test_roles(root, blocker_rev, degrade_strict=False)
            repo_s = _init_repo(root / "strict_blk", manifest={"schema": 1, "gate": [{"name": "ok", "cmd": "true"}]})
            env = {"DEV_LOOP_ROLES_FILE": str(roles_path), "DEV_LOOP_QUOTA_FILE": str(quota_path)}
            rc, _ = _run_loop(
                repo_s,
                ["start", "--goal", "Goal: strict blocker preserve", "--profile", "strict", "--user-requested-strict"],
                env_extra=env,
            )
            self.assertEqual(rc, 0)
            (repo_s / "app.py").write_text("def add(a, b):\n    return a + b + 1\n", encoding="utf-8")
            rc, _ = _run_loop(repo_s, ["verify"], env_extra=env)
            self.assertEqual(rc, 0)
            rc, r_insuff = _run_loop(repo_s, ["review", "--wait", "20"], env_extra=env)
            self.assertEqual(rc, 20, msg=r_insuff)
            self.assertEqual(r_insuff["reason"], "INSUFFICIENT_STRICT_REVIEWERS")
            self.assertEqual(len(r_insuff["findings"]), 1, msg=r_insuff)

            # Even after waiving missing 2nd reviewer, finish MUST STILL block on surviving blocker!
            rc, _ = _run_loop(
                repo_s,
                ["approve", "--kind", "review", "--target", "insufficient_strict_reviewers", "--user-said", "1 reviewer ok"],
                env_extra=env,
            )
            self.assertEqual(rc, 0)
            rc, fin_blk = _run_loop(repo_s, ["finish"], env_extra=env)
            self.assertEqual(rc, 20, msg=fin_blk)
            self.assertEqual(fin_blk["reason"], "STRICT_BLOCKER_DECISION_REQUIRED")

    def test_p1_8_p1_9_p1_10_probe_containment_boundary_mixed_url_and_lessons_accuracy(self) -> None:
        # P1-9: mixed URL + empty string array schema allows plain strings without false drift, still catches http://
        golden = boundary.extract_contract_schema([{"url": "https://a.com/x"}, {"url": ""}])
        self.assertEqual(boundary.diff_contract_schemas(boundary.extract_contract_schema([{"url": ""}]), golden), [])
        http_diffs = boundary.diff_contract_schemas(boundary.extract_contract_schema([{"url": "http://a.com/x"}]), golden)
        self.assertTrue(any("url scheme" in d.lower() for d in http_diffs), msg=http_diffs)

        with tempfile.TemporaryDirectory(prefix="v6-p1810-") as td:
            root = Path(td)
            repo = _init_repo(root, manifest={"schema": 1, "gate": [{"name": "ok", "cmd": "true"}]})

            # P1-8a: probe rejects spec `baseline_dir` escaping repository & evidence roots
            (repo / "features").mkdir()
            (repo / "features" / "escape.probe.json").write_text(
                json.dumps({
                    "journey": "escape",
                    "driver": "http",
                    "baseline_dir": str(root / "outside_dir"),
                    "steps": [{"id": "S1", "action": "assert_http", "url": "http://127.0.0.1:9", "expect_status": 200}],
                }),
                encoding="utf-8",
            )
            rc_esc, out_esc = probe.run_probe(repo, "escape", evidence_root=root / "ev")
            self.assertEqual(rc_esc, 1, msg=out_esc)
            self.assertTrue(any("escapes" in e for e in out_esc.get("errors", [])), msg=out_esc)

            # P1-8b: transient EX_TEMPFAIL launch failure MUST NOT overwrite existing passing covers-<hash>/report.json!
            (repo / "features" / "cached.probe.json").write_text(
                json.dumps({
                    "journey": "cached",
                    "driver": "http",
                    "covers": ["app.py"],
                    "launch": {"cmd": f"{sys.executable} -c \"import sys; sys.exit(1)\"", "ready_url": "http://127.0.0.1:19999/health", "startup_timeout_s": 1.0},
                    "steps": [{"id": "S1", "action": "assert_http", "path": "/health", "expect_status": 200}],
                }),
                encoding="utf-8",
            )
            ch, _ = verify_report.compute_covers_hash(repo, ["app.py"])
            assert ch is not None
            ev_root = root / "ev2"
            covers_rep = ev_root / repo.name / f"covers-{ch}" / "cached" / "report.json"
            covers_rep.parent.mkdir(parents=True)
            covers_rep.write_text(json.dumps({"schema": 1, "journey": "cached", "doctor": {"ok": True}, "marker": "keep-me"}), encoding="utf-8")
            rc_tf, _ = probe.run_probe(repo, "cached", evidence_root=ev_root)
            self.assertEqual(rc_tf, probe.EX_TEMPFAIL)
            self.assertEqual(json.loads(covers_rep.read_text(encoding="utf-8")).get("marker"), "keep-me")

            # P1-10a: lessons_hook Stop-hook captures `error_signature` on `repeated_tool_error`
            tr = root / "transcript.jsonl"
            err_msg = "AssertionError: expected 200 got 502 on /api/pay"
            tr.write_text(
                "\n".join([
                    json.dumps({"type": "user", "message": {"role": "user", "content": "run tests"}}),
                    json.dumps({"type": "tool_result", "is_error": True, "content": err_msg}),
                    json.dumps({"type": "tool_result", "is_error": True, "content": err_msg}),
                ]) + "\n",
                encoding="utf-8",
            )
            _, rec = lessons_hook.evaluate_payload({
                "hook_event_name": "Stop",
                "session_id": "s-err-1",
                "cwd": str(repo),
                "transcript_path": str(tr),
                "last_user_message": "run tests",
                "stop_hook_active": False,
            })
            assert rec is not None
            self.assertEqual(rec["signal"], "repeated_tool_error")
            self.assertIn("assertionerror", str(rec.get("error_signature") or "").lower())

            # P1-10b: lessons_hook --digest scans `<git-common-dir>/dev-loop/v5/slices/*/decisions.jsonl` for real waivers!
            dec_dir = store.slice_artifacts_dir(repo, "sl-real-waiver")
            dec_dir.mkdir(parents=True, exist_ok=True)
            (dec_dir / "decisions.jsonl").write_text(
                json.dumps({"ts": "2026-12-09T00:00:00Z", "slice_id": "sl-real-waiver", "kind": "review", "target": "insufficient_strict_reviewers", "user_said": "ok"}) + "\n",
                encoding="utf-8",
            )
            digest = lessons_hook.digest_lessons(root / "empty.jsonl", repo)
            self.assertEqual(digest["stats_summary"]["strict_waivers"], 1)


def _render_report_for_state(sl: dict[str, Any]) -> str:
    from devloop import review as review_mod

    return review_mod.render_final_report(
        sl,
        {"branch": sl["branch"], "slices_completed": 1, "review_jobs": 0, "reviewer_seconds": 0.0},
        commit_sha="deadbeef",
    )


if __name__ == "__main__":
    unittest.main()
