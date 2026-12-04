#!/usr/bin/env python3
"""Unit and CLI tests for scripts/verify_report.py."""

from __future__ import annotations

import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

verify_report = importlib.import_module("verify_report")
VERIFY_SCRIPT = SCRIPTS_DIR / "verify_report.py"


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        text=True,
        capture_output=True,
        check=True,
    )
    return res.stdout.strip()


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "src" / "pages").mkdir(parents=True)
    (repo / "src" / "pages" / "Dashboard.tsx").write_text("export const Dashboard = () => null;\n", encoding="utf-8")
    (repo / "src" / "api.py").write_text("def health():\n    return {'ok': True}\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return _git(repo, "rev-parse", "HEAD^{tree}")


def _sample_feature_map(
    journey: str = "dashboard-flow",
    *,
    tier: str = "B",
    driver: str = "orca-browser",
    covers: list[str] | None = None,
    drive_steps: list[str] | None = None,
    ideas_body: str = "",
    extra_after_ideas: str = "",
) -> str:
    cov = covers if covers is not None else ["src/pages/**/*.tsx", "src/api.py"]
    steps = drive_steps if drive_steps is not None else [
        "1. Open `/dashboard`.\n   - expect: metrics cards render",
        "2. Click refresh button.\n   - expect: timestamp updates",
    ]
    cov_yaml = "\n".join(f"  - {g}" for g in cov)
    steps_md = "\n".join(steps)
    parts = [
        "---",
        f"journey: {journey}",
        f"tier: {tier}  # verified tier",
        f"driver: {driver}",
        "covers:",
        cov_yaml,
        "---",
        "",
        "## Launch",
        "Start local server on free port.",
        "",
        "## Doctor",
        "`curl -fsS http://127.0.0.1:8000/api/health`",
        "",
        "## Drive",
        steps_md,
        "",
        "## Evidence",
        "Store `report.json` and screenshots under evidence root.",
        "",
        "## Cleanup",
        "Stop temporary server and delete temp data dir.",
        "",
        "## Gotchas",
        "- Wait for initial chart hydration.",
        "",
        "## Ideas",
    ]
    if ideas_body:
        parts.append(ideas_body)
    if extra_after_ideas:
        parts.extend(["", extra_after_ideas])
    return "\n".join(parts) + "\n"


def _write_manifest(repo: Path, verify_entries: list[dict[str, Any]]) -> None:
    (repo / ".devloop").mkdir(parents=True, exist_ok=True)
    manifest = {
        "schema": 1,
        "gate": [{"name": "ok", "cmd": "true"}],
        "verify": verify_entries,
    }
    (repo / ".devloop" / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")


def _write_report(
    ev_root: Path,
    repo_name: str,
    tree_sha: str,
    journey: str,
    report: dict[str, Any],
    screenshots: dict[str, bytes] | None = None,
) -> Path:
    rdir = ev_root / repo_name / tree_sha / journey
    rdir.mkdir(parents=True, exist_ok=True)
    for rel, content in (screenshots or {}).items():
        fp = rdir / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_bytes(content)
    rpath = rdir / "report.json"
    rpath.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return rpath


def _base_report(journey: str, tree_sha: str, **overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "schema": 1,
        "journey": journey,
        "tier": "B",
        "driver": "orca-browser",
        "tree_sha": tree_sha,
        "generated_at": "2026-12-04T12:00:00Z",
        "doctor": {"ok": True, "detail": "health 200"},
        "steps": [
            {
                "id": "S1",
                "action": "Open /dashboard",
                "expect": "metrics cards render",
                "observed": "4 cards visible",
                "verdict": "pass",
                "screenshot": "s1.png",
                "console_errors": [],
                "network_failures": [],
                "state": {"cards": 4},
            },
            {
                "id": "S2",
                "action": "Click refresh",
                "expect": "timestamp updates",
                "observed": "updated to 12:00",
                "verdict": "pass",
                "screenshot": "shots/s2.png",
                "console_errors": [],
                "network_failures": [],
                "state": {"refreshed": True},
            },
        ],
        "ux_ideas": [
            {
                "step": "S1",
                "area": "layout",
                "observation": "Metric cards feel cramped at 1280px",
                "suggestion": "Increase grid gap to 16px",
                "screenshot": "s1.png",
            }
        ],
    }
    data.update(overrides)
    return data


class TestVerifyReportCheck(unittest.TestCase):
    def test_check_pass_clean_head_and_artifact_dir_copy(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vr-pass-") as td:
            root = Path(td)
            repo = root / "demo-app"
            ev_root = root / "evidence"
            art_dir = root / "artifacts"
            _init_git_repo(repo)
            (repo / "features").mkdir()
            (repo / "features" / "dashboard-flow.md").write_text(_sample_feature_map(), encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "add feature map")
            tree_sha = _git(repo, "rev-parse", "HEAD^{tree}")

            _write_report(
                ev_root,
                "demo-app",
                tree_sha,
                "dashboard-flow",
                _base_report("dashboard-flow", tree_sha),
                screenshots={"s1.png": b"\x89PNGfake1", "shots/s2.png": b"\x89PNGfake2"},
            )

            prev_art = os.environ.get("DEVLOOP_ARTIFACT_DIR")
            os.environ["DEVLOOP_ARTIFACT_DIR"] = str(art_dir)
            try:
                rc, out = verify_report.check_report(str(repo), "dashboard-flow", evidence_root_arg=str(ev_root))
            finally:
                if prev_art is None:
                    os.environ.pop("DEVLOOP_ARTIFACT_DIR", None)
                else:
                    os.environ["DEVLOOP_ARTIFACT_DIR"] = prev_art

            self.assertEqual(rc, 0, msg=out)
            self.assertTrue(out["ok"])
            self.assertEqual(out["steps_count"], 2)
            self.assertEqual(out["min_steps"], 2)
            self.assertEqual(out["ux_ideas_count"], 1)
            self.assertEqual(len(out["ux_ideas"]), 1)
            self.assertEqual(out["artifacts_copied"], ["report.json", "s1.png", "shots/s2.png"])
            self.assertTrue((art_dir / "report.json").is_file())
            self.assertFalse((art_dir / "report.json").is_symlink())
            self.assertEqual((art_dir / "s1.png").read_bytes(), b"\x89PNGfake1")
            self.assertEqual((art_dir / "shots" / "s2.png").read_bytes(), b"\x89PNGfake2")

    def test_check_dirty_worktree_matches_candidate_tree_and_rejects_stale_head(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vr-dirty-") as td:
            root = Path(td)
            repo = root / "demo-app"
            ev_root = root / "evidence"
            head_tree = _init_git_repo(repo)
            _write_report(
                ev_root,
                "demo-app",
                head_tree,
                "dashboard-flow",
                _base_report("dashboard-flow", head_tree),
                screenshots={"s1.png": b"png1", "shots/s2.png": b"png2"},
            )

            # Dirty edit to product code must NOT match stale HEAD report
            (repo / "src" / "api.py").write_text("def health():\n    return {'ok': True, 'v': 2}\n", encoding="utf-8")
            rc_stale, out_stale = verify_report.check_report(str(repo), "dashboard-flow", evidence_root_arg=str(ev_root))
            self.assertEqual(rc_stale, 1)
            self.assertIn("missing report.json", out_stale["errors"][0])

            # Evidence written for the current candidate worktree tree SHA passes
            cand_tree, err = verify_report.compute_worktree_tree(repo)
            self.assertIsNone(err)
            assert cand_tree is not None
            self.assertNotEqual(cand_tree, head_tree)
            _write_report(
                ev_root,
                "demo-app",
                cand_tree,
                "dashboard-flow",
                _base_report("dashboard-flow", cand_tree),
                screenshots={"s1.png": b"png1", "shots/s2.png": b"png2"},
            )
            rc_ok, out_ok = verify_report.check_report(str(repo), "dashboard-flow", evidence_root_arg=str(ev_root))
            self.assertEqual(rc_ok, 0, msg=out_ok)
            self.assertEqual(out_ok["tree_sha"], cand_tree)

    def test_check_excludes_devloop_runtime_and_ledger_like_snap_tree(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vr-excl-") as td:
            root = Path(td)
            repo = root / "demo-app"
            head_tree = _init_git_repo(repo)
            (repo / ".devloop" / ".runtime").mkdir(parents=True)
            (repo / ".devloop" / ".runtime" / "tmp.log").write_text("runtime\n", encoding="utf-8")
            (repo / ".devloop" / "decisions.jsonl").write_text('{"id":"DEC-1"}\n', encoding="utf-8")

            cand_tree, err = verify_report.compute_worktree_tree(repo)
            self.assertIsNone(err)
            self.assertEqual(cand_tree, head_tree)

    def test_check_linked_worktree_uses_common_repo_name(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vr-wt-") as td:
            root = Path(td)
            repo = root / "real-project"
            wt = root / "random-worktree-dir"
            ev_root = root / "evidence"
            tree_sha = _init_git_repo(repo)
            _git(repo, "worktree", "add", "-b", "feat/wt", str(wt))

            _write_report(
                ev_root,
                "real-project",
                tree_sha,
                "dashboard-flow",
                _base_report("dashboard-flow", tree_sha),
                screenshots={"s1.png": b"png1", "shots/s2.png": b"png2"},
            )
            rc, out = verify_report.check_report(str(wt), "dashboard-flow", evidence_root_arg=str(ev_root))
            self.assertEqual(rc, 0, msg=out)
            self.assertEqual(out["repo"], "real-project")

    def test_check_doctor_false_returns_75_even_with_empty_steps(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vr-doc-") as td:
            root = Path(td)
            repo = root / "demo-app"
            ev_root = root / "evidence"
            tree_sha = _init_git_repo(repo)
            _write_report(
                ev_root,
                "demo-app",
                tree_sha,
                "dashboard-flow",
                _base_report(
                    "dashboard-flow",
                    tree_sha,
                    doctor={"ok": False, "detail": "uvicorn failed to bind port 8000"},
                    steps=[],
                ),
            )
            rc, out = verify_report.check_report(str(repo), "dashboard-flow", evidence_root_arg=str(ev_root))
            self.assertEqual(rc, 75, msg=out)
            self.assertEqual(out["exit_code"], 75)
            self.assertEqual(out["status"], "doctor_failed")

    def test_check_rejects_failed_step_console_errors_and_network_failures(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vr-fail-") as td:
            root = Path(td)
            repo = root / "demo-app"
            ev_root = root / "evidence"
            art_dir = root / "art"
            tree_sha = _init_git_repo(repo)

            bad_report = _base_report("dashboard-flow", tree_sha)
            bad_report["steps"][0]["verdict"] = "fail"
            bad_report["steps"][0]["console_errors"] = ["TypeError: undefined is not a function"]
            bad_report["steps"][1]["network_failures"] = ["GET /api/metrics -> 500"]
            _write_report(
                ev_root,
                "demo-app",
                tree_sha,
                "dashboard-flow",
                bad_report,
                screenshots={"s1.png": b"png1", "shots/s2.png": b"png2"},
            )

            prev_art = os.environ.get("DEVLOOP_ARTIFACT_DIR")
            os.environ["DEVLOOP_ARTIFACT_DIR"] = str(art_dir)
            try:
                rc, out = verify_report.check_report(str(repo), "dashboard-flow", evidence_root_arg=str(ev_root))
            finally:
                if prev_art is None:
                    os.environ.pop("DEVLOOP_ARTIFACT_DIR", None)
                else:
                    os.environ["DEVLOOP_ARTIFACT_DIR"] = prev_art

            self.assertEqual(rc, 1)
            joined = "\n".join(out["errors"])
            self.assertIn("verdict is 'fail'", joined)
            self.assertIn("console error", joined)
            self.assertIn("network failure", joined)
            self.assertFalse(art_dir.exists())

    def test_check_rejects_missing_empty_traversal_and_symlink_screenshots(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vr-shot-") as td:
            root = Path(td)
            repo = root / "demo-app"
            ev_root = root / "evidence"
            tree_sha = _init_git_repo(repo)
            secret = root / "outside-secret.png"
            secret.write_bytes(b"SECRET")

            # Missing screenshot
            _write_report(
                ev_root,
                "demo-app",
                tree_sha,
                "dashboard-flow",
                _base_report("dashboard-flow", tree_sha),
                screenshots={"s1.png": b"png1"},
            )
            rc, out = verify_report.check_report(str(repo), "dashboard-flow", evidence_root_arg=str(ev_root))
            self.assertEqual(rc, 1)
            self.assertIn("missing file", "\n".join(out["errors"]))

            # 0-byte screenshot
            rdir = ev_root / "demo-app" / tree_sha / "dashboard-flow"
            (rdir / "shots").mkdir(exist_ok=True)
            (rdir / "shots" / "s2.png").write_bytes(b"")
            rc, out = verify_report.check_report(str(repo), "dashboard-flow", evidence_root_arg=str(ev_root))
            self.assertEqual(rc, 1)
            self.assertIn("empty file", "\n".join(out["errors"]))

            # Symlink escape screenshot
            (rdir / "shots" / "s2.png").unlink()
            (rdir / "shots" / "s2.png").symlink_to(secret)
            rc, out = verify_report.check_report(str(repo), "dashboard-flow", evidence_root_arg=str(ev_root))
            self.assertEqual(rc, 1)
            self.assertIn("symlink rejected", "\n".join(out["errors"]))

            # Symlinked directory inside report_dir
            (rdir / "shots" / "s2.png").unlink()
            (rdir / "shots").rmdir()
            outside_dir = root / "outside_dir"
            outside_dir.mkdir()
            (outside_dir / "s2.png").write_bytes(b"png2")
            (rdir / "shots").symlink_to(outside_dir)
            rc, out = verify_report.check_report(str(repo), "dashboard-flow", evidence_root_arg=str(ev_root))
            self.assertEqual(rc, 1)
            self.assertIn("symlink rejected", "\n".join(out["errors"]))

            # Path traversal screenshot
            trav = _base_report("dashboard-flow", tree_sha)
            trav["steps"][1]["screenshot"] = "../outside-secret.png"
            _write_report(ev_root, "demo-app", tree_sha, "dashboard-flow", trav)
            rc, out = verify_report.check_report(str(repo), "dashboard-flow", evidence_root_arg=str(ev_root))
            self.assertEqual(rc, 1)
            self.assertIn("path traversal rejected", "\n".join(out["errors"]))

            # Symlinked report.json rejected
            real_rep = root / "real-report.json"
            real_rep.write_text(json.dumps(_base_report("dashboard-flow", tree_sha)), encoding="utf-8")
            (rdir / "report.json").unlink()
            (rdir / "report.json").symlink_to(real_rep)
            rc, out = verify_report.check_report(str(repo), "dashboard-flow", evidence_root_arg=str(ev_root))
            self.assertEqual(rc, 1)
            self.assertIn("symlinked evidence path or report.json rejected", "\n".join(out["errors"]))

    def test_check_min_steps_from_feature_map_and_require_steps_flag(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vr-steps-") as td:
            root = Path(td)
            repo = root / "demo-app"
            ev_root = root / "evidence"
            _init_git_repo(repo)
            (repo / "features").mkdir()
            (repo / "features" / "dashboard-flow.md").write_text(
                _sample_feature_map(
                    drive_steps=[
                        "1. Step one\n   - expect: a",
                        "2. Step two\n   - expect: b",
                        "3. Step three\n   - expect: c",
                    ]
                ),
                encoding="utf-8",
            )
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "3 drive steps")
            tree_sha = _git(repo, "rev-parse", "HEAD^{tree}")

            _write_report(
                ev_root,
                "demo-app",
                tree_sha,
                "dashboard-flow",
                _base_report("dashboard-flow", tree_sha),
                screenshots={"s1.png": b"png1", "shots/s2.png": b"png2"},
            )
            rc, out = verify_report.check_report(str(repo), "dashboard-flow", evidence_root_arg=str(ev_root))
            self.assertEqual(rc, 1)
            self.assertIn("fewer than required minimum 3", "\n".join(out["errors"]))

            rc_ov, out_ov = verify_report.check_report(
                str(repo), "dashboard-flow", evidence_root_arg=str(ev_root), require_steps=2
            )
            self.assertEqual(rc_ov, 0, msg=out_ov)

    def test_check_rejects_bad_schema_and_sync_ideas_flag_works(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vr-schema-") as td:
            root = Path(td)
            repo = root / "demo-app"
            ev_root = root / "evidence"
            _init_git_repo(repo)
            (repo / "features").mkdir()
            fm = repo / "features" / "dashboard-flow.md"
            fm.write_text(_sample_feature_map(), encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "add map")
            tree_sha = _git(repo, "rev-parse", "HEAD^{tree}")

            _write_report(
                ev_root,
                "demo-app",
                tree_sha,
                "dashboard-flow",
                _base_report("dashboard-flow", tree_sha, schema=True),
                screenshots={"s1.png": b"png1", "shots/s2.png": b"png2"},
            )
            rc_bool, out_bool = verify_report.check_report(str(repo), "dashboard-flow", evidence_root_arg=str(ev_root))
            self.assertEqual(rc_bool, 1)
            self.assertIn("schema must be 1", "\n".join(out_bool["errors"]))

            _write_report(
                ev_root,
                "demo-app",
                tree_sha,
                "dashboard-flow",
                _base_report("dashboard-flow", tree_sha),
                screenshots={"s1.png": b"png1", "shots/s2.png": b"png2"},
            )
            rc_sync, out_sync = verify_report.check_report(
                str(repo), "dashboard-flow", evidence_root_arg=str(ev_root), do_sync_ideas=True
            )
            self.assertEqual(rc_sync, 0, msg=out_sync)
            self.assertEqual(out_sync["ideas_synced"], 1)
            self.assertIn("(S1 · layout) Metric cards feel cramped at 1280px -> Increase grid gap to 16px (ref: s1.png)", fm.read_text(encoding="utf-8"))


class TestVerifyReportSyncIdeas(unittest.TestCase):
    def test_sync_ideas_dedupe_idempotency_and_section_preservation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vr-ideas-") as td:
            root = Path(td)
            repo = root / "demo-app"
            _init_git_repo(repo)
            (repo / "features").mkdir()
            fm = repo / "features" / "dashboard-flow.md"
            fm.write_text(
                _sample_feature_map(
                    ideas_body="- [2026-12-01] (S1 · layout) Metric cards feel cramped at 1280px -> Earlier suggestion (ref: old.png)",
                    extra_after_ideas="## Notes\nKeep this section intact.",
                ),
                encoding="utf-8",
            )
            api_before = (repo / "src" / "api.py").read_text(encoding="utf-8")

            rpath = root / "report.json"
            rpath.write_text(
                json.dumps(
                    _base_report(
                        "dashboard-flow",
                        "deadbeef",
                        generated_at="2026-12-04T19:00:00Z",
                        ux_ideas=[
                            {
                                "step": "S1",
                                "area": "layout",
                                "observation": "Metric cards feel cramped at 1280px",
                                "suggestion": "Duplicate of existing observation",
                                "screenshot": "s1.png",
                            },
                            {
                                "step": "S2",
                                "area": "copy",
                                "observation": "Refresh button lacks last-updated tooltip",
                                "suggestion": "Add hover tooltip showing exact sync time",
                                "screenshot": "shots/s2.png",
                            },
                            {
                                "step": "S2",
                                "area": "copy",
                                "observation": "Refresh button lacks last-updated tooltip",
                                "suggestion": "Duplicate inside same report",
                                "screenshot": "shots/s2.png",
                            },
                            {
                                "step": "S2",
                                "area": "empty-state",
                                "observation": "Blank table has no CTA",
                                "suggestion": "Add one-click seed or retry button",
                            },
                        ],
                    )
                ),
                encoding="utf-8",
            )

            rc1, res1 = verify_report.sync_ideas(repo, "dashboard-flow", rpath)
            self.assertEqual(rc1, 0, msg=res1)
            self.assertEqual(res1["added"], 2)
            self.assertEqual(res1["skipped_duplicates"], 2)
            after_first = fm.read_text(encoding="utf-8")
            self.assertIn(
                "- [2026-12-04] (S2 · copy) Refresh button lacks last-updated tooltip -> Add hover tooltip showing exact sync time (ref: shots/s2.png)",
                after_first,
            )
            self.assertIn(
                "- [2026-12-04] (S2 · empty-state) Blank table has no CTA -> Add one-click seed or retry button",
                after_first,
            )
            self.assertNotIn("(ref: )", after_first)
            self.assertIn("## Notes\nKeep this section intact.", after_first)
            self.assertEqual((repo / "src" / "api.py").read_text(encoding="utf-8"), api_before)

            # Second run must be strictly idempotent
            rc2, res2 = verify_report.sync_ideas(repo, "dashboard-flow", rpath)
            self.assertEqual(rc2, 0, msg=res2)
            self.assertEqual(res2["added"], 0)
            self.assertEqual(res2["skipped_duplicates"], 4)
            self.assertEqual(fm.read_text(encoding="utf-8"), after_first)


class TestVerifyReportLint(unittest.TestCase):
    def test_lint_valid_map_and_readme_ignored(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vr-lint-ok-") as td:
            repo = Path(td) / "demo-app"
            _init_git_repo(repo)
            (repo / "features").mkdir()
            (repo / "features" / "README.md").write_text("# Feature Maps\n", encoding="utf-8")
            (repo / "features" / "dashboard-flow.md").write_text(_sample_feature_map(), encoding="utf-8")
            _write_manifest(
                repo,
                [
                    {
                        "name": "verify-dashboard-flow",
                        "cmd": "python3 scripts/verify_report.py check dashboard-flow",
                        "covers": ["src/pages/**/*.tsx", "src/api.py"],
                        "artifacts": ["report.json"],
                    }
                ],
            )
            rc, out = verify_report.lint_feature_maps(str(repo))
            self.assertEqual(rc, 0, msg=out)
            self.assertTrue(out["ok"])
            self.assertEqual(out["checked"], 1)

    def test_lint_catches_missing_manifest_entry_and_stale_covers_glob(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vr-lint-bad-") as td:
            repo = Path(td) / "demo-app"
            _init_git_repo(repo)
            (repo / "features").mkdir()
            (repo / "features" / "dashboard-flow.md").write_text(
                _sample_feature_map(covers=["src/pages/**/*.tsx", "src/deleted_module/**"]),
                encoding="utf-8",
            )
            _write_manifest(repo, [{"name": "frontend-build", "cmd": "npm run build", "covers": ["src/**"]}])

            rc, out = verify_report.lint_feature_maps(str(repo))
            self.assertEqual(rc, 1)
            joined = "\n".join(out["errors"])
            self.assertIn("matches 0 files in repo", joined)
            self.assertIn("no matching verify entry for journey `dashboard-flow`", joined)

    def test_lint_catches_deleted_file_drift_missing_heading_and_zero_drive_steps(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vr-lint-drift-") as td:
            repo = Path(td) / "demo-app"
            _init_git_repo(repo)
            (repo / "features").mkdir()
            # Delete tracked file on disk to ensure git ls-files drift is caught immediately
            (repo / "src" / "api.py").unlink()
            bad_md = (
                "---\n"
                "journey: dashboard-flow\n"
                "tier: B\n"
                "driver: orca-browser\n"
                "covers: [src/api.py]\n"
                "---\n\n"
                "## Launch\nok\n"
                "## Doctor\nok\n"
                "## Drive\n```md\n1. Fake step inside code fence\n## Ideas\n```\n"
                "## Evidence\nok\n"
                "## Cleanup\nok\n"
                "## Gotchas\nok\n"
            )
            (repo / "features" / "dashboard-flow.md").write_text(bad_md, encoding="utf-8")
            _write_manifest(
                repo,
                [{"name": "dashboard-flow", "cmd": "python3 features/check_report.py dashboard-flow", "covers": ["src/**"]}],
            )
            rc, out = verify_report.lint_feature_maps(str(repo))
            self.assertEqual(rc, 1)
            joined = "\n".join(out["errors"])
            self.assertIn("matches 0 files in repo", joined)
            self.assertIn("missing required heading `## Ideas`", joined)
            self.assertIn("`## Drive` must contain at least 1 numbered step", joined)

    def test_lint_catches_invalid_frontmatter_fields_and_slug_mismatch(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vr-lint-fm-") as td:
            repo = Path(td) / "demo-app"
            _init_git_repo(repo)
            (repo / "features").mkdir()
            (repo / "features" / "wrong-name.md").write_text(
                _sample_feature_map(journey="dashboard-flow", tier="C", driver="selenium"),
                encoding="utf-8",
            )
            _write_manifest(
                repo,
                [{"name": "dashboard-flow", "cmd": "python3 scripts/verify_report.py check dashboard-flow", "covers": ["src/**"]}],
            )
            rc, out = verify_report.lint_feature_maps(str(repo))
            self.assertEqual(rc, 1)
            joined = "\n".join(out["errors"])
            self.assertIn("must match filename stem", joined)
            self.assertIn("front-matter `tier`", joined)
            self.assertIn("front-matter `driver`", joined)


class TestVerifyReportCLI(unittest.TestCase):
    def test_cli_subcommands_exit_codes_and_env_evidence_root(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vr-cli-") as td:
            root = Path(td)
            repo = root / "cli-app"
            ev_root = root / "ev"
            _init_git_repo(repo)
            (repo / "features").mkdir()
            (repo / "features" / "dashboard-flow.md").write_text(_sample_feature_map(), encoding="utf-8")
            _write_manifest(
                repo,
                [{"name": "dashboard-flow", "cmd": "python3 scripts/verify_report.py check dashboard-flow", "covers": ["src/**"]}],
            )
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "wire feature map")
            tree_sha = _git(repo, "rev-parse", "HEAD^{tree}")

            rpath = _write_report(
                ev_root,
                "cli-app",
                tree_sha,
                "dashboard-flow",
                _base_report("dashboard-flow", tree_sha),
                screenshots={"s1.png": b"png1", "shots/s2.png": b"png2"},
            )
            env = {**os.environ, "DEVLOOP_EVIDENCE_ROOT": str(ev_root)}
            env.pop("DEVLOOP_ARTIFACT_DIR", None)

            r_lint = subprocess.run(
                [sys.executable, str(VERIFY_SCRIPT), "lint", "--repo", str(repo)],
                env=env, text=True, capture_output=True, check=False,
            )
            self.assertEqual(r_lint.returncode, 0, msg=r_lint.stdout + r_lint.stderr)
            self.assertTrue(json.loads(r_lint.stdout)["ok"])

            r_check = subprocess.run(
                [sys.executable, str(VERIFY_SCRIPT), "check", "dashboard-flow", "--repo", str(repo)],
                env=env, text=True, capture_output=True, check=False,
            )
            self.assertEqual(r_check.returncode, 0, msg=r_check.stdout + r_check.stderr)
            self.assertTrue(json.loads(r_check.stdout)["ok"])

            r_sync = subprocess.run(
                [sys.executable, str(VERIFY_SCRIPT), "sync-ideas", "dashboard-flow", "--report", str(rpath), "--repo", str(repo)],
                env=env, text=True, capture_output=True, check=False,
            )
            self.assertEqual(r_sync.returncode, 0, msg=r_sync.stdout + r_sync.stderr)
            self.assertEqual(json.loads(r_sync.stdout)["added"], 1)

            # Doctor failure -> CLI exit code 75
            _write_report(
                ev_root,
                "cli-app",
                "abc123",
                "dashboard-flow",
                _base_report("dashboard-flow", "abc123", doctor={"ok": False, "detail": "browser offline"}, steps=[]),
            )
            r_doc = subprocess.run(
                [sys.executable, str(VERIFY_SCRIPT), "check", "dashboard-flow", "--repo", str(repo), "--tree", "abc123"],
                env=env, text=True, capture_output=True, check=False,
            )
            self.assertEqual(r_doc.returncode, 75, msg=r_doc.stdout + r_doc.stderr)
            self.assertEqual(json.loads(r_doc.stdout)["exit_code"], 75)


if __name__ == "__main__":
    unittest.main()
