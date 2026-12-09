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
REPO_ROOT = SCRIPTS_DIR.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from devloop import dag, store, worktree
import lessons_hook

HOOK_SCRIPT = SCRIPTS_DIR / "lessons_hook.py"


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_git_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.name", "Test Author")
    _git(root, "config", "user.email", "test@example.com")
    (root / ".gitignore").write_text("node_modules/\nfrontend/node_modules/\n.venv/\nvenv/\n", encoding="utf-8")
    (root / "README.md").write_text("# Demo\n", encoding="utf-8")
    (root / "a.py").write_text("VALUE = 1\n", encoding="utf-8")
    (root / "b.py").write_text("OTHER = 1\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "initial")
    return root.resolve()


class TestWorktreePool(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="v6-wt-")
        self.tmp = Path(self._tmp.name).resolve()
        self.repo = _init_git_repo(self.tmp / "repo")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_provision_and_cleanup_default_and_custom_root(self) -> None:
        wt1 = worktree.provision_worktree(self.repo, "Slice One", clone_deps=False)
        wt2 = worktree.provision_worktree(self.repo, "Slice Two", worktree_root=self.tmp / "custom-wts", clone_deps=False)

        p1 = Path(wt1["path"])
        p2 = Path(wt2["path"])
        self.assertTrue(p1.is_dir())
        self.assertTrue(p2.is_dir())
        self.assertNotEqual(p1, p2)
        self.assertTrue(wt1["branch"].startswith("feat/dl-slice-one-"))
        self.assertTrue(wt2["branch"].startswith("feat/dl-slice-two-"))
        self.assertEqual(p2.parent, (self.tmp / "custom-wts").resolve())

        # Off-tree metadata leaves zero untracked dirt in both worktrees.
        self.assertEqual(_git(p1, "status", "--porcelain"), "")
        self.assertEqual(_git(p2, "status", "--porcelain"), "")
        meta = json.loads(Path(wt1["meta_path"]).read_text(encoding="utf-8"))
        self.assertEqual(meta["creator_pid"], os.getpid())
        self.assertEqual(meta["branch"], wt1["branch"])
        self.assertEqual(meta["base_sha"], _git(self.repo, "rev-parse", "HEAD"))
        self.assertTrue(meta["created_at"])

        # Refuses to remove main worktree.
        with self.assertRaises(store.StoreError) as ctx:
            worktree.cleanup_worktree(self.repo, self.repo)
        self.assertEqual(ctx.exception.code, "CANNOT_REMOVE_MAIN_WORKTREE")

        # Cleanup removes directory and optionally deletes branch.
        c1 = worktree.cleanup_worktree(self.repo, p1, delete_branch=True)
        self.assertTrue(c1["removed"])
        self.assertTrue(c1["branch_deleted"])
        self.assertFalse(p1.exists())
        branches = _git(self.repo, "branch", "--list", wt1["branch"])
        self.assertEqual(branches, "")

        c2 = worktree.cleanup_worktree(self.repo, p2, delete_branch=False)
        self.assertTrue(c2["removed"])
        self.assertFalse(c2["branch_deleted"])
        self.assertIn(wt2["branch"], _git(self.repo, "branch", "--list", wt2["branch"]))

    def test_cow_dep_cloning_lockfile_mismatch_and_symlink_fallback(self) -> None:
        # Commit lockfiles and frontend directory so worktree checkouts contain them.
        (self.repo / "package-lock.json").write_text('{"lockfileVersion": 3, "v": 1}\n', encoding="utf-8")
        (self.repo / "pyproject.toml").write_text('[project]\nname = "demo"\n', encoding="utf-8")
        (self.repo / "frontend").mkdir()
        (self.repo / "frontend" / "package-lock.json").write_text('{"lockfileVersion": 3, "ui": 1}\n', encoding="utf-8")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-m", "add lockfiles")

        # Create untracked heavy dependency directories in repo root.
        (self.repo / "node_modules" / "pkg").mkdir(parents=True)
        (self.repo / "node_modules" / "pkg" / "index.js").write_text("module.exports = 1;\n", encoding="utf-8")
        (self.repo / "frontend" / "node_modules" / "ui").mkdir(parents=True)
        (self.repo / "frontend" / "node_modules" / "ui" / "index.js").write_text("export const x = 1;\n", encoding="utf-8")
        (self.repo / ".venv").mkdir()
        (self.repo / ".venv" / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")

        # 1. Matching lockfiles -> CoW clone on APFS (or symlink fallback on non-CoW FS).
        wt_cow = worktree.provision_worktree(self.repo, "deps-cow", clone_deps=True)
        wt_cow_path = Path(wt_cow["path"])
        cloned_map = {d["path"]: d for d in wt_cow["cloned_deps"]}
        self.assertIn("node_modules", cloned_map)
        self.assertIn("frontend/node_modules", cloned_map)
        self.assertIn(".venv", cloned_map)
        self.assertTrue((wt_cow_path / "node_modules" / "pkg" / "index.js").is_file())
        self.assertTrue((wt_cow_path / "frontend" / "node_modules" / "ui" / "index.js").is_file())
        self.assertTrue((wt_cow_path / ".venv" / "pyvenv.cfg").is_file())
        if sys.platform == "darwin" and cloned_map["node_modules"]["strategy"] == "cow":
            # Mutating CoW copy in worktree must not alter main repo's node_modules.
            (wt_cow_path / "node_modules" / "pkg" / "index.js").write_text("module.exports = 2;\n", encoding="utf-8")
            self.assertEqual(
                (self.repo / "node_modules" / "pkg" / "index.js").read_text(encoding="utf-8"),
                "module.exports = 1;\n",
            )

        # 2. Simulated CoW failure with matching lockfiles -> clean fallback to symlink.
        wt_sym = worktree.provision_worktree(
            self.repo,
            "deps-sym",
            clone_deps=True,
            cow_clone_fn=lambda _s, _d: (False, "ENOTSUP"),
        )
        wt_sym_path = Path(wt_sym["path"])
        sym_map = {d["path"]: d for d in wt_sym["cloned_deps"]}
        self.assertEqual(sym_map["node_modules"]["strategy"], "symlink_readonly")
        self.assertTrue((wt_sym_path / "node_modules").is_symlink())
        self.assertEqual((wt_sym_path / "node_modules").resolve(), (self.repo / "node_modules").resolve())

        # Removing a symlink-fallback worktree must NEVER delete the original repo's node_modules!
        worktree.cleanup_worktree(self.repo, wt_sym_path, delete_branch=True)
        self.assertTrue((self.repo / "node_modules" / "pkg" / "index.js").is_file())

        # 3. Mismatched root package-lock.json -> root node_modules MUST be skipped (neither CoW nor symlink).
        (self.repo / "package-lock.json").write_text('{"lockfileVersion": 3, "v": 2}\n', encoding="utf-8")
        wt_mis = worktree.provision_worktree(
            self.repo,
            "deps-mismatch",
            clone_deps=True,
            cow_clone_fn=lambda _s, _d: (False, "ENOTSUP"),
        )
        wt_mis_path = Path(wt_mis["path"])
        self.assertFalse((wt_mis_path / "node_modules").exists())
        self.assertFalse((wt_mis_path / "node_modules").is_symlink())
        skipped_map = {d["path"]: d["reason"] for d in wt_mis["skipped_deps"]}
        self.assertIn("lockfile_mismatch:package-lock.json", skipped_map.get("node_modules", ""))
        # Unchanged frontend/node_modules and .venv still hydrate cleanly.
        self.assertTrue((wt_mis_path / "frontend" / "node_modules").is_symlink())
        self.assertTrue((wt_mis_path / ".venv").is_symlink())

        # 4. CoW failure without ANY lockfile -> refuses unsafe symlink fallback.
        (self.repo / "web").mkdir()
        (self.repo / "web" / "README.md").write_text("web\n", encoding="utf-8")
        _git(self.repo, "add", "web/README.md")
        _git(self.repo, "commit", "-m", "add web without lockfile")
        (self.repo / "web" / "node_modules" / "x").mkdir(parents=True)
        (self.repo / "web" / "node_modules" / "x" / "a.js").write_text("1\n", encoding="utf-8")
        wt_nolock = worktree.provision_worktree(
            self.repo,
            "deps-nolock",
            clone_deps=True,
            cow_clone_fn=lambda _s, _d: (False, "ENOTSUP"),
        )
        wt_nolock_path = Path(wt_nolock["path"])
        self.assertFalse((wt_nolock_path / "web" / "node_modules").exists())
        self.assertFalse((wt_nolock_path / "web" / "node_modules").is_symlink())
        skip_nl = {d["path"]: d["reason"] for d in wt_nolock["skipped_deps"]}
        self.assertIn("cow_failed_without_lockfile", skip_nl.get("web/node_modules", ""))

    def test_prune_stale_worktrees_preserves_dirty_and_prunes_closed_or_dead(self) -> None:
        wt_active = worktree.provision_worktree(self.repo, "active", clone_deps=False)
        wt_active_cli = worktree.provision_worktree(self.repo, "active-cli", clone_deps=False)
        wt_done = worktree.provision_worktree(self.repo, "done-slice", clone_deps=False)
        wt_archived = worktree.provision_worktree(self.repo, "archived-abort", clone_deps=False)
        wt_dead_clean = worktree.provision_worktree(self.repo, "dead-clean", clone_deps=False)
        wt_dead_dirty = worktree.provision_worktree(self.repo, "dead-dirty", clone_deps=False)
        wt_old_idle = worktree.provision_worktree(self.repo, "old-idle", clone_deps=False)
        wt_abandoned_active = worktree.provision_worktree(self.repo, "abandoned-active", clone_deps=False)

        # Manual non-devloop worktree must never be touched.
        manual_wt = self.tmp / "manual-wt"
        _git(self.repo, "worktree", "add", "-b", "manual/keep", str(manual_wt), "HEAD")

        # Mark wt_active as active INIT slice with live PID.
        store.save_slice_state(Path(wt_active["path"]), {"slice_id": "sl-active", "phase": "INIT", "branch": wt_active["branch"]})

        # Mark wt_active_cli as fresh active INIT slice whose short-lived CLI creator PID already exited.
        store.save_slice_state(Path(wt_active_cli["path"]), {"slice_id": "sl-cli", "phase": "INIT", "branch": wt_active_cli["branch"]})
        cli_mpath = Path(wt_active_cli["meta_path"])
        cli_meta = json.loads(cli_mpath.read_text(encoding="utf-8"))
        cli_meta["creator_pid"] = 99999999
        store.atomic_json(cli_mpath, cli_meta)

        # Mark wt_abandoned_active as >24h old active slice with dead creator PID (abandoned).
        store.save_slice_state(Path(wt_abandoned_active["path"]), {"slice_id": "sl-aband", "phase": "INIT", "branch": wt_abandoned_active["branch"]})
        ab_mpath = Path(wt_abandoned_active["meta_path"])
        ab_meta = json.loads(ab_mpath.read_text(encoding="utf-8"))
        ab_meta["creator_pid"] = 99999999
        ab_meta["created_epoch"] = time.time() - (48 * 3600)
        store.atomic_json(ab_mpath, ab_meta)

        # Mark wt_done with active-file phase DONE.
        store.save_slice_state(Path(wt_done["path"]), {"slice_id": "sl-done", "phase": "DONE", "branch": wt_done["branch"]})

        # Archive wt_archived slice as ABORTED (simulating `loop.py finish --abort`).
        store.archive_slice_state(
            Path(wt_archived["path"]),
            {"slice_id": "sl-arch", "phase": "ABORTED", "branch": wt_archived["branch"], "updated_at": store.utc_now_iso()},
        )

        # Mark dead PIDs on wt_dead_clean (aged past grace period) and wt_dead_dirty.
        for rec in (wt_dead_clean, wt_dead_dirty):
            mpath = Path(rec["meta_path"])
            meta = json.loads(mpath.read_text(encoding="utf-8"))
            meta["creator_pid"] = 99999999
            meta["created_epoch"] = time.time() - 600
            store.atomic_json(mpath, meta)

        # Freshly provisioned worktree with exited CLI creator PID MUST NOT be pruned within grace period!
        wt_fresh_cli = worktree.provision_worktree(self.repo, "fresh-cli", clone_deps=False)
        fresh_mpath = Path(wt_fresh_cli["meta_path"])
        fresh_meta = json.loads(fresh_mpath.read_text(encoding="utf-8"))
        fresh_meta["creator_pid"] = 99999999
        store.atomic_json(fresh_mpath, fresh_meta)

        # Make wt_dead_dirty dirty with an uncommitted file!
        (Path(wt_dead_dirty["path"]) / "uncommitted.txt").write_text("do not lose me\n", encoding="utf-8")

        # Age wt_old_idle past 24h with live PID and no active slice.
        old_mpath = Path(wt_old_idle["meta_path"])
        old_meta = json.loads(old_mpath.read_text(encoding="utf-8"))
        old_meta["created_epoch"] = time.time() - (48 * 3600)
        store.atomic_json(old_mpath, old_meta)

        pruned = worktree.prune_stale_worktrees(self.repo, max_age_hours=24.0)
        pruned_set = set(pruned)

        self.assertIn(wt_done["path"], pruned_set)
        self.assertIn(wt_archived["path"], pruned_set)
        self.assertIn(wt_dead_clean["path"], pruned_set)
        self.assertIn(wt_old_idle["path"], pruned_set)
        self.assertIn(wt_abandoned_active["path"], pruned_set)

        self.assertNotIn(wt_active["path"], pruned_set)
        self.assertNotIn(wt_active_cli["path"], pruned_set)
        self.assertNotIn(wt_fresh_cli["path"], pruned_set)
        self.assertNotIn(wt_dead_dirty["path"], pruned_set)
        self.assertNotIn(str(manual_wt.resolve()), pruned_set)

        # Verify dirty worktree and fresh active slices remain completely intact!
        self.assertTrue((Path(wt_dead_dirty["path"]) / "uncommitted.txt").is_file())
        self.assertTrue(Path(wt_active["path"]).is_dir())
        self.assertTrue(Path(wt_active_cli["path"]).is_dir())
        self.assertTrue(Path(wt_fresh_cli["path"]).is_dir())
        self.assertTrue(manual_wt.is_dir())

        # Branches of pruned DONE slices remain intact in git refs for merging.
        self.assertIn(wt_done["branch"], _git(self.repo, "branch", "--list", wt_done["branch"]))

    def test_preflight_merge_branches_clean_conflict_and_fallback(self) -> None:
        base_head = _git(self.repo, "rev-parse", "HEAD")

        # Create 3 feature branches via isolated worktrees.
        wta = worktree.provision_worktree(self.repo, "feat-a", clone_deps=False)
        (Path(wta["path"]) / "a.py").write_text("VALUE = 2\n", encoding="utf-8")
        _git(Path(wta["path"]), "add", "a.py")
        _git(Path(wta["path"]), "commit", "-m", "a change")

        wtb = worktree.provision_worktree(self.repo, "feat-b", clone_deps=False)
        (Path(wtb["path"]) / "b.py").write_text("OTHER = 2\n", encoding="utf-8")
        _git(Path(wtb["path"]), "add", "b.py")
        _git(Path(wtb["path"]), "commit", "-m", "b change")

        wtc = worktree.provision_worktree(self.repo, "feat-c", clone_deps=False)
        (Path(wtc["path"]) / "a.py").write_text("VALUE = 999\n", encoding="utf-8")
        _git(Path(wtc["path"]), "add", "a.py")
        _git(Path(wtc["path"]), "commit", "-m", "conflicting a change")

        # 1. Clean cumulative merge via merge-tree --write-tree.
        ok_res = worktree.preflight_merge_branches(self.repo, [wta["branch"], wtb["branch"]], base_ref="main")
        self.assertTrue(ok_res["ok"], msg=ok_res)
        self.assertEqual(ok_res["method"], "merge-tree")
        self.assertEqual(ok_res["conflicts"], [])
        self.assertTrue(ok_res["merged_tree"])

        # 2. Conflicting cumulative merge via merge-tree --write-tree.
        bad_res = worktree.preflight_merge_branches(self.repo, [wta["branch"], wtc["branch"]], base_ref="main")
        self.assertFalse(bad_res["ok"])
        self.assertEqual(bad_res["method"], "merge-tree")
        self.assertEqual(len(bad_res["conflicts"]), 1)
        self.assertEqual(bad_res["conflicts"][0]["branch"], wtc["branch"])
        self.assertIn("a.py", bad_res["conflicts"][0]["files"])

        # 3. Clean & conflicting fallback mode for older git.
        fb_ok = worktree.preflight_merge_branches(
            self.repo, [wta["branch"], wtb["branch"]], base_ref="main", force_fallback=True
        )
        self.assertTrue(fb_ok["ok"], msg=fb_ok)
        self.assertEqual(fb_ok["method"], "temp-worktree")
        self.assertEqual(fb_ok["merged_tree"], ok_res["merged_tree"])

        fb_bad = worktree.preflight_merge_branches(
            self.repo, [wta["branch"], wtc["branch"]], base_ref="main", force_fallback=True
        )
        self.assertFalse(fb_bad["ok"])
        self.assertEqual(fb_bad["method"], "temp-worktree")
        self.assertIn("a.py", fb_bad["conflicts"][0]["files"])

        # Main branch HEAD and working tree were never modified!
        self.assertEqual(_git(self.repo, "rev-parse", "HEAD"), base_head)
        self.assertEqual(_git(self.repo, "status", "--porcelain"), "")
        self.assertEqual((self.repo / "a.py").read_text(encoding="utf-8"), "VALUE = 1\n")


class TestDagPlannerAndState(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="v6-dag-")
        self.tmp = Path(self._tmp.name).resolve()
        self.repo = _init_git_repo(self.tmp / "repo")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_validate_dag_cycle_unknown_deps_and_overlapping_concurrent_owns(self) -> None:
        # 1. Valid parallel + transitive sequential shared write-set.
        valid_slices = [
            {"id": "s1", "goal": "Core policy", "owns": ["scripts/devloop/policy.py"], "depends_on": []},
            {"id": "s2", "goal": "Core docs", "owns": ["docs/*.md"], "depends_on": [], "profile": "spike"},
            {"id": "s3", "goal": "Wire loop", "owns": ["scripts/loop.py"], "depends_on": ["s1"]},
            # Transitively depends on s1 via s3, so sharing policy.py is ordered and legal!
            {"id": "s4", "goal": "Final polish", "owns": ["scripts/devloop/policy.py", "README.md"], "depends_on": ["s3", "s2"]},
        ]
        ok, errs = dag.validate_dag(valid_slices)
        self.assertTrue(ok, msg=errs)
        self.assertEqual(errs, [])

        # 2. Cycle detection (A -> B -> C -> A).
        cyclic = [
            {"id": "a", "goal": "g", "owns": ["a.py"], "depends_on": ["c"]},
            {"id": "b", "goal": "g", "owns": ["b.py"], "depends_on": ["a"]},
            {"id": "c", "goal": "g", "owns": ["c.py"], "depends_on": ["b"]},
        ]
        ok, errs = dag.validate_dag(cyclic)
        self.assertFalse(ok)
        self.assertTrue(any("cycle" in e.lower() for e in errs), msg=errs)

        # 3. Unknown depends_on & self-dependency.
        bad_deps = [
            {"id": "a", "goal": "g", "owns": ["a.py"], "depends_on": ["missing", "a"]},
        ]
        ok, errs = dag.validate_dag(bad_deps)
        self.assertFalse(ok)
        self.assertTrue(any("unknown depends_on" in e for e in errs), msg=errs)
        self.assertTrue(any("self-dependency" in e for e in errs), msg=errs)

        # 4. Concurrent overlapping owns: exact, glob-vs-file, glob-vs-glob, recursive glob, dir-vs-file.
        overlap_pairs = [
            (["scripts/a.py"], ["scripts/a.py"]),
            (["scripts/devloop/*.py"], ["scripts/devloop/dag.py"]),
            (["scripts/devloop/*.py"], ["scripts/devloop/test_*.py"]),
            (["scripts/**"], ["scripts/devloop/worktree.py"]),
            (["scripts/devloop"], ["scripts/devloop/dag.py"]),
            (["scripts/devloop/"], ["scripts/devloop/dag.py"]),
        ]
        for owns_a, owns_b in overlap_pairs:
            ok, errs = dag.validate_dag([
                {"id": "x", "goal": "g1", "owns": owns_a, "depends_on": []},
                {"id": "y", "goal": "g2", "owns": owns_b, "depends_on": []},
            ])
            self.assertFalse(ok, msg=f"Expected overlap for {owns_a} vs {owns_b}")
            self.assertTrue(any("overlapping owns" in e for e in errs), msg=errs)

        # 5. Disjoint globs must NOT false-positive.
        disjoint_pairs = [
            (["scripts/devloop/*.py"], ["scripts/devloop/*.md"]),
            (["scripts/*"], ["scripts/devloop/dag.py"]),
            (["src/a/*.ts"], ["src/b/*.ts"]),
            (["scripts/devloop"], ["scripts/devloop.py"]),
        ]
        for owns_a, owns_b in disjoint_pairs:
            ok, errs = dag.validate_dag([
                {"id": "x", "goal": "g1", "owns": owns_a, "depends_on": []},
                {"id": "y", "goal": "g2", "owns": owns_b, "depends_on": []},
            ])
            self.assertTrue(ok, msg=f"Unexpected overlap for {owns_a} vs {owns_b}: {errs}")

    def test_validate_dag_anti_monolith_budgets(self) -> None:
        too_many_est = [
            {"id": "mono", "goal": "Huge rewrite", "owns": ["src/**"], "depends_on": [], "estimated_files": 22},
        ]
        ok, errs = dag.validate_dag(too_many_est, max_files_per_slice=15)
        self.assertFalse(ok)
        self.assertTrue(any("estimated_files=22" in e for e in errs), msg=errs)

        too_many_owns = [
            {"id": "mono2", "goal": "Many files", "owns": [f"src/f{i}.py" for i in range(16)], "depends_on": []},
        ]
        ok, errs = dag.validate_dag(too_many_owns, max_files_per_slice=15)
        self.assertFalse(ok)
        self.assertTrue(any("owns count=16" in e for e in errs), msg=errs)

        too_large_diff = [
            {"id": "bigdiff", "goal": "Big diff", "owns": ["src/a.py"], "depends_on": [], "estimated_diff_kb": 45},
        ]
        ok, errs = dag.validate_dag(too_large_diff, max_diff_kb=30)
        self.assertFalse(ok)
        self.assertTrue(any("estimated_diff_kb=45" in e for e in errs), msg=errs)

    def test_plan_waves_and_emit_swarm_briefs(self) -> None:
        (self.repo / ".devloop").mkdir()
        (self.repo / ".devloop" / "manifest.json").write_text(
            json.dumps({
                "schema": 1,
                "gate": [
                    {"name": "compile", "cmd": "/usr/bin/python3 -m compileall -f -q scripts"},
                    {"name": "unit", "cmd": "python3 -m unittest discover -s scripts -q"},
                ],
                "protect": ["roles.json", "scripts/devloop/state.py"],
                "suppressions": {"allow": []},
            }),
            encoding="utf-8",
        )

        # Intentionally scrambled input order -> waves must still be deterministic.
        slices = [
            {"id": "integrator", "goal": "Wire CLI", "owns": ["scripts/loop.py"], "depends_on": ["worker-a", "worker-b"], "accept": ["pass: python3 -m unittest"]},
            {"id": "worker-b", "goal": "Build B", "owns": ["scripts/devloop/dag.py"], "depends_on": [], "profile": "standard"},
            {"id": "worker-a", "goal": "Build A", "owns": ["scripts/devloop/worktree.py", "scripts/devloop/state.py"], "depends_on": [], "accept": ["pass: echo ok"]},
        ]
        waves = dag.plan_waves(slices)
        self.assertEqual([[s["id"] for s in w] for w in waves], [["worker-a", "worker-b"], ["integrator"]])

        briefs = dag.emit_swarm_briefs({"id": "v6-upgrade", "slices": slices}, self.repo)
        self.assertEqual([b["slice_id"] for b in briefs], ["worker-a", "worker-b", "integrator"])
        by_id = {b["slice_id"]: b for b in briefs}

        # worker-a owns state.py, so state.py must NOT appear in its do_not_touch, while roles.json & sibling owns DO.
        self.assertIn("scripts/devloop/dag.py", by_id["worker-a"]["do_not_touch"])
        self.assertIn("scripts/loop.py", by_id["worker-a"]["do_not_touch"])
        self.assertIn("roles.json", by_id["worker-a"]["do_not_touch"])
        self.assertNotIn("scripts/devloop/state.py", by_id["worker-a"]["do_not_touch"])
        self.assertEqual(len(by_id["worker-a"]["gates"]), 2)
        self.assertIn("@worker-a", by_id["worker-a"]["brief"])
        self.assertIn("Do NOT touch:", by_id["worker-a"]["brief"])
        self.assertIn("pass: echo ok", by_id["worker-a"]["brief"])

        # Integrator wave is 1 and depends_on worker-a, worker-b.
        self.assertEqual(by_id["integrator"]["wave"], 1)
        self.assertEqual(by_id["integrator"]["depends_on"], ["worker-a", "worker-b"])

        # plan_waves raises ValueError on cycle.
        with self.assertRaises(ValueError):
            dag.plan_waves([
                {"id": "a", "goal": "g", "owns": ["a.py"], "depends_on": ["b"]},
                {"id": "b", "goal": "g", "owns": ["b.py"], "depends_on": ["a"]},
            ])

    def test_dag_state_persistence_across_worktrees(self) -> None:
        spec = {
            "id": "campaign-01",
            "title": "Parallel v6 campaign",
            "slices": [
                {"id": "s1", "goal": "First", "owns": ["a.py"], "depends_on": []},
                {"id": "s2", "goal": "Second", "owns": ["b.py"], "depends_on": ["s1"]},
            ],
        }
        init = dag.init_dag_state(self.repo, spec)
        self.assertEqual(init["status"], "PENDING")
        self.assertEqual(init["ready_slices"], ["s1"])
        # Off-tree storage: repo working tree stays clean.
        self.assertEqual(_git(self.repo, "status", "--porcelain"), "")
        self.assertTrue(dag.dag_state_path(self.repo, "campaign-01").is_file())

        # Provision a linked worktree and update DAG state from inside that worktree!
        wt = worktree.provision_worktree(self.repo, "s1", clone_deps=False)
        wt_path = Path(wt["path"])
        st1 = dag.update_slice_status(wt_path, "campaign-01", "s1", "RUNNING", branch=wt["branch"], worktree=wt["path"])
        self.assertEqual(st1["status"], "RUNNING")
        self.assertEqual(st1["ready_slices"], [])

        # Visible from main repo too.
        loaded = dag.load_dag_state(self.repo, "campaign-01")
        self.assertIsNotNone(loaded)
        assert loaded is not None
        self.assertEqual(loaded["slice_status"]["s1"]["branch"], wt["branch"])

        # Finishing s1 unlocks s2 in ready_slices.
        st2 = dag.update_slice_status(wt_path, "campaign-01", "s1", "DONE", commit_sha="abc1234")
        self.assertEqual(st2["status"], "RUNNING")
        self.assertEqual(st2["ready_slices"], ["s2"])

        # Finishing s2 completes the DAG.
        st3 = dag.update_slice_status(self.repo, "campaign-01", "s2", "DONE", commit_sha="def5678")
        self.assertEqual(st3["status"], "DONE")
        self.assertEqual(st3["ready_slices"], [])

    def test_module_cli_entrypoints_for_worktree_and_dag(self) -> None:
        env = {**os.environ, "PYTHONPATH": str(SCRIPTS_DIR)}
        spec_file = self.tmp / "dag.json"
        spec_file.write_text(
            json.dumps({
                "id": "cli-dag",
                "slices": [
                    {"id": "s1", "goal": "Part 1", "owns": ["a.py"], "depends_on": []},
                    {"id": "s2", "goal": "Part 2", "owns": ["b.py"], "depends_on": ["s1"]},
                ],
            }),
            encoding="utf-8",
        )
        val = subprocess.run(
            [sys.executable, "-m", "devloop.dag", "--repo", str(self.repo), "validate", str(spec_file)],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertTrue(json.loads(val.stdout)["ok"])

        prov = subprocess.run(
            [sys.executable, "-m", "devloop.worktree", "--repo", str(self.repo), "provision", "cli-wt", "--no-clone-deps"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        wt_info = json.loads(prov.stdout)
        self.assertEqual(wt_info["status"], "OK")
        listed = subprocess.run(
            [sys.executable, "-m", "devloop.worktree", "--repo", str(self.repo), "list"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(len(json.loads(listed.stdout)["worktrees"]), 1)
        subprocess.run(
            [sys.executable, "-m", "devloop.worktree", "--repo", str(self.repo), "cleanup", wt_info["path"], "--delete-branch"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )


class TestLessonsDigestClosedLoop(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="v6-lessons-")
        self.tmp = Path(self._tmp.name).resolve()
        self.repo = _init_git_repo(self.tmp / "repo")
        self.other_repo = _init_git_repo(self.tmp / "other-repo")
        self.inbox = self.tmp / "lessons.inbox.jsonl"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write_jsonl(self, path: Path, rows: list[dict[str, object]]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
            encoding="utf-8",
        )

    def test_digest_lessons_groups_inbox_signals_and_emits_promotion_proposals(self) -> None:
        inbox_rows: list[dict[str, object]] = [
            # 2x durable_marker -> lint_rule
            {
                "ts": "2026-12-08T10:00:00Z",
                "harness": "agy",
                "repo": str(self.repo),
                "conversation_id": "c1",
                "transcript_path": None,
                "signal": "durable_marker",
                "user_text": "Always run lint_repo and check Python 3.9 compatibility before commit",
                "turn_hint": 1,
            },
            {
                "ts": "2026-12-09T10:00:00Z",
                "harness": "claude_codex",
                "repo": str(self.repo),
                "conversation_id": "c2",
                "transcript_path": None,
                "signal": "durable_marker",
                "user_text": "Always run lint_repo and check Python 3.9 compatibility before committing",
                "turn_hint": 3,
            },
            # 2x repeated_tool_error on boundary http:// webhook schema -> boundary_probe
            {
                "ts": "2026-12-08T11:00:00Z",
                "harness": "agy",
                "repo": str(self.repo),
                "conversation_id": "c3",
                "transcript_path": None,
                "signal": "repeated_tool_error",
                "user_text": "Exit code 1\n2026-12-08T11:00:00Z payment webhook returned http:// QR url causing schema drift",
                "turn_hint": 2,
            },
            {
                "ts": "2026-12-09T11:00:00Z",
                "harness": "agy",
                "repo": str(self.repo),
                "conversation_id": "c4",
                "transcript_path": None,
                "signal": "repeated_tool_error",
                "user_text": "Exit code 1\n2026-12-09T11:05:00Z payment webhook returned http:// QR url causing schema drift",
                "turn_hint": 4,
            },
            # 2x repeated_tool_error on pytest -> manifest_verify
            {
                "ts": "2026-12-08T12:00:00Z",
                "harness": "agy",
                "repo": str(self.repo),
                "conversation_id": "c5",
                "transcript_path": None,
                "signal": "repeated_tool_error",
                "user_text": "Exit code 1\nAssertionError: pytest verify gate failed",
                "turn_hint": 1,
            },
            {
                "ts": "2026-12-09T12:00:00Z",
                "harness": "agy",
                "repo": str(self.repo),
                "conversation_id": "c6",
                "transcript_path": None,
                "signal": "repeated_tool_error",
                "user_text": "Exit code 1\nAssertionError: pytest verify gate failed",
                "turn_hint": 2,
            },
            # 2x user_canceled -> runbook_note
            {
                "ts": "2026-12-08T13:00:00Z",
                "harness": "agy",
                "repo": str(self.repo),
                "conversation_id": "c7",
                "transcript_path": None,
                "signal": "user_canceled",
                "user_text": "重构整个模块目录结构",
                "turn_hint": 2,
            },
            {
                "ts": "2026-12-09T13:00:00Z",
                "harness": "agy",
                "repo": str(self.repo),
                "conversation_id": "c8",
                "transcript_path": None,
                "signal": "user_canceled",
                "user_text": "重构整个模块目录结构",
                "turn_hint": 5,
            },
            # 1x singleton -> must NOT trigger a proposal (threshold = 2)
            {
                "ts": "2026-12-09T14:00:00Z",
                "harness": "agy",
                "repo": str(self.repo),
                "conversation_id": "c9",
                "transcript_path": None,
                "signal": "durable_marker",
                "user_text": "One-off remark that never repeated",
                "turn_hint": 1,
            },
            # 2x records from a DIFFERENT repo -> must be excluded when filtering by self.repo
            {
                "ts": "2026-12-09T15:00:00Z",
                "harness": "agy",
                "repo": str(self.other_repo),
                "conversation_id": "o1",
                "transcript_path": None,
                "signal": "durable_marker",
                "user_text": "Always use pnpm in other repo",
                "turn_hint": 1,
            },
            {
                "ts": "2026-12-09T15:05:00Z",
                "harness": "agy",
                "repo": str(self.other_repo),
                "conversation_id": "o2",
                "transcript_path": None,
                "signal": "durable_marker",
                "user_text": "Always use pnpm in other repo",
                "turn_hint": 2,
            },
        ]
        self._write_jsonl(self.inbox, inbox_rows)

        digest = lessons_hook.digest_lessons(self.inbox, self.repo)
        self.assertEqual(digest["totals"]["inbox_records"], 9)
        self.assertEqual(digest["totals"]["signal_groups"], 5)

        proposals = digest["proposals"]
        self.assertEqual(len(proposals), 4, msg=proposals)
        kinds = {p["kind"] for p in proposals}
        self.assertEqual(kinds, {"lint_rule", "boundary_probe", "manifest_verify", "runbook_note"})
        self.assertTrue(all(p["count"] >= 2 for p in proposals))
        self.assertEqual(len(digest["runbook"]["quirks"]), 4)

    def test_digest_lessons_auto_discovers_stats_jsonl_and_emits_telemetry_proposals(self) -> None:
        stats_path = store.stats_jsonl_path(self.repo)
        stats_rows: list[dict[str, object]] = [
            {"row": "reviewer", "slice_id": "sl-1", "family": "gemini", "model": "rev-a", "status": "IDLE_TIMEOUT", "elapsed_s": 155.0, "raised": 0, "fixed": 0},
            {"row": "reviewer", "slice_id": "sl-2", "family": "gemini", "model": "rev-a", "status": "TIMEOUT", "elapsed_s": 185.0, "raised": 0, "fixed": 0},
            {"row": "reviewer", "slice_id": "sl-1", "family": "claude", "model": "rev-b", "status": "OK", "elapsed_s": 140.0, "raised": 3, "fixed": 2},
            {"row": "reviewer", "slice_id": "sl-2", "family": "claude", "model": "rev-b", "status": "OK", "elapsed_s": 160.0, "raised": 2, "fixed": 2},
            {"row": "slice", "slice_id": "sl-1", "profile": "strict", "terminal_state": "DONE", "verify_runs": 4, "strict_waiver": True},
            {"row": "slice", "slice_id": "sl-2", "profile": "strict", "terminal_state": "DONE", "verify_runs": 5, "review_waived": True},
        ]
        self._write_jsonl(stats_path, stats_rows)
        self._write_jsonl(self.inbox, [])

        # stats_path omitted -> auto-discovers <git-common-dir>/dev-loop/stats.jsonl!
        digest = lessons_hook.digest_lessons(self.inbox, self.repo)
        self.assertEqual(digest["stats_path"], str(stats_path.resolve()))
        self.assertEqual(digest["totals"]["stats_rows"], 6)

        signals = {p["signal"]: p for p in digest["proposals"]}
        self.assertIn("failing_reviewer", signals)
        self.assertEqual(signals["failing_reviewer"]["kind"], "roles_tuning")
        self.assertIn("slow_reviewer", signals)
        self.assertEqual(signals["slow_reviewer"]["kind"], "roles_tuning")
        self.assertIn("repeated_verify_runs", signals)
        self.assertEqual(signals["repeated_verify_runs"]["kind"], "manifest_verify")
        self.assertIn("frequent_strict_waivers", signals)
        self.assertEqual(signals["frequent_strict_waivers"]["kind"], "roles_tuning")

    def test_digest_cli_mode_writes_runbook_and_auto_offtree_path(self) -> None:
        self._write_jsonl(self.inbox, [
            {
                "ts": "2026-12-09T09:00:00Z",
                "harness": "agy",
                "repo": str(self.repo),
                "conversation_id": "cli-1",
                "transcript_path": None,
                "signal": "durable_marker",
                "user_text": "记住修改脚本后先跑 lint_repo 检查",
                "turn_hint": 1,
            },
            {
                "ts": "2026-12-09T09:10:00Z",
                "harness": "agy",
                "repo": str(self.repo),
                "conversation_id": "cli-2",
                "transcript_path": None,
                "signal": "durable_marker",
                "user_text": "记住修改脚本后先跑 lint_repo 检查",
                "turn_hint": 2,
            },
        ])

        out_file = self.repo / ".devloop" / "runbook.json"
        res = subprocess.run(
            [
                sys.executable, "-S", str(HOOK_SCRIPT),
                "--digest",
                "--inbox", str(self.inbox),
                "--repo", str(self.repo),
                "--out", str(out_file),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        payload = json.loads(res.stdout)
        self.assertEqual(payload["totals"]["proposals"], 1)
        self.assertEqual(payload["proposals"][0]["kind"], "lint_rule")
        self.assertTrue(out_file.is_file())
        written = json.loads(out_file.read_text(encoding="utf-8"))
        self.assertEqual(len(written["quirks"]), 1)
        self.assertEqual(written["quirks"][0]["kind"], "lint_rule")

        # Also test `--out auto` writes off-tree `<git-common-dir>/dev-loop/v5/runbook.json`.
        res_auto = subprocess.run(
            [
                sys.executable, "-S", str(HOOK_SCRIPT),
                "--digest",
                "--inbox", str(self.inbox),
                "--repo", str(self.repo),
                "--out", "auto",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        auto_payload = json.loads(res_auto.stdout)
        expected_auto = (store.shared_v5_dir(self.repo) / "runbook.json").resolve()
        self.assertEqual(Path(auto_payload["runbook_path"]).resolve(), expected_auto)
        self.assertTrue(expected_auto.is_file())


if __name__ == "__main__":
    unittest.main()
