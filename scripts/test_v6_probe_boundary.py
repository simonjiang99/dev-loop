#!/usr/bin/env python3
"""Unit and mutation-replay tests for v6 P2 Real-Machine Verification 2.0:
- Merkle covers_hash caching in scripts/verify_report.py
- Living Probe runner, Warm Pool, L1 Oracle & L2 Visual Diff in scripts/devloop/probe.py
- Tier 3 Live Boundary Contract Probe & VCR Golden Schema in scripts/devloop/boundary.py
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from typing import Any
import zlib

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import verify_report
from devloop import boundary, probe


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
    (repo / "src" / "ui").mkdir(parents=True)
    (repo / "src" / "ui" / "App.tsx").write_text("export const App = () => <div>v1</div>;\n", encoding="utf-8")
    (repo / "backend").mkdir(parents=True)
    (repo / "backend" / "worker.py").write_text("def run():\n    return 1\n", encoding="utf-8")
    (repo / "package-lock.json").write_text('{"lockfileVersion": 3, "name": "demo"}\n', encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return _git(repo, "rev-parse", "HEAD^{tree}")


def _write_feature_map(repo: Path, journey: str, covers: list[str], *, driver: str = "playwright", embedded_probe: dict[str, Any] | None = None) -> Path:
    fdir = repo / "features"
    fdir.mkdir(parents=True, exist_ok=True)
    cov_lines = "\n".join(f"  - {g}" for g in covers)
    parts = [
        "---",
        f"journey: {journey}",
        "tier: B",
        f"driver: {driver}",
        "covers:",
        cov_lines,
        "---",
        "",
        "## Launch",
        "Start local server.",
        "",
        "## Doctor",
        "Check `/health`.",
        "",
        "## Drive",
        "1. Open page and verify content.",
        "",
        "## Evidence",
        "Store `report.json` off-repo.",
        "",
        "## Cleanup",
        "Stop temporary server.",
        "",
        "## Gotchas",
        "- None.",
        "",
        "## Ideas",
    ]
    if embedded_probe is not None:
        parts.extend(["", "```json probe", json.dumps(embedded_probe, indent=2), "```"])
    p = fdir / f"{journey}.md"
    p.write_text("\n".join(parts) + "\n", encoding="utf-8")
    return p


def _make_png(
    width: int,
    height: int,
    bg: tuple[int, int, int] = (255, 255, 255),
    *,
    pixels: dict[tuple[int, int], tuple[int, int, int]] | None = None,
    text_chunk: tuple[str, str] | None = None,
) -> bytes:
    """Create a valid 8-bit RGB PNG using stdlib struct + zlib."""
    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    raw_rows = bytearray()
    overrides = pixels or {}
    for y in range(height):
        raw_rows.append(0)  # Filter type 0 (None)
        for x in range(width):
            r, g, b = overrides.get((x, y), bg)
            raw_rows.extend((r, g, b))

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(raw_rows), level=6)
    chunks = [b"\x89PNG\r\n\x1a\n", _chunk(b"IHDR", ihdr)]
    if text_chunk is not None:
        k, v = text_chunk
        chunks.append(_chunk(b"tEXt", k.encode("latin1") + b"\x00" + v.encode("latin1")))
    chunks.append(_chunk(b"IDAT", idat))
    chunks.append(_chunk(b"IEND", b""))
    return b"".join(chunks)


def _sample_passing_report(journey: str, tree_sha: str, covers_hash: str | None = None, covers: list[str] | None = None) -> dict[str, Any]:
    rep: dict[str, Any] = {
        "schema": 1,
        "journey": journey,
        "tier": "B",
        "driver": "playwright",
        "tree_sha": tree_sha,
        "generated_at": "2026-12-09T12:00:00Z",
        "doctor": {"ok": True, "detail": "ok"},
        "steps": [
            {
                "id": "S1",
                "action": "navigate",
                "expect": "page loads",
                "observed": "loaded",
                "verdict": "pass",
                "screenshot": "",
                "console_errors": [],
                "network_failures": [],
            }
        ],
        "ux_ideas": [],
    }
    if covers_hash is not None:
        rep["covers_hash"] = covers_hash
    if covers is not None:
        rep["covers"] = covers
    return rep


class TestMerkleCoversHash(unittest.TestCase):
    def test_covers_hash_hit_on_unrelated_edit_and_miss_on_covered_or_lockfile_edit(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v6-merkle-") as td:
            root = Path(td)
            repo = root / "web-app"
            ev_root = root / "evidence"
            _init_git_repo(repo)
            covers = ["src/ui/**/*.tsx"]
            _write_feature_map(repo, "ui-flow", covers)
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "add ui-flow map")

            tree1, err = verify_report.compute_worktree_tree(repo)
            self.assertIsNone(err)
            assert tree1 is not None
            ch1, cerr = verify_report.compute_covers_hash(repo, covers)
            self.assertIsNone(cerr)
            assert ch1 is not None

            # Store evidence ONLY under covers-<ch1> path (simulating cached evidence from tree1)
            cdir = ev_root / "web-app" / f"covers-{ch1}" / "ui-flow"
            cdir.mkdir(parents=True)
            (cdir / "report.json").write_text(
                json.dumps(_sample_passing_report("ui-flow", tree1, covers_hash=ch1, covers=covers), indent=2),
                encoding="utf-8",
            )

            # 1. Edit UNRELATED backend file -> tree_sha changes, covers_hash stays identical -> CACHE HIT!
            (repo / "backend" / "worker.py").write_text("def run():\n    return 999\n", encoding="utf-8")
            tree2, _ = verify_report.compute_worktree_tree(repo)
            self.assertNotEqual(tree2, tree1)
            ch2, _ = verify_report.compute_covers_hash(repo, covers)
            self.assertEqual(ch2, ch1)

            rc_hit, out_hit = verify_report.check_report(str(repo), "ui-flow", evidence_root_arg=str(ev_root))
            self.assertEqual(rc_hit, 0, msg=out_hit)
            self.assertTrue(out_hit["ok"])
            self.assertEqual(out_hit["matched_by"], "covers_hash")
            self.assertEqual(out_hit["covers_hash"], ch1)

            # Explicit --covers-hash CLI lookup also succeeds
            cli = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "verify_report.py"),
                    "check",
                    "ui-flow",
                    "--repo",
                    str(repo),
                    "--evidence-root",
                    str(ev_root),
                    "--covers-hash",
                    ch1,
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(cli.returncode, 0, msg=cli.stdout + cli.stderr)
            self.assertTrue(json.loads(cli.stdout)["ok"])

            # 2. Edit COVERED UI file -> covers_hash changes -> CACHE MISS!
            (repo / "src" / "ui" / "App.tsx").write_text("export const App = () => <div>v2</div>;\n", encoding="utf-8")
            ch3, _ = verify_report.compute_covers_hash(repo, covers)
            self.assertNotEqual(ch3, ch1)
            rc_miss, out_miss = verify_report.check_report(str(repo), "ui-flow", evidence_root_arg=str(ev_root))
            self.assertEqual(rc_miss, 1, msg=out_miss)

            # Restore UI file, then edit lockfile -> covers_hash changes -> CACHE MISS!
            (repo / "src" / "ui" / "App.tsx").write_text("export const App = () => <div>v1</div>;\n", encoding="utf-8")
            self.assertEqual(verify_report.compute_covers_hash(repo, covers)[0], ch1)
            (repo / "package-lock.json").write_text('{"lockfileVersion": 3, "name": "demo", "v": 2}\n', encoding="utf-8")
            ch_lock, _ = verify_report.compute_covers_hash(repo, covers)
            self.assertNotEqual(ch_lock, ch1)
            rc_lock_miss, _ = verify_report.check_report(str(repo), "ui-flow", evidence_root_arg=str(ev_root))
            self.assertEqual(rc_lock_miss, 1)

    def test_covers_hash_rejects_mismatched_covers_and_symlinks(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v6-merkle-sec-") as td:
            root = Path(td)
            repo = root / "web-app"
            ev_root = root / "evidence"
            _init_git_repo(repo)
            covers = ["src/ui/**/*.tsx"]
            _write_feature_map(repo, "ui-flow", covers)
            tree_sha, _ = verify_report.compute_worktree_tree(repo)
            ch, _ = verify_report.compute_covers_hash(repo, covers)
            assert tree_sha and ch

            # Report claims matching covers_hash but different covers list -> rejected
            cdir = ev_root / "web-app" / f"covers-{ch}" / "ui-flow"
            cdir.mkdir(parents=True)
            (cdir / "report.json").write_text(
                json.dumps(_sample_passing_report("ui-flow", "old-tree", covers_hash=ch, covers=["backend/**"]), indent=2),
                encoding="utf-8",
            )
            rc_bad, out_bad = verify_report.check_report(str(repo), "ui-flow", evidence_root_arg=str(ev_root))
            self.assertEqual(rc_bad, 1)
            self.assertIn("does not match Feature Map covers", "\n".join(out_bad["errors"]))

            # Symlinked covers report.json rejected
            outside = root / "real.json"
            outside.write_text(json.dumps(_sample_passing_report("ui-flow", "old-tree", covers_hash=ch, covers=covers)), encoding="utf-8")
            (cdir / "report.json").unlink()
            (cdir / "report.json").symlink_to(outside)
            rc_sym, out_sym = verify_report.check_report(str(repo), "ui-flow", evidence_root_arg=str(ev_root))
            self.assertEqual(rc_sym, 1)
            self.assertIn("symlinked", "\n".join(out_sym["errors"]))


class TestL1DeterministicOracle(unittest.TestCase):
    def test_catches_blank_canvas_overflow_broken_image_and_overlapping_controls(self) -> None:
        # Mutation replay: yin-relief art font blank canvas render
        blank_canvas_step = {
            "id": "S1",
            "console_errors": [],
            "network_failures": [],
            "canvas": {"selector": "#yin-relief-canvas", "width": 800, "height": 400, "non_bg_pixel_ratio": 0.0002, "min_ratio": 0.01},
        }
        errs = probe.evaluate_l1_invariants(blank_canvas_step)
        self.assertEqual(len(errs), 1)
        self.assertIn("blank canvas", errs[0])
        self.assertIn("non_bg_pixel_ratio", errs[0])

        # Horizontal overflow + broken image + overlapping buttons + console/network errors
        broken_dom_step = {
            "id": "S2",
            "console_errors": ["Uncaught ReferenceError: renderFont is not defined"],
            "network_failures": ["GET /fonts/yin.woff2 -> 404"],
            "dom": {
                "scrollWidth": 1480,
                "clientWidth": 1280,
                "images": [
                    {"src": "/img/hero.png", "naturalWidth": 640, "complete": True},
                    {"src": "/img/missing-logo.png", "naturalWidth": 0, "complete": True},
                ],
                "interactive_controls": [
                    {"id": "btn-buy", "x": 100, "y": 200, "width": 120, "height": 40},
                    {"id": "btn-cancel", "x": 180, "y": 210, "width": 100, "height": 40},
                ],
            },
        }
        dom_errs = probe.evaluate_l1_invariants(broken_dom_step)
        joined = "\n".join(dom_errs)
        self.assertIn("console errors", joined)
        self.assertIn("network failures", joined)
        self.assertIn("horizontal overflow", joined)
        self.assertIn("broken image", joined)
        self.assertIn("overlapping interactive controls", joined)

    def test_clean_step_and_adjacent_controls_pass(self) -> None:
        clean_step = {
            "id": "S1",
            "console_errors": [],
            "network_failures": [],
            "dom": {
                "scrollWidth": 1280,
                "clientWidth": 1280,
                "images": [{"src": "/ok.png", "naturalWidth": 200, "complete": True}],
                "canvases": [{"selector": "#art", "width": 600, "height": 300, "non_bg_pixel_ratio": 0.24, "min_ratio": 0.01}],
                "interactive_controls": [
                    {"id": "btn-a", "x": 10, "y": 10, "width": 100, "height": 40},
                    {"id": "btn-b", "x": 110, "y": 10, "width": 100, "height": 40},  # flush adjacent, no overlap
                    {"id": "wrapper", "x": 0, "y": 100, "width": 300, "height": 100},
                    {"id": "child-btn", "parent_id": "wrapper", "x": 10, "y": 110, "width": 50, "height": 20},
                ],
            },
        }
        self.assertEqual(probe.evaluate_l1_invariants(clean_step), [])


class TestL2VisualDiffAndVlmQueue(unittest.TestCase):
    def test_skips_vlm_on_identical_or_metadata_only_and_queues_on_changed_or_missing_baseline(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v6-l2-diff-") as td:
            root = Path(td)
            base_png = root / "base.png"
            same_png = root / "same.png"
            meta_only_png = root / "meta_only.png"
            tiny_diff_png = root / "tiny_diff.png"
            big_diff_png = root / "big_diff.png"
            resized_png = root / "resized.png"

            base_bytes = _make_png(20, 20, bg=(240, 240, 240))
            base_png.write_bytes(base_bytes)
            same_png.write_bytes(base_bytes)
            meta_only_png.write_bytes(_make_png(20, 20, bg=(240, 240, 240), text_chunk=("Comment", "timestamp-changed")))
            # 1 pixel out of 400 = 0.0025 <= 0.01 threshold
            tiny_diff_png.write_bytes(_make_png(20, 20, bg=(240, 240, 240), pixels={(0, 0): (0, 0, 0)}))
            # 20 pixels out of 400 = 0.05 > 0.01 threshold
            big_diff_png.write_bytes(_make_png(20, 20, bg=(240, 240, 240), pixels={(x, 0): (255, 0, 0) for x in range(20)}))
            resized_png.write_bytes(_make_png(24, 20, bg=(240, 240, 240)))

            r_same = probe.compare_visual_baseline(same_png, base_png, max_diff_ratio=0.01, use_external=False)
            self.assertFalse(r_same["needs_vlm_review"])
            self.assertEqual(r_same["status"], "identical")
            self.assertEqual(r_same["diff_ratio"], 0.0)

            r_meta = probe.compare_visual_baseline(meta_only_png, base_png, max_diff_ratio=0.01, use_external=False)
            self.assertFalse(r_meta["needs_vlm_review"])
            self.assertEqual(r_meta["method"], "png_idat_sha256")
            self.assertEqual(r_meta["diff_ratio"], 0.0)

            r_tiny = probe.compare_visual_baseline(tiny_diff_png, base_png, max_diff_ratio=0.01, use_external=False)
            self.assertFalse(r_tiny["needs_vlm_review"])
            self.assertEqual(r_tiny["status"], "within_threshold")
            self.assertAlmostEqual(r_tiny["diff_ratio"], 1 / 400.0, places=5)

            r_big = probe.compare_visual_baseline(big_diff_png, base_png, max_diff_ratio=0.01, use_external=False)
            self.assertTrue(r_big["needs_vlm_review"])
            self.assertEqual(r_big["status"], "changed")
            self.assertAlmostEqual(r_big["diff_ratio"], 20 / 400.0, places=5)

            r_dim = probe.compare_visual_baseline(resized_png, base_png, max_diff_ratio=0.01, use_external=False)
            self.assertTrue(r_dim["needs_vlm_review"])
            self.assertEqual(r_dim["status"], "dimension_mismatch")

            r_missing = probe.compare_visual_baseline(same_png, root / "nonexistent.png", max_diff_ratio=0.01, use_external=False)
            self.assertTrue(r_missing["needs_vlm_review"])
            self.assertEqual(r_missing["status"], "baseline_missing")

            # Compact vlm_queue.json keeps ONLY items with needs_vlm_review=True
            qpath = root / "vlm_queue.json"
            probe.write_vlm_queue(
                qpath,
                "gallery",
                [
                    {"step_id": "S1", "screenshot": "same.png", **r_same},
                    {"step_id": "S2", "screenshot": "big.png", **r_big},
                ],
                total_screenshots=2,
            )
            qdata = json.loads(qpath.read_text(encoding="utf-8"))
            self.assertEqual(qdata["total_screenshots"], 2)
            self.assertEqual(qdata["skipped_unchanged"], 1)
            self.assertEqual(qdata["queued_for_vlm"], 1)
            self.assertEqual([x["step_id"] for x in qdata["items"]], ["S2"])


class TestProbeRunnerAndWarmPool(unittest.TestCase):
    def test_spec_loader_supports_probe_json_and_embedded_markdown_block(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v6-spec-") as td:
            repo = Path(td)
            embedded = {
                "driver": "http",
                "base_url": "http://127.0.0.1:9999",
                "steps": [{"action": "assert_http", "path": "/health", "expect_status": 200}],
            }
            _write_feature_map(repo, "api-health", ["src/ui/**/*.tsx"], driver="http", embedded_probe=embedded)
            spec_md, errs_md = probe.load_probe_spec(repo, "api-health")
            self.assertEqual(errs_md, [])
            assert spec_md is not None
            self.assertEqual(spec_md["driver"], "http")
            self.assertEqual(spec_md["covers"], ["src/ui/**/*.tsx"])
            self.assertEqual(spec_md["steps"][0]["id"], "S1")

            # Dedicated .probe.json takes precedence when present
            (repo / "features" / "api-health.probe.json").write_text(
                json.dumps({
                    "journey": "api-health",
                    "driver": "playwright",
                    "steps": [{"id": "P1", "action": "navigate", "url": "http://127.0.0.1:9999/"}],
                }),
                encoding="utf-8",
            )
            spec_json, errs_json = probe.load_probe_spec(repo, "api-health")
            self.assertEqual(errs_json, [])
            assert spec_json is not None
            self.assertEqual(spec_json["driver"], "playwright")
            self.assertEqual(spec_json["steps"][0]["id"], "P1")

    def test_warm_pool_reuses_live_server_and_evicts_stale_entries(self) -> None:
        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, format: str, *args: Any) -> None:
                return

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory(prefix="v6-pool-") as td:
                pool_dir = Path(td)
                probe.register_warm_entry(
                    "demo-repo",
                    "web",
                    {
                        "kind": "server",
                        "pid": os.getpid(),
                        "host": "127.0.0.1",
                        "port": port,
                        "endpoint": f"http://127.0.0.1:{port}",
                        "health_url": f"http://127.0.0.1:{port}/health",
                    },
                    pool_dir=pool_dir,
                )
                probe.register_warm_entry(
                    "demo-repo",
                    "dead-cdp",
                    {"kind": "cdp", "pid": 99999999, "host": "127.0.0.1", "port": 59999},
                    pool_dir=pool_dir,
                )
                hit = probe.get_warm_entry("demo-repo", "web", pool_dir=pool_dir)
                self.assertIsNotNone(hit)
                assert hit is not None
                self.assertEqual(hit["port"], port)

                # Dead entry is evicted on get and on evict_stale_entries
                self.assertIsNone(probe.get_warm_entry("demo-repo", "dead-cdp", pool_dir=pool_dir))
                probe.register_warm_entry(
                    "demo-repo",
                    "dead-2",
                    {"kind": "cdp", "pid": 99999998, "host": "127.0.0.1", "port": 59998},
                    pool_dir=pool_dir,
                )
                live, evicted = probe.evict_stale_entries("demo-repo", pool_dir=pool_dir)
                self.assertIn("web", live)
                self.assertEqual(evicted, ["dead-2"])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_run_probe_http_native_writes_dual_reports_and_external_driver_enforces_l1_l2(self) -> None:
        class _AppHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == "/health":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"status":"ok"}')
                    return
                if self.path == "/page":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html")
                    self.end_headers()
                    self.wfile.write(b"<html><body><h1>Dashboard Ready</h1></body></html>")
                    return
                self.send_response(404)
                self.end_headers()

            def log_message(self, format: str, *args: Any) -> None:
                return

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _AppHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory(prefix="v6-probe-run-") as td:
                root = Path(td)
                repo = root / "app"
                ev_root = root / "evidence"
                _init_git_repo(repo)
                covers = ["src/ui/**/*.tsx"]
                spec = {
                    "journey": "http-smoke",
                    "driver": "http",
                    "base_url": f"http://127.0.0.1:{port}",
                    "doctor": {"url": "/health", "expect_status": 200},
                    "steps": [
                        {"id": "S1", "action": "assert_http", "path": "/health", "expect_status": 200, "expect_json_keys": ["status"]},
                        {"id": "S2", "action": "navigate", "path": "/page", "expect_status": 200, "expect_contains": "Dashboard Ready"},
                        {"id": "S3", "action": "assert_dom", "expect_text": "Dashboard Ready"},
                    ],
                }
                _write_feature_map(repo, "http-smoke", covers, driver="http", embedded_probe=spec)
                _git(repo, "add", ".")
                _git(repo, "commit", "-m", "add http probe")

                rc, out = probe.run_probe(repo, "http-smoke", evidence_root=ev_root)
                self.assertEqual(rc, 0, msg=out)
                self.assertTrue(out["ok"])
                self.assertTrue(Path(out["report_path"]).is_file())
                self.assertTrue(Path(out["covers_report_path"]).is_file())

                # Unrelated edit still passes verify_report.check_report via covers_hash cache!
                (repo / "backend" / "worker.py").write_text("def run():\n    return 42\n", encoding="utf-8")
                chk_rc, chk_out = verify_report.check_report(str(repo), "http-smoke", evidence_root_arg=str(ev_root), require_steps=3)
                self.assertEqual(chk_rc, 0, msg=chk_out)
                self.assertEqual(chk_out["matched_by"], "covers_hash")

                # External driver with L1 blank canvas + L2 visual diff queue
                base_dir = root / "baselines"
                base_dir.mkdir()
                base_png = _make_png(16, 16, bg=(255, 255, 255))
                (base_dir / "s1.png").write_bytes(base_png)
                (base_dir / "s2.png").write_bytes(base_png)

                fake_driver = root / "fake_driver.py"
                fake_driver.write_text(
                    "import json, os, pathlib, struct, zlib\n"
                    "out_dir = pathlib.Path(os.environ['DEVLOOP_PROBE_OUT_DIR'])\n"
                    "def mk(w, h, bg, px=None):\n"
                    "    def ch(t, d): return struct.pack('>I', len(d)) + t + d + struct.pack('>I', zlib.crc32(t+d)&0xffffffff)\n"
                    "    rows = bytearray()\n"
                    "    for y in range(h):\n"
                    "        rows.append(0)\n"
                    "        for x in range(w): rows.extend((px or {}).get((x,y), bg))\n"
                    "    return b'\\x89PNG\\r\\n\\x1a\\n' + ch(b'IHDR', struct.pack('>IIBBBBB', w, h, 8, 2, 0, 0, 0)) + ch(b'IDAT', zlib.compress(bytes(rows), 6)) + ch(b'IEND', b'')\n"
                    "(out_dir / 's1.png').write_bytes(mk(16, 16, (255, 255, 255)))\n"
                    "(out_dir / 's2.png').write_bytes(mk(16, 16, (0, 0, 0)))\n"
                    "print(json.dumps({\n"
                    "  'doctor': {'ok': True, 'detail': 'playwright ready'},\n"
                    "  'steps': [\n"
                    "    {'id': 'S1', 'verdict': 'pass', 'screenshot': 's1.png', 'console_errors': [], 'network_failures': [], 'canvas': {'selector': '#ok', 'non_bg_pixel_ratio': 0.2}},\n"
                    "    {'id': 'S2', 'verdict': 'pass', 'screenshot': 's2.png', 'console_errors': [], 'network_failures': [], 'canvas': {'selector': '#yin', 'non_bg_pixel_ratio': 0.0, 'min_ratio': 0.01}}\n"
                    "  ]\n"
                    "}))\n",
                    encoding="utf-8",
                )
                pw_spec = {
                    "journey": "canvas-art",
                    "driver": "canvas",
                    "steps": [
                        {"id": "S1", "action": "screenshot", "path": "s1.png"},
                        {"id": "S2", "action": "assert_canvas_nonblank", "selector": "#yin", "min_ratio": 0.01, "screenshot": "s2.png"},
                    ],
                }
                _write_feature_map(repo, "canvas-art", covers, driver="canvas", embedded_probe=pw_spec)
                rc_pw, out_pw = probe.run_probe(
                    repo,
                    "canvas-art",
                    evidence_root=ev_root,
                    baseline_dir=base_dir,
                    driver_cmd=f"{sys.executable} {fake_driver}",
                )
                # Driver claimed verdict='pass', but L1 oracle MUST override S2 to fail!
                self.assertEqual(rc_pw, 1, msg=out_pw)
                self.assertEqual(out_pw["visual_diff"]["total_screenshots"], 2)
                self.assertEqual(out_pw["visual_diff"]["skipped_unchanged"], 1)
                self.assertEqual(out_pw["visual_diff"]["queued_for_vlm"], 1)
                qdoc = json.loads(Path(out_pw["vlm_queue_path"]).read_text(encoding="utf-8"))
                self.assertEqual([x["step_id"] for x in qdoc["items"]], ["S2"])

                # CLI smoke test for `python3 -m devloop.probe` (validate + diff + pool-status)
                env = {**os.environ, "PYTHONPATH": str(SCRIPTS_DIR)}
                cli_val = subprocess.run(
                    [sys.executable, "-m", "devloop.probe", "validate", "http-smoke", "--repo", str(repo)],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(cli_val.returncode, 0, msg=cli_val.stdout + cli_val.stderr)
                self.assertTrue(json.loads(cli_val.stdout)["ok"])

                cli_diff = subprocess.run(
                    [sys.executable, "-m", "devloop.probe", "diff", str(base_dir / "s1.png"), str(base_dir / "s2.png")],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(cli_diff.returncode, 0, msg=cli_diff.stdout + cli_diff.stderr)
                self.assertFalse(json.loads(cli_diff.stdout)["needs_vlm_review"])
        finally:
            srv.shutdown()
            srv.server_close()


class TestTier3BoundaryMutationReplays(unittest.TestCase):
    def test_mutation_replay_xorpay_http_vs_https_scheme_and_no_secret_leak(self) -> None:
        live_xorpay = {
            "status": "ok",
            "aoid": "aoid_secret_987654321",
            "expires_in": 7200,
            "info": {
                "qr": "http://pay.xorpay.example/qr/order123?token=sk_live_top_secret",
            },
        }
        strict_https_mock = {
            "status": "ok",
            "aoid": "mock-aoid",
            "expires_in": 7200,
            "info": {
                "qr": "https://pay.xorpay.example/qr/order123",
            },
        }

        live_schema = boundary.extract_contract_schema(live_xorpay)
        mock_schema = boundary.extract_contract_schema(strict_https_mock)

        # Secrets/tokens/hosts must NEVER appear in extracted schema
        schema_json = json.dumps(live_schema)
        self.assertNotIn("aoid_secret_987654321", schema_json)
        self.assertNotIn("sk_live_top_secret", schema_json)
        self.assertNotIn("xorpay.example", schema_json)
        self.assertEqual(live_schema["properties"]["info"]["properties"]["qr"]["url_schemes"], ["http"])

        # Catch live `http://` against strict `https://` mock/golden immediately!
        diffs = boundary.diff_contract_schemas(live_schema, mock_schema)
        self.assertTrue(diffs)
        self.assertTrue(any("$.info.qr" in d and "http" in d and "https" in d for d in diffs), msg=diffs)

        # Also catch drifted unit-test mock (`https://`) against recorded LIVE golden (`http://`)!
        with tempfile.TemporaryDirectory(prefix="v6-xorpay-") as td:
            golden_path = Path(td) / "xorpay.golden.json"
            boundary.save_golden_schema(golden_path, live_schema)
            raw_golden = golden_path.read_text(encoding="utf-8")
            self.assertNotIn("sk_live_top_secret", raw_golden)
            self.assertNotIn("aoid_secret_987654321", raw_golden)

            mock_check = boundary.validate_mock_against_golden(strict_https_mock, golden_path)
            self.assertFalse(mock_check["ok"])
            self.assertTrue(any("$.info.qr" in d and "https" in d for d in mock_check["diffs"]), msg=mock_check)

            aligned_mock = {
                "status": "ok",
                "aoid": "mock-aoid",
                "expires_in": 3600,
                "info": {"qr": "http://mock.local/qr/1"},
            }
            aligned_check = boundary.validate_mock_against_golden(aligned_mock, golden_path)
            self.assertTrue(aligned_check["ok"], msg=aligned_check)

    def test_mutation_replay_goofish_suggest_missing_inputwords_and_tempfail(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v6-goofish-") as td:
            root = Path(td)
            golden = root / "goofish_suggest.golden.json"

            valid_payload = {
                "request": {"inputWords": "iphone 15", "limit": 10},
                "response": {
                    "ret": ["SUCCESS::调用成功"],
                    "data": {
                        "result": [
                            {"keyword": "iphone 15 pro", "score": 98.5},
                            {"keyword": "iphone 15 case", "score": 81.0},
                        ]
                    },
                },
            }
            valid_script = root / "probe_valid.py"
            valid_script.write_text(f"import json; print(json.dumps({valid_payload!r}))\n", encoding="utf-8")

            # Record golden schema
            rec = boundary.run_boundary_probe(
                f"{sys.executable} {valid_script}",
                root,
                vcr_fixture=golden,
                update_golden=True,
            )
            self.assertTrue(rec["ok"], msg=rec)
            self.assertEqual(rec["status"], "golden_updated")
            self.assertTrue(golden.is_file())
            self.assertNotIn("iphone 15", golden.read_text(encoding="utf-8"))

            # Verify matching live run passes
            ok_run = boundary.run_boundary_probe(f"{sys.executable} {valid_script}", root, vcr_fixture=golden)
            self.assertTrue(ok_run["ok"], msg=ok_run)
            self.assertEqual(ok_run["exit_code"], 0)

            # Mutation replay: Goofish suggest drops `inputWords` & alters response shape
            drifted_payload = {
                "request": {"query": "iphone 15", "limit": 10},
                "response": {
                    "ret": ["FAIL_SYS_PARAM_INVALID"],
                    "data": {"suggestions": ["iphone 15 pro"]},
                },
            }
            drifted_script = root / "probe_drifted.py"
            drifted_script.write_text(f"import json; print(json.dumps({drifted_payload!r}))\n", encoding="utf-8")
            drift_res = boundary.run_boundary_probe(f"{sys.executable} {drifted_script}", root, vcr_fixture=golden)
            self.assertFalse(drift_res["ok"])
            self.assertEqual(drift_res["exit_code"], 1)
            self.assertEqual(drift_res["status"], "drift_detected")
            joined = "\n".join(drift_res["diffs"])
            self.assertIn("$.request.inputWords: missing key", joined)
            self.assertIn("$.request.query: unexpected key", joined)
            self.assertIn("$.response.data.result: missing key", joined)

            # Offline / env unavailable -> EX_TEMPFAIL (75)
            offline_res = boundary.run_boundary_probe(
                f"{sys.executable} -c \"import sys; sys.stderr.write('Could not resolve host: api.goofish.example\\n'); sys.exit(6)\"",
                root,
                vcr_fixture=golden,
            )
            self.assertFalse(offline_res["ok"])
            self.assertEqual(offline_res["exit_code"], 75)
            self.assertEqual(offline_res["status"], "tempfail")

            # Timeout -> EX_TEMPFAIL (75)
            timeout_res = boundary.run_boundary_probe(
                f"{sys.executable} -c \"import time; time.sleep(5)\"",
                root,
                vcr_fixture=golden,
                timeout_s=1,
            )
            self.assertEqual(timeout_res["exit_code"], 75)
            self.assertEqual(timeout_res["status"], "tempfail")

            # CLI smoke test (verifies `--cmd` does not collide with subcommand dest)
            env = {**os.environ, "PYTHONPATH": str(SCRIPTS_DIR)}
            cli_probe = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "devloop.boundary",
                    "probe",
                    "--cmd",
                    f"{sys.executable} {valid_script}",
                    "--cwd",
                    str(root),
                    "--vcr-fixture",
                    str(golden),
                ],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(cli_probe.returncode, 0, msg=cli_probe.stdout + cli_probe.stderr)
            self.assertTrue(json.loads(cli_probe.stdout)["ok"])


if __name__ == "__main__":
    unittest.main()
