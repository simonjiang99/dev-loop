#!/usr/bin/env python3
"""Behavior tests for Dev-Loop v6 verify engine: parallel DAG, dedupe, Merkle covers cache,
monotonic manifest auto-approval, Tier 3 boundary EX_TEMPFAIL handling, spike profile, and lock diagnostics.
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

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from devloop import policy, state as st, store, verify as verify_mod


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(["git", *args], cwd=str(repo), text=True, capture_output=True, check=True)
    return res.stdout.strip()


def _init_repo(root: Path, *, manifest: dict | None = None, extra_files: dict[str, str] | None = None) -> Path:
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
    _git(repo, "checkout", "-b", "feat/v6-verify-test")
    return repo


def _make_slice(
    repo: Path,
    *,
    slice_id: str = "sl-v6-1",
    profile: str = "standard",
    acceptance: list[dict] | None = None,
) -> dict:
    base_sha = _git(repo, "rev-parse", "HEAD")
    return st.new_slice_state(
        slice_id=slice_id,
        branch="feat/v6-verify-test",
        base_sha=base_sha,
        goal="Goal: verify v6 engine",
        mechanism="parallel dag + merkle cache",
        non_goals=[],
        acceptance=acceptance or [],
        requested_profile=profile,
        effective_profile=profile,
        user_requested_strict=False,
        author_family="gemini",
        created_at="2026-12-09T00:00:00+00:00",
    )


class TestV6VerifyDagEngine(unittest.TestCase):
    def test_parallel_dag_speedup_and_serial_escape_hatch(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v6-par-") as td:
            sleep_400 = f"{sys.executable} -c \"import time; time.sleep(0.4); print('ok')\""
            manifest = {
                "schema": 1,
                "gate": [
                    {"name": "g1", "cmd": f"{sleep_400} && {sys.executable} -c \"print('1')\""},
                    {"name": "g2", "cmd": f"{sleep_400} && {sys.executable} -c \"print('2')\""},
                    {"name": "g3", "cmd": f"{sleep_400} && {sys.executable} -c \"print('3')\""},
                ],
            }
            repo = _init_repo(Path(td), manifest=manifest)
            sl = _make_slice(
                repo,
                acceptance=[
                    {"id": "A1", "kind": "show", "cmd": f"{sys.executable} -c \"import time; time.sleep(0.35); print('sp1')\""},
                    {"id": "A2", "kind": "show", "cmd": f"{sys.executable} -c \"import time; time.sleep(0.35); print('sp2')\""},
                ],
            )
            prev_serial = os.environ.pop("DEV_LOOP_VERIFY_SERIAL", None)
            try:
                t0 = time.monotonic()
                res = verify_mod.run_verify(repo, sl)
                par_elapsed = time.monotonic() - t0
            finally:
                if prev_serial is not None:
                    os.environ["DEV_LOOP_VERIFY_SERIAL"] = prev_serial

            self.assertEqual(res["status"], "OK", msg=res)
            # 3x 0.4s checks + 2x 0.35s specimens would be ~1.9s serial; parallel must finish well under 0.9s
            # (allow 0.9s ceiling as specified for 3x 0.4s gates; note max_workers=4 runs 4 then 1 specimen).
            # Run dedicated 3x 0.4s check without extra 5th task to assert strict < 0.9s!
            sl_three = _make_slice(repo, slice_id="sl-v6-par3")
            t0 = time.monotonic()
            res3 = verify_mod.run_verify(repo, sl_three)
            elapsed3 = time.monotonic() - t0
            self.assertEqual(res3["status"], "OK", msg=res3)
            self.assertLess(elapsed3, 0.9, msg=f"Expected parallel 3x0.4s < 0.9s, got {elapsed3:.3f}s")
            # Deterministic result & specimen ordering preserved
            self.assertEqual([r["name"] for r in res["verify"]["results"]], ["g1", "g2", "g3"])
            self.assertEqual([s["id"] for s in res["verify"]["specimens"]], ["A1", "A2"])
            self.assertIn("sp1", res["verify"]["specimens"][0]["output"])
            self.assertIn("sp2", res["verify"]["specimens"][1]["output"])

            # Serial escape hatch DEV_LOOP_VERIFY_SERIAL=1 forces sequential execution (~0.75s for 3x0.25s)
            manifest_s = {
                "schema": 1,
                "gate": [
                    {"name": f"s{i}", "cmd": f"{sys.executable} -c \"import time; time.sleep(0.25); print({i})\""}
                    for i in range(1, 4)
                ],
            }
            repo_s = _init_repo(Path(td) / "serial_sub", manifest=manifest_s)
            sl_s = _make_slice(repo_s, slice_id="sl-v6-ser")
            old_env = os.environ.get("DEV_LOOP_VERIFY_SERIAL")
            os.environ["DEV_LOOP_VERIFY_SERIAL"] = "1"
            try:
                ts0 = time.monotonic()
                res_s = verify_mod.run_verify(repo_s, sl_s)
                ser_elapsed = time.monotonic() - ts0
            finally:
                if old_env is None:
                    os.environ.pop("DEV_LOOP_VERIFY_SERIAL", None)
                else:
                    os.environ["DEV_LOOP_VERIFY_SERIAL"] = old_env
            self.assertEqual(res_s["status"], "OK", msg=res_s)
            self.assertGreaterEqual(ser_elapsed, 0.7, msg=f"Expected serial >= 0.7s, got {ser_elapsed:.3f}s")

    def test_command_canonicalization_and_deduplication(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v6-dedupe-") as td:
            root = Path(td)
            counter = root / "count.txt"
            art_counter = root / "art_count.txt"
            base_cmd = f"{sys.executable} -c \"open({str(counter)!r}, 'a').write('x')\""
            art_cmd = (
                f"{sys.executable} -c \"import os, pathlib; "
                f"open({str(art_counter)!r}, 'a').write('a'); "
                f"pathlib.Path(os.environ['DEVLOOP_ARTIFACT_DIR'], 'out.json').write_text('{{}}')\""
            )
            manifest = {
                "schema": 1,
                "gate": [
                    {"name": "unit", "cmd": base_cmd},
                ],
                "verify": [
                    {
                        "name": "v-dup",
                        "cmd": f"rm -rf dist &&   {base_cmd}",
                        "covers": ["app.py"],
                    },
                    {
                        "name": "v-art",
                        "cmd": art_cmd,
                        "covers": ["app.py"],
                        "artifacts": ["out.json"],
                    },
                ],
            }
            repo = _init_repo(root, manifest=manifest)
            sl = _make_slice(
                repo,
                acceptance=[
                    {"id": "A1", "kind": "pass", "cmd": f"  {base_cmd}  "},
                ],
            )
            (repo / "app.py").write_text("def add(a, b):\n    return a + b + 0\n", encoding="utf-8")

            res = verify_mod.run_verify(repo, sl)
            self.assertEqual(res["status"], "OK", msg=res)
            # Command ran ONCE across gate:unit, verify:v-dup, and pass:A1!
            self.assertEqual(counter.read_text(encoding="utf-8"), "x")
            self.assertEqual(art_counter.read_text(encoding="utf-8"), "a")

            by_key = {(r["kind"], r["name"]): r for r in res["verify"]["results"]}
            self.assertNotIn("deduped_from", by_key[("gate", "unit")])
            self.assertEqual(by_key[("verify", "v-dup")].get("deduped_from"), "gate:unit")
            self.assertEqual(by_key[("verify", "v-dup")]["elapsed_s"], 0.0)
            self.assertEqual(by_key[("pass", "A1")].get("deduped_from"), "gate:unit")
            self.assertEqual(by_key[("pass", "A1")]["elapsed_s"], 0.0)
            self.assertNotIn("deduped_from", by_key[("verify", "v-art")])

            # Directory context `cd ... && ...` must remain distinct when canonicalizing
            c1 = policy.canonicalize_cmd("cd web && rm -rf dist && npm run check")
            c2 = policy.canonicalize_cmd("cd api && rm -rf dist && npm run check")
            c3 = policy.canonicalize_cmd("cd web && npm   run   check")
            self.assertNotEqual(c1, c2)
            self.assertEqual(c1, c3)

            # Failing duplicate command ALSO dedupes and runs only once
            fail_counter = root / "fail_count.txt"
            fail_cmd = f"{sys.executable} -c \"import sys; open({str(fail_counter)!r}, 'a').write('f'); sys.exit(2)\""
            manifest_f = {"schema": 1, "gate": [{"name": "gfail", "cmd": fail_cmd}]}
            repo_f = _init_repo(root / "fail_dup", manifest=manifest_f)
            sl_f = _make_slice(repo_f, slice_id="sl-fail-dup", acceptance=[{"id": "A1", "kind": "pass", "cmd": f"  {fail_cmd}"}])
            res_f = verify_mod.run_verify(repo_f, sl_f)
            self.assertEqual(res_f["status"], "FAIL", msg=res_f)
            self.assertEqual(fail_counter.read_text(encoding="utf-8"), "f")
            f_by_key = {(r["kind"], r["name"]): r for r in res_f["verify"]["results"]}
            self.assertEqual(f_by_key[("pass", "A1")].get("deduped_from"), "gate:gfail")
            self.assertEqual(f_by_key[("pass", "A1")]["elapsed_s"], 0.0)
            self.assertFalse(f_by_key[("pass", "A1")]["ok"])

    def test_merkle_covers_cache_hit_miss_lockfile_and_artifact_restore(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v6-merkle-") as td:
            root = Path(td)
            gate_counter = root / "gate_runs.txt"
            verify_counter = root / "verify_runs.txt"
            gate_cmd = f"{sys.executable} -c \"open({str(gate_counter)!r}, 'a').write('g')\""
            verify_cmd = (
                f"{sys.executable} -c \"import os, pathlib; "
                f"open({str(verify_counter)!r}, 'a').write('v'); "
                f"pathlib.Path(os.environ['DEVLOOP_ARTIFACT_DIR'], 'report.json').write_text('{{\\\"ok\\\":true}}')\""
            )
            manifest = {
                "schema": 1,
                "gate": [
                    {"name": "web-gate", "cmd": gate_cmd, "covers": ["web/**"]},
                ],
                "verify": [
                    {"name": "web-art", "cmd": verify_cmd, "covers": ["web/**"], "artifacts": ["report.json"]},
                ],
            }
            repo = _init_repo(
                root,
                manifest=manifest,
                extra_files={
                    "web/index.ts": "export const v = 1;\n",
                    "package-lock.json": '{"lockfileVersion": 3}\n',
                },
            )

            # Direct covers_hash determinism, extra_paths, lockfile sensitivity, & speed check
            _, tree0 = store.compute_candidate_tree(repo)
            t0 = time.monotonic()
            h0 = store.compute_covers_hash(repo, tree0, ["web/**"])
            hash_ms = (time.monotonic() - t0) * 1000.0
            self.assertEqual(len(h0), 64)
            self.assertLess(hash_ms, 200.0)
            h_extra_a = store.compute_covers_hash(repo, tree0, ["web/**"], extra_paths=["README.md"])
            self.assertNotEqual(h0, h_extra_a)
            (repo / "pyproject.toml").write_text('[project]\nname = "demo"\n', encoding="utf-8")
            _, tree_pyp = store.compute_candidate_tree(repo)
            self.assertNotEqual(h0, store.compute_covers_hash(repo, tree_pyp, ["web/**"]))
            (repo / "pyproject.toml").unlink()

            # Run 1: edit web/index.ts -> both gate and verify run (cold cache)
            sl = _make_slice(repo, slice_id="sl-merkle-1")
            (repo / "web" / "index.ts").write_text("export const v = 2;\n", encoding="utf-8")
            res1 = verify_mod.run_verify(repo, sl)
            self.assertEqual(res1["status"], "OK", msg=res1)
            self.assertEqual(gate_counter.read_text(encoding="utf-8"), "g")
            self.assertEqual(verify_counter.read_text(encoding="utf-8"), "v")
            for r in res1["verify"]["results"]:
                self.assertFalse(r.get("cached_subtree", False))

            # Run 2: edit unrelated README.md -> full tree changes, BOTH hit Merkle subtree cache!
            (repo / "README.md").write_text("# Updated docs\n", encoding="utf-8")
            _, tree_unrelated = store.compute_candidate_tree(repo)
            self.assertNotEqual(tree_unrelated, res1["tree_sha"])
            res2 = verify_mod.run_verify(repo, sl)
            self.assertEqual(res2["status"], "OK", msg=res2)
            self.assertFalse(res2["cached"])
            self.assertEqual(gate_counter.read_text(encoding="utf-8"), "g")
            self.assertEqual(verify_counter.read_text(encoding="utf-8"), "v")
            for r in res2["verify"]["results"]:
                self.assertTrue(r.get("cached_subtree"), msg=r)
                self.assertEqual(r["elapsed_s"], 0.0)

            # Run 2b: brand-new slice (empty verify_artifacts dir) STILL hits cache & restores report.json!
            sl2 = _make_slice(repo, slice_id="sl-merkle-2")
            res2b = verify_mod.run_verify(repo, sl2)
            self.assertEqual(res2b["status"], "OK", msg=res2b)
            self.assertEqual(gate_counter.read_text(encoding="utf-8"), "g")
            self.assertEqual(verify_counter.read_text(encoding="utf-8"), "v")
            restored_art = (
                store.slice_artifacts_dir(repo, "sl-merkle-2")
                / "verify_artifacts"
                / verify_mod._safe_rule_dir_name("web-art")
                / "report.json"
            )
            self.assertTrue(restored_art.is_file())
            self.assertIn('"ok":true', restored_art.read_text(encoding="utf-8"))

            # Run 3: force=True bypasses Merkle cache
            res3 = verify_mod.run_verify(repo, sl, force=True)
            self.assertEqual(res3["status"], "OK", msg=res3)
            self.assertEqual(gate_counter.read_text(encoding="utf-8"), "gg")
            self.assertEqual(verify_counter.read_text(encoding="utf-8"), "vv")

            # Run 4: edit covered file web/index.ts -> cache MISS
            (repo / "web" / "index.ts").write_text("export const v = 3;\n", encoding="utf-8")
            res4 = verify_mod.run_verify(repo, sl)
            self.assertEqual(res4["status"], "OK", msg=res4)
            self.assertEqual(gate_counter.read_text(encoding="utf-8"), "ggg")
            self.assertEqual(verify_counter.read_text(encoding="utf-8"), "vvv")

            # Run 5: edit lockfile package-lock.json -> cache MISS (zero false hits!)
            (repo / "package-lock.json").write_text('{"lockfileVersion": 3, "deps": 1}\n', encoding="utf-8")
            res5 = verify_mod.run_verify(repo, sl)
            self.assertEqual(res5["status"], "OK", msg=res5)
            self.assertEqual(gate_counter.read_text(encoding="utf-8"), "gggg")
            self.assertEqual(verify_counter.read_text(encoding="utf-8"), "vvvv")

            # Corrupt cache JSON is fail-safe (returns None, does not crash)
            bad_path = store.check_cache_path(repo, "corrupt_key")
            bad_path.parent.mkdir(parents=True, exist_ok=True)
            bad_path.write_text("{not valid json", encoding="utf-8")
            self.assertIsNone(store.load_check_cache(repo, "corrupt_key"))

            # Unscoped `pass:` check must NOT falsely dedupe from a scoped `cached_subtree` hit!
            sl_unscoped = _make_slice(
                repo,
                slice_id="sl-merkle-unscoped",
                acceptance=[{"id": "A1", "kind": "pass", "cmd": gate_cmd}],
            )
            (repo / "README.md").write_text("# Unrelated edit for unscoped check\n", encoding="utf-8")
            before_cnt = len(gate_counter.read_text(encoding="utf-8"))
            res_u = verify_mod.run_verify(repo, sl_unscoped)
            self.assertEqual(res_u["status"], "OK", msg=res_u)
            u_by_key = {(r["kind"], r["name"]): r for r in res_u["verify"]["results"]}
            self.assertTrue(u_by_key[("gate", "web-gate")].get("cached_subtree"))
            self.assertNotIn("deduped_from", u_by_key[("pass", "A1")])
            self.assertEqual(len(gate_counter.read_text(encoding="utf-8")), before_cnt + 1)

    def test_topological_depends_on_waves_reads_only_and_cycles(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v6-topo-") as td:
            root = Path(td)
            order_log = root / "order.log"

            def _log_cmd(tag: str, delay: float = 0.0) -> str:
                return (
                    f"{sys.executable} -c \"import time; "
                    f"open({str(order_log)!r}, 'a').write('{tag}:start\\n'); "
                    f"time.sleep({delay}); "
                    f"open({str(order_log)!r}, 'a').write('{tag}:end\\n')\""
                )

            manifest = {
                "schema": 1,
                "gate": [
                    {"name": "build", "cmd": _log_cmd("build", 0.12)},
                    {"name": "lint", "cmd": _log_cmd("lint", 0.05)},
                ],
                "verify": [
                    {"name": "e2e", "cmd": _log_cmd("e2e", 0.05), "covers": ["app.py"], "depends_on": ["build"]},
                    {"name": "post", "cmd": _log_cmd("post", 0.01), "covers": ["app.py"], "depends_on": ["e2e"]},
                    # Unactivated rule that `unact_dep` could refer to; also test rule depending on unactivated rule
                    {"name": "never_runs", "cmd": "exit 1", "covers": ["other/**"]},
                    {"name": "after_optional", "cmd": _log_cmd("after_opt", 0.01), "covers": ["app.py"], "depends_on": ["never_runs"]},
                ],
            }
            repo = _init_repo(root, manifest=manifest)
            sl = _make_slice(repo)
            (repo / "app.py").write_text("def add(a, b):\n    return a + b + 1\n", encoding="utf-8")

            res = verify_mod.run_verify(repo, sl)
            self.assertEqual(res["status"], "OK", msg=res)
            events = order_log.read_text(encoding="utf-8").strip().splitlines()
            self.assertLess(events.index("build:end"), events.index("e2e:start"), msg=events)
            self.assertLess(events.index("e2e:end"), events.index("post:start"), msg=events)
            self.assertIn("after_opt:end", events)
            self.assertEqual(
                [r["name"] for r in res["verify"]["results"]],
                ["build", "lint", "e2e", "post", "after_optional"],
            )

            # reads_only=False checks must not overlap with each other
            serial_log = root / "serial_reads.log"

            def _slog(tag: str) -> str:
                return (
                    f"{sys.executable} -c \"import time; "
                    f"open({str(serial_log)!r}, 'a').write('{tag}:start\\n'); "
                    f"time.sleep(0.1); "
                    f"open({str(serial_log)!r}, 'a').write('{tag}:end\\n')\""
                )

            manifest_ro = {
                "schema": 1,
                "gate": [
                    {"name": "mut1", "cmd": _slog("m1"), "reads_only": False},
                    {"name": "mut2", "cmd": _slog("m2"), "reads_only": False},
                ],
            }
            repo_ro = _init_repo(root / "ro", manifest=manifest_ro)
            res_ro = verify_mod.run_verify(repo_ro, _make_slice(repo_ro, slice_id="sl-ro"))
            self.assertEqual(res_ro["status"], "OK", msg=res_ro)
            ro_events = serial_log.read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(ro_events, ["m1:start", "m1:end", "m2:start", "m2:end"])

            # Cycle in depends_on is rejected early at manifest validation AND in wave planner
            manifest_cyc = {
                "schema": 1,
                "gate": [
                    {"name": "a", "cmd": "true", "depends_on": ["b"]},
                    {"name": "b", "cmd": "true", "depends_on": ["a"]},
                ],
            }
            repo_cyc = _init_repo(root / "cyc", manifest=manifest_cyc)
            with self.assertRaises(store.StoreError) as cyc_ctx:
                verify_mod.run_verify(repo_cyc, _make_slice(repo_cyc, slice_id="sl-cyc"))
            self.assertEqual(cyc_ctx.exception.code, "INVALID_BASE_MANIFEST")
            self.assertIn("cycle", cyc_ctx.exception.message.lower())

            with self.assertRaises(ValueError):
                policy.plan_verify_waves([
                    {"name": "a", "depends_on": ["b"]},
                    {"name": "b", "depends_on": ["a"]},
                ])
            with self.assertRaises(ValueError):
                policy.plan_verify_waves([{"name": "x", "depends_on": ["missing"]}])

    def test_monotonic_manifest_auto_pass_vs_weakened_pause(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v6-mono-") as td:
            root = Path(td)
            base_manifest = {
                "schema": 1,
                "gate": [{"name": "unit", "cmd": "true"}],
                "protect": ["app.py"],
                "verify": [{"name": "v1", "cmd": "true", "covers": ["src/**"]}],
                "suppressions": {"allow": []},
            }
            repo = _init_repo(root, manifest=base_manifest)

            # 1) Strictly monotonic strengthening (adds new gate, protect, boundary, widens verify covers) -> auto-approves!
            stronger = {
                "schema": 1,
                "gate": [
                    {"name": "unit", "cmd": "true"},
                    {"name": "extra", "cmd": "true"},
                ],
                "protect": ["app.py", "README.md"],
                "verify": [{"name": "v1", "cmd": "true", "covers": ["src/**", "lib/**"]}],
                "boundaries": [{"name": "b1", "cmd": "true", "covers": ["client/**"]}],
                "suppressions": {"allow": []},
            }
            (repo / ".devloop" / "manifest.json").write_text(json.dumps(stronger, indent=2), encoding="utf-8")
            sl_ok = _make_slice(repo, slice_id="sl-mono-ok")
            pre = verify_mod.run_static_precheck(repo, sl_ok)
            self.assertEqual(pre["status"], "OK", msg=pre)
            self.assertTrue(pre["ok"])
            self.assertTrue(pre["monotonic_manifest_auto_approved"])
            self.assertNotIn(".devloop/manifest.json", pre["protect_hits"])

            vres = verify_mod.run_verify(repo, sl_ok)
            self.assertEqual(vres["status"], "OK", msg=vres)
            self.assertTrue(vres["verify"]["monotonic_manifest_auto_approved"])
            self.assertEqual(st.unresolved_protect_hits(sl_ok), [])

            # 2) Monotonic manifest + ALSO modified protected app.py -> still pauses for app.py only!
            (repo / "app.py").write_text("def add(a, b):\n    return a + b + 2\n", encoding="utf-8")
            sl_both = _make_slice(repo, slice_id="sl-mono-both")
            pre_both = verify_mod.run_static_precheck(repo, sl_both)
            self.assertEqual(pre_both["status"], "PAUSED_FOR_DECISION", msg=pre_both)
            self.assertEqual(pre_both["paths"], ["app.py"])
            (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

            # 3) Weakened manifest (removed gate) -> pauses!
            weak_gate = {
                "schema": 1,
                "gate": [],
                "protect": ["app.py"],
                "verify": [{"name": "v1", "cmd": "true", "covers": ["src/**"]}],
            }
            (repo / ".devloop" / "manifest.json").write_text(json.dumps(weak_gate), encoding="utf-8")
            sl_w1 = _make_slice(repo, slice_id="sl-weak-1")
            pre_w1 = verify_mod.run_static_precheck(repo, sl_w1)
            self.assertEqual(pre_w1["status"], "PAUSED_FOR_DECISION", msg=pre_w1)
            self.assertEqual(pre_w1["reason"], "PROTECT_APPROVAL_REQUIRED")
            self.assertIn(".devloop/manifest.json", pre_w1["paths"])

            # 4) Weakened manifest (expanded suppressions.allow) -> pauses!
            weak_allow = {
                "schema": 1,
                "gate": [{"name": "unit", "cmd": "true"}],
                "protect": ["app.py"],
                "verify": [{"name": "v1", "cmd": "true", "covers": ["src/**"]}],
                "suppressions": {
                    "allow": [{"rule": "noqa:F401", "paths": ["app.py"], "reason": "trying to sneak allow"}]
                },
            }
            (repo / ".devloop" / "manifest.json").write_text(json.dumps(weak_allow), encoding="utf-8")
            sl_w2 = _make_slice(repo, slice_id="sl-weak-2")
            pre_w2 = verify_mod.run_static_precheck(repo, sl_w2)
            self.assertEqual(pre_w2["status"], "PAUSED_FOR_DECISION", msg=pre_w2)
            self.assertIn(".devloop/manifest.json", pre_w2["paths"])

    def test_tier3_boundary_ex_tempfail_warn_vs_fail(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v6-bound-") as td:
            root = Path(td)
            manifest = {
                "schema": 1,
                "gate": [{"name": "ok", "cmd": "true"}],
                "boundaries": [
                    {
                        "name": "live-ok",
                        "cmd": f"{sys.executable} -c \"print('schema ok')\"",
                        "covers": ["client/**"],
                        "mode": "read_only_live",
                        "on_env_unavailable": "warn_unverified",
                    },
                    {
                        "name": "live-offline",
                        "cmd": f"{sys.executable} -c \"import sys; sys.stderr.write('no creds'); sys.exit(75)\"",
                        "covers": ["client/**"],
                        "mode": "sandbox_live",
                        "on_env_unavailable": "warn_unverified",
                    },
                    {
                        "name": "unrelated-boundary",
                        "cmd": "exit 1",
                        "covers": ["payments/**"],
                        "on_env_unavailable": "fail",
                    },
                ],
            }
            repo = _init_repo(root, manifest=manifest, extra_files={"client/api.py": "URL = 'https://a'\n"})
            sl = _make_slice(repo, slice_id="sl-bound-1")
            (repo / "client" / "api.py").write_text("URL = 'https://b'\n", encoding="utf-8")

            res = verify_mod.run_verify(repo, sl)
            self.assertEqual(res["status"], "OK", msg=res)
            self.assertTrue(res["verify"]["passed"])
            warnings = res["verify"]["boundary_warnings"]
            self.assertEqual(len(warnings), 1)
            self.assertEqual(warnings[0]["name"], "live-offline")
            self.assertEqual(warnings[0]["status"], "env_unavailable")
            self.assertEqual(warnings[0]["rc"], 75)
            self.assertIn("no creds", warnings[0]["detail"])
            by_name = {r["name"]: r for r in res["verify"]["results"]}
            self.assertEqual(by_name["live-ok"]["status"], "passed")
            self.assertEqual(by_name["live-offline"]["status"], "env_unavailable")
            self.assertNotIn("unrelated-boundary", by_name)

            # on_env_unavailable == "fail" MUST fail on exit 75
            manifest_strict = {
                "schema": 1,
                "gate": [{"name": "ok", "cmd": "true"}],
                "boundaries": [
                    {
                        "name": "must-run",
                        "cmd": f"{sys.executable} -c \"import sys; sys.exit(75)\"",
                        "covers": ["client/**"],
                        "on_env_unavailable": "fail",
                    },
                ],
            }
            repo2 = _init_repo(root / "strict_b", manifest=manifest_strict, extra_files={"client/api.py": "X=1\n"})
            (repo2 / "client" / "api.py").write_text("X=2\n", encoding="utf-8")
            res2 = verify_mod.run_verify(repo2, _make_slice(repo2, slice_id="sl-bound-2"))
            self.assertEqual(res2["status"], "FAIL", msg=res2)
            self.assertEqual(res2["failed_stage"], "boundary:must-run")

            # Exit code 1 (actual contract drift) MUST fail even when on_env_unavailable == "warn_unverified"
            manifest_drift = {
                "schema": 1,
                "gate": [{"name": "ok", "cmd": "true"}],
                "boundaries": [
                    {
                        "name": "drift-check",
                        "cmd": f"{sys.executable} -c \"import sys; sys.stderr.write('scheme mismatch'); sys.exit(1)\"",
                        "covers": ["client/**"],
                        "on_env_unavailable": "warn_unverified",
                    },
                ],
            }
            repo3 = _init_repo(root / "drift_b", manifest=manifest_drift, extra_files={"client/api.py": "X=1\n"})
            (repo3 / "client" / "api.py").write_text("X=2\n", encoding="utf-8")
            res3 = verify_mod.run_verify(repo3, _make_slice(repo3, slice_id="sl-bound-3"))
            self.assertEqual(res3["status"], "FAIL", msg=res3)
            self.assertEqual(res3["failed_stage"], "boundary:drift-check")

    def test_spike_profile_skips_code_gates_and_runs_explicit_accept(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v6-spike-") as td:
            manifest = {
                "schema": 1,
                "gate": [{"name": "broken-code-gate", "cmd": "exit 1"}],
            }
            repo = _init_repo(Path(td), manifest=manifest)
            sl = _make_slice(
                repo,
                slice_id="sl-spike-1",
                profile="spike",
                acceptance=[
                    {"id": "A1", "kind": "pass", "cmd": "true"},
                    {"id": "A2", "kind": "show", "cmd": f"{sys.executable} -c \"print('plan-doc-ok')\""},
                ],
            )
            (repo / "PLAN.md").write_text("# Spike plan\n", encoding="utf-8")
            res = verify_mod.run_verify(repo, sl)
            self.assertEqual(res["status"], "OK", msg=res)
            self.assertEqual(res["effective_profile"], "spike")
            self.assertEqual([r["kind"] for r in res["verify"]["results"]], ["pass"])
            self.assertIn("plan-doc-ok", res["verify"]["specimens"][0]["output"])

    def test_worktree_lock_zombie_diagnostics(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v6-lock-") as td:
            repo = _init_repo(Path(td))
            lock_helper = "\n".join([
                "import sys, time",
                f"sys.path.insert(0, {str(SCRIPTS_DIR)!r})",
                "from pathlib import Path",
                "from devloop import store",
                f"repo = Path({str(repo)!r})",
                "with store.WorktreeLock(repo):",
                "    print('LOCKED', flush=True)",
                "    time.sleep(10)",
            ])
            child = subprocess.Popen(
                [sys.executable, "-c", lock_helper],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                assert child.stdout is not None
                line = child.stdout.readline().strip()
                err_out = child.stderr.read() if line != "LOCKED" and child.stderr is not None else ""
                self.assertEqual(line, "LOCKED", msg=err_out)

                # Live holder reports PID and holder_alive=True
                with self.assertRaises(store.StoreError) as cm:
                    with store.WorktreeLock(repo):
                        pass
                self.assertEqual(cm.exception.code, "WORKTREE_LOCKED")
                self.assertIn(f"pid={child.pid}", cm.exception.message)
                self.assertEqual(cm.exception.detail.get("holder_pid"), child.pid)
                self.assertTrue(cm.exception.detail.get("holder_alive"))

                # Simulate dead recorded PID while fd is still locked -> detects dead holder cleanly
                meta_path = store.worktree_state_dir(repo) / "wt.flock.meta"
                store.atomic_json(meta_path, {"pid": 99999999, "acquired_at": "2026-01-01T00:00:00+00:00"})
                with self.assertRaises(store.StoreError) as cm2:
                    with store.WorktreeLock(repo):
                        pass
                self.assertEqual(cm2.exception.code, "WORKTREE_LOCKED")
                self.assertIn("99999999", cm2.exception.message)
                self.assertFalse(cm2.exception.detail.get("holder_alive"))
            finally:
                child.terminate()
                child.wait(timeout=5)
                if child.stdout is not None:
                    child.stdout.close()
                if child.stderr is not None:
                    child.stderr.close()

            # Stale meta left after crash is detected by inspect_worktree_lock and refreshed on acquire
            meta_path = store.worktree_state_dir(repo) / "wt.flock.meta"
            store.atomic_json(meta_path, {"pid": 99999999, "acquired_at": "2026-01-01T00:00:00+00:00"})
            diag = store.inspect_worktree_lock(repo)
            self.assertTrue(diag["stale_meta"])
            self.assertFalse(diag["holder_alive"])

            with store.WorktreeLock(repo):
                live_diag = store.inspect_worktree_lock(repo)
                self.assertEqual(live_diag["holder_pid"], os.getpid())
                self.assertTrue(live_diag["holder_alive"])
                self.assertFalse(live_diag["stale_meta"])
            # Meta cleanly removed on release
            self.assertFalse(meta_path.exists())

    def test_mutated_tree_does_not_persist_merkle_cache(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v6-mut-") as td:
            manifest = {
                "schema": 1,
                "gate": [
                    {
                        "name": "dirty-covered",
                        "cmd": f"{sys.executable} -c \"open('untracked_junk.txt', 'w').write('x')\"",
                        "covers": ["app.py"],
                    },
                ],
            }
            repo = _init_repo(Path(td), manifest=manifest)
            sl = _make_slice(repo, slice_id="sl-mut-1")
            res = verify_mod.run_verify(repo, sl)
            self.assertEqual(res["status"], "FAIL", msg=res)
            self.assertEqual(res["reason"], "VERIFY_MUTATED_TREE")
            # Cache dir must remain empty (tainted run never cached)
            cache_dir = store.check_cache_dir(repo)
            cached_files = list(cache_dir.glob("*.json")) if cache_dir.is_dir() else []
            self.assertEqual(cached_files, [])


if __name__ == "__main__":
    unittest.main()
