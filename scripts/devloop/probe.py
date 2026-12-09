#!/usr/bin/env python3
"""Executable Living Probe runner, Warm Pool registry, and 3-tier Visual/DOM Oracle.

Supports declarative Journey Specs (`features/<journey>.probe.json` or fenced
```json probe``` blocks in `features/<journey>.md`), warm server/CDP reuse,
L1 deterministic DOM/canvas invariants, L2 baseline PNG diff filtering with
compact `vlm_queue.json`, and validated dual-path (`tree_sha` + `covers-<hash>`)
`report.json` output.

Runs under Python 3.9+ with stdlib only.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
from typing import Any
import urllib.error
from urllib.parse import urljoin, urlsplit
import urllib.request
import zlib

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import verify_report
from devloop import store as _devloop_store

EX_TEMPFAIL = 75
DEFAULT_WARM_POOL_DIR = Path.home() / ".local" / "state" / "devloop" / "warm-pool"
VALID_PROBE_DRIVERS = ("playwright", "http", "canvas", "wechatide", "agent-desktop")
VALID_STEP_ACTIONS = (
    "navigate",
    "click",
    "fill",
    "assert_http",
    "assert_dom",
    "assert_canvas_nonblank",
    "screenshot",
)
_PNG_SIG = b"\x89PNG\r\n\x1a\n"
_PNG_COLOR_BPP = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
_MAX_STDLIB_PIXEL_COUNT = 2_500_000
_FENCE_OPEN_RE = re.compile(r"^\s*(`{3,}|~{3,})\s*(.*)$")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


_utc_now_iso = _devloop_store.utc_now_iso
_atomic_write_json = _devloop_store.atomic_json


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _is_safe_rel_path(rel: str) -> bool:
    if not isinstance(rel, str) or not rel.strip():
        return False
    if rel.startswith("/") or "\\" in rel or "\0" in rel:
        return False
    return not any(seg in ("", ".", "..") for seg in rel.split("/"))


# ---------------------------------------------------------------------------
# Declarative Journey Spec Loader
# ---------------------------------------------------------------------------


def extract_embedded_probe_json(markdown_text: str) -> tuple[dict[str, Any] | None, str | None]:
    """Extract the first fenced ```json probe``` block from a Feature Map markdown file."""
    lines = markdown_text.lstrip("\ufeff").splitlines()
    fence_char = ""
    fence_len = 0
    capturing = False
    buf: list[str] = []

    for line in lines:
        m = _FENCE_OPEN_RE.match(line)
        if not fence_char:
            if not m:
                continue
            marker = m.group(1)
            info = " ".join(m.group(2).strip().lower().split())
            fence_char, fence_len = marker[0], len(marker)
            if info == "json probe" or info.startswith("json probe "):
                capturing = True
                buf = []
            continue

        if m and m.group(1)[0] == fence_char and len(m.group(1)) >= fence_len and not m.group(2).strip():
            fence_char, fence_len = "", 0
            if capturing:
                raw = "\n".join(buf).strip()
                try:
                    parsed = json.loads(raw)
                except json.JSONDecodeError as exc:
                    return None, f"invalid JSON in embedded `json probe` block: {exc}"
                if not isinstance(parsed, dict):
                    return None, "embedded `json probe` block must be a JSON object"
                return parsed, None
            continue

        if capturing:
            buf.append(line)

    if capturing:
        return None, "unclosed `json probe` code fence"
    return None, "no embedded `json probe` fenced block found"


def _normalize_hook(raw: Any, field: str) -> tuple[dict[str, Any] | None, str | None]:
    if raw is None:
        return None, None
    if isinstance(raw, str):
        cmd = raw.strip()
        if not cmd:
            return None, f"{field} string must be non-empty"
        return {"cmd": cmd}, None
    if isinstance(raw, dict):
        return dict(raw), None
    return None, f"{field} must be a command string or object"


def validate_probe_spec(spec: Any, journey: str | None = None) -> tuple[dict[str, Any] | None, list[str]]:
    """Validate and normalize a declarative journey probe spec."""
    if not isinstance(spec, dict):
        return None, ["probe spec must be a JSON object"]
    errs: list[str] = []

    raw_journey = spec.get("journey") or journey or ""
    if not isinstance(raw_journey, str) or not _SLUG_RE.fullmatch(raw_journey.strip()):
        errs.append(f"probe spec `journey` must be a valid slug, got {raw_journey!r}")
    norm_journey = str(raw_journey).strip()
    if journey and norm_journey and norm_journey != journey:
        errs.append(f"probe spec `journey` ({norm_journey!r}) does not match expected {journey!r}")

    driver = spec.get("driver")
    if driver not in VALID_PROBE_DRIVERS:
        errs.append(f"probe spec `driver` must be one of {VALID_PROBE_DRIVERS}, got {driver!r}")

    tier = spec.get("tier", "B")
    if tier not in verify_report.VALID_TIERS:
        errs.append(f"probe spec `tier` must be one of {verify_report.VALID_TIERS}, got {tier!r}")

    launch, lerr = _normalize_hook(spec.get("launch"), "launch")
    if lerr:
        errs.append(lerr)
    doctor, derr = _normalize_hook(spec.get("doctor"), "doctor")
    if derr:
        errs.append(derr)
    cleanup, cerr = _normalize_hook(spec.get("cleanup"), "cleanup")
    if cerr:
        errs.append(cerr)

    raw_steps = spec.get("steps")
    norm_steps: list[dict[str, Any]] = []
    if not isinstance(raw_steps, list) or not raw_steps:
        errs.append("probe spec `steps` must be a non-empty list")
    if isinstance(raw_steps, list):
        for idx, step in enumerate(raw_steps, 1):
            if not isinstance(step, dict):
                errs.append(f"steps[{idx - 1}] must be an object")
                continue
            action = step.get("action")
            if action not in VALID_STEP_ACTIONS:
                errs.append(f"steps[{idx - 1}].action must be one of {VALID_STEP_ACTIONS}, got {action!r}")
                continue
            item = dict(step)
            item["id"] = str(item.get("id") or f"S{idx}").strip() or f"S{idx}"
            shot = item.get("screenshot")
            if shot is not None and shot != "" and not _is_safe_rel_path(str(shot)):
                errs.append(f"steps[{idx - 1}].screenshot must be a safe relative path, got {shot!r}")
            if action == "screenshot":
                shot_path = item.get("path") or item.get("screenshot")
                if not isinstance(shot_path, str) or not _is_safe_rel_path(shot_path):
                    errs.append(f"steps[{idx - 1}] screenshot step requires a safe relative `path` or `screenshot`")
            norm_steps.append(item)

    raw_covers = spec.get("covers")
    covers: list[str] = []
    if raw_covers is not None:
        if not isinstance(raw_covers, list) or not all(isinstance(g, str) and g.strip() for g in raw_covers):
            errs.append("probe spec `covers` must be a list of non-empty glob strings")
        if isinstance(raw_covers, list):
            covers = [g.strip() for g in raw_covers if isinstance(g, str) and g.strip()]

    max_diff = spec.get("max_diff_ratio", 0.01)
    max_diff_f = _as_float(max_diff)
    if max_diff_f is None or max_diff_f < 0.0 or max_diff_f > 1.0:
        errs.append(f"probe spec `max_diff_ratio` must be in [0.0, 1.0], got {max_diff!r}")
        max_diff_f = 0.01

    if errs:
        return None, errs

    out: dict[str, Any] = {
        "journey": norm_journey,
        "driver": driver,
        "tier": tier,
        "base_url": str(spec.get("base_url") or "").strip(),
        "driver_cmd": spec.get("driver_cmd"),
        "baseline_dir": spec.get("baseline_dir"),
        "max_diff_ratio": max_diff_f,
        "covers": covers,
        "launch": launch,
        "doctor": doctor,
        "steps": norm_steps,
        "cleanup": cleanup,
    }
    return out, []


def load_probe_spec(repo_root: Path, journey: str) -> tuple[dict[str, Any] | None, list[str]]:
    """Load declarative spec from `features/<journey>.probe.json` or fenced `json probe` in `features/<journey>.md`."""
    if not _SLUG_RE.fullmatch(journey):
        return None, [f"invalid journey slug: {journey!r}"]
    features_dir = repo_root / "features"
    json_path = features_dir / f"{journey}.probe.json"
    md_path = features_dir / f"{journey}.md"

    raw_spec: dict[str, Any] | None = None
    source_path: Path | None = None
    if json_path.is_file():
        try:
            loaded = json.loads(json_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return None, [f"failed to parse {json_path}: {exc}"]
        if not isinstance(loaded, dict):
            return None, [f"{json_path}: root must be a JSON object"]
        raw_spec = loaded
        source_path = json_path
    if raw_spec is None and md_path.is_file():
        try:
            md_text = md_path.read_text(encoding="utf-8")
        except OSError as exc:
            return None, [f"failed to read {md_path}: {exc}"]
        embedded, eerr = extract_embedded_probe_json(md_text)
        if eerr or embedded is None:
            return None, [f"{md_path}: {eerr}"]
        raw_spec = embedded
        source_path = md_path

    if raw_spec is None:
        return None, [f"missing probe spec: neither {json_path} nor {md_path} found"]

    norm, errs = validate_probe_spec(raw_spec, journey=journey)
    if errs or norm is None:
        return None, errs

    if not norm["covers"] and md_path.is_file():
        try:
            meta, _, _, _ = verify_report.parse_feature_map(md_path.read_text(encoding="utf-8"))
        except OSError:
            meta = None
        if isinstance(meta, dict) and isinstance(meta.get("covers"), list):
            norm["covers"] = [g.strip() for g in meta["covers"] if isinstance(g, str) and g.strip()]

    norm["source_path"] = str(source_path)
    return norm, []


# ---------------------------------------------------------------------------
# Warm Pool Registry
# ---------------------------------------------------------------------------


def resolve_warm_pool_path(repo_name: str, pool_dir: Path | None = None) -> Path:
    """Resolve `~/.local/state/devloop/warm-pool/<repo>.json` (overrideable via env or arg)."""
    if pool_dir is not None:
        base = pool_dir.expanduser().resolve()
    else:
        env_dir = (os.environ.get("DEVLOOP_WARM_POOL_DIR") or os.environ.get("DEVLOOP_WARM_POOL_ROOT") or "").strip()
        base = Path(env_dir).expanduser().resolve() if env_dir else DEFAULT_WARM_POOL_DIR
    safe_repo = _SAFE_NAME_RE.sub("_", repo_name.strip()).strip("_") or "repo"
    return base / f"{safe_repo}.json"


def is_pid_alive(pid: int) -> bool:
    """Return True if process `pid` exists and is live."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def probe_port_health(
    host: str,
    port: int,
    *,
    health_url: str | None = None,
    timeout_s: float = 1.0,
) -> bool:
    """Check TCP port reachability and optional HTTP health endpoint."""
    if port > 0:
        try:
            with socket.create_connection((host, port), timeout=timeout_s):
                pass
        except OSError:
            return False
    if health_url:
        req = urllib.request.Request(health_url, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                code = getattr(resp, "status", None) or resp.getcode()
                return 200 <= int(code) < 400
        except (urllib.error.URLError, OSError, ValueError):
            return False
    return port > 0


class _PoolLock:
    def __init__(self, pool_path: Path):
        self.lock_path = pool_path.with_suffix(".lock")
        self._fh: Any = None

    def __enter__(self) -> "_PoolLock":
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self.lock_path, "a+", encoding="utf-8")
        fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX)
        return self

    def __exit__(self, *_: Any) -> None:
        if self._fh is not None:
            try:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            finally:
                self._fh.close()
                self._fh = None


def _read_pool_unlocked(pool_path: Path, repo_name: str) -> dict[str, Any]:
    default: dict[str, Any] = {"schema": 1, "repo": repo_name, "entries": {}}
    if not pool_path.is_file():
        return default
    try:
        raw = json.loads(pool_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default
    if not isinstance(raw, dict) or not isinstance(raw.get("entries"), dict):
        return default
    return raw


def _is_warm_entry_live(entry: dict[str, Any], *, timeout_s: float = 1.0) -> bool:
    if not isinstance(entry, dict):
        return False
    pid = entry.get("pid")
    if pid is not None and not is_pid_alive(pid):
        return False
    host = str(entry.get("host") or "127.0.0.1")
    port_raw = entry.get("port")
    port = int(port_raw) if isinstance(port_raw, int) and not isinstance(port_raw, bool) else 0
    health_url = str(entry.get("health_url") or "").strip() or None
    endpoint = str(entry.get("endpoint") or "").strip()
    if port <= 0 and endpoint:
        parsed = urlsplit(endpoint)
        if parsed.hostname:
            host = parsed.hostname
        if parsed.port:
            port = parsed.port
    if port <= 0 and not health_url:
        return pid is not None
    return probe_port_health(host, port, health_url=health_url, timeout_s=timeout_s)


def load_warm_pool(repo_name: str, *, pool_dir: Path | None = None) -> dict[str, Any]:
    pool_path = resolve_warm_pool_path(repo_name, pool_dir=pool_dir)
    with _PoolLock(pool_path):
        return _read_pool_unlocked(pool_path, repo_name)


def register_warm_entry(
    repo_name: str,
    key: str,
    entry: dict[str, Any],
    *,
    pool_dir: Path | None = None,
) -> dict[str, Any]:
    """Atomically register or update a reusable local server or CDP browser endpoint."""
    pool_path = resolve_warm_pool_path(repo_name, pool_dir=pool_dir)
    now = _utc_now_iso()
    record = dict(entry)
    record.setdefault("kind", "server")
    record.setdefault("started_at", now)
    record["last_used_at"] = now
    with _PoolLock(pool_path):
        data = _read_pool_unlocked(pool_path, repo_name)
        data["entries"][key] = record
        data["updated_at"] = now
        _atomic_write_json(pool_path, data)
    return record


def get_warm_entry(
    repo_name: str,
    key: str,
    *,
    pool_dir: Path | None = None,
    timeout_s: float = 1.0,
) -> dict[str, Any] | None:
    """Return live warm pool entry for `key`, atomically evicting it if PID/port probe fails."""
    pool_path = resolve_warm_pool_path(repo_name, pool_dir=pool_dir)
    with _PoolLock(pool_path):
        data = _read_pool_unlocked(pool_path, repo_name)
        entry = data["entries"].get(key)
        if entry is None:
            return None
        if not _is_warm_entry_live(entry, timeout_s=timeout_s):
            del data["entries"][key]
            data["updated_at"] = _utc_now_iso()
            _atomic_write_json(pool_path, data)
            return None
        entry["last_used_at"] = _utc_now_iso()
        data["updated_at"] = entry["last_used_at"]
        _atomic_write_json(pool_path, data)
        return dict(entry)


def evict_stale_entries(
    repo_name: str,
    *,
    pool_dir: Path | None = None,
    timeout_s: float = 1.0,
) -> tuple[dict[str, Any], list[str]]:
    """Probe all entries in a repo's warm pool and atomically evict stale ones."""
    pool_path = resolve_warm_pool_path(repo_name, pool_dir=pool_dir)
    with _PoolLock(pool_path):
        data = _read_pool_unlocked(pool_path, repo_name)
        evicted: list[str] = []
        live: dict[str, Any] = {}
        for key, entry in sorted(data["entries"].items()):
            if _is_warm_entry_live(entry, timeout_s=timeout_s):
                live[key] = entry
                continue
            evicted.append(key)
        if evicted:
            data["entries"] = live
            data["updated_at"] = _utc_now_iso()
            _atomic_write_json(pool_path, data)
        return live, evicted


def release_warm_entry(repo_name: str, key: str, *, pool_dir: Path | None = None) -> bool:
    """Explicitly remove an entry from the warm pool registry."""
    pool_path = resolve_warm_pool_path(repo_name, pool_dir=pool_dir)
    with _PoolLock(pool_path):
        data = _read_pool_unlocked(pool_path, repo_name)
        if key not in data["entries"]:
            return False
        del data["entries"][key]
        data["updated_at"] = _utc_now_iso()
        _atomic_write_json(pool_path, data)
        return True


# ---------------------------------------------------------------------------
# L1 Deterministic Oracle
# ---------------------------------------------------------------------------


def _extract_rect(ctrl: dict[str, Any]) -> tuple[float, float, float, float] | None:
    src = ctrl.get("rect") if isinstance(ctrl.get("rect"), dict) else ctrl.get("bbox") if isinstance(ctrl.get("bbox"), dict) else ctrl
    if not isinstance(src, dict):
        return None
    left = _as_float(src.get("left", src.get("x")))
    top = _as_float(src.get("top", src.get("y")))
    if left is None or top is None:
        return None
    right = _as_float(src.get("right"))
    bottom = _as_float(src.get("bottom"))
    width = _as_float(src.get("width", src.get("w")))
    height = _as_float(src.get("height", src.get("h")))
    if right is None and width is not None:
        right = left + width
    if bottom is None and height is not None:
        bottom = top + height
    if right is None or bottom is None:
        return None
    if right <= left or bottom <= top:
        return None
    return left, top, right, bottom


def _first_number(sources: list[dict[str, Any]], *keys: str) -> float | None:
    for src in sources:
        for key in keys:
            val = _as_float(src.get(key))
            if val is not None:
                return val
    return None


def evaluate_l1_invariants(step_result: dict[str, Any]) -> list[str]:
    """Evaluate deterministic L1 runtime/DOM/canvas invariants for a probe step result."""
    if not isinstance(step_result, dict):
        return ["step result must be an object"]
    violations: list[str] = []
    dom = step_result.get("dom") if isinstance(step_result.get("dom"), dict) else {}
    metrics = step_result.get("metrics") if isinstance(step_result.get("metrics"), dict) else {}
    sources = [step_result, dom, metrics]

    # 1. Console errors
    ce = step_result.get("console_errors")
    if isinstance(ce, list) and ce:
        violations.append(f"console errors ({len(ce)}): {ce[0]!r}")

    # 2. Network failures
    nf = step_result.get("network_failures")
    if isinstance(nf, list) and nf:
        violations.append(f"network failures ({len(nf)}): {nf[0]!r}")

    # 3. Horizontal overflow (scrollWidth <= clientWidth)
    scroll_w = _first_number(sources, "scrollWidth", "scroll_width")
    client_w = _first_number(sources, "clientWidth", "client_width")
    max_overflow = _first_number(sources, "max_overflow_px") or 0.0
    if scroll_w is not None and client_w is not None and scroll_w > client_w + max_overflow:
        violations.append(
            f"horizontal overflow: scrollWidth ({scroll_w:g}) > clientWidth ({client_w:g})"
        )

    # 4. Broken images (naturalWidth > 0)
    images = step_result.get("images") if isinstance(step_result.get("images"), list) else dom.get("images")
    if isinstance(images, list):
        for idx, img in enumerate(images):
            if not isinstance(img, dict):
                continue
            src_label = str(img.get("src") or img.get("id") or f"images[{idx}]")
            nw = _as_float(img.get("naturalWidth", img.get("natural_width")))
            complete = img.get("complete")
            if complete is False or (nw is not None and nw <= 0):
                violations.append(f"broken image `{src_label}` (naturalWidth={nw}, complete={complete})")
    broken_imgs = step_result.get("broken_images") or dom.get("broken_images")
    if isinstance(broken_imgs, list) and broken_imgs:
        violations.append(f"broken images ({len(broken_imgs)}): {broken_imgs[0]!r}")
    broken_count = _first_number(sources, "broken_image_count")
    if broken_count is not None and broken_count > 0 and not (isinstance(broken_imgs, list) and broken_imgs):
        violations.append(f"broken images count={int(broken_count)}")

    # 5. Non-empty canvas pixel ratio (catches blank renders)
    default_min_ratio = _first_number(sources, "min_non_bg_pixel_ratio", "min_ratio")
    if default_min_ratio is None:
        default_min_ratio = 0.01
    canvases_raw = step_result.get("canvases") if isinstance(step_result.get("canvases"), list) else dom.get("canvases")
    canvas_entries: list[dict[str, Any]] = []
    if isinstance(canvases_raw, list):
        canvas_entries.extend(c for c in canvases_raw if isinstance(c, dict))
    for parent in (step_result, dom):
        single_canvas = parent.get("canvas")
        if isinstance(single_canvas, dict):
            canvas_entries.append(single_canvas)

    for idx, c in enumerate(canvas_entries):
        cid = str(c.get("selector") or c.get("id") or f"canvas[{idx}]")
        cw = _as_float(c.get("width"))
        ch = _as_float(c.get("height"))
        if (cw is not None and cw <= 0) or (ch is not None and ch <= 0):
            violations.append(f"blank canvas `{cid}`: zero dimensions ({cw}x{ch})")
            continue
        ratio = _as_float(c.get("non_bg_pixel_ratio"))
        min_r = _as_float(c.get("min_ratio"))
        threshold = min_r if min_r is not None else default_min_ratio
        if ratio is not None and ratio < threshold:
            violations.append(
                f"blank canvas `{cid}`: non_bg_pixel_ratio {ratio:.4f} < min_ratio {threshold:.4f}"
            )

    top_ratio = _first_number(sources, "non_bg_pixel_ratio")
    if top_ratio is not None and not canvas_entries and top_ratio < default_min_ratio:
        violations.append(
            f"blank canvas: non_bg_pixel_ratio {top_ratio:.4f} < min_ratio {default_min_ratio:.4f}"
        )

    # 6. Overlapping interactive controls
    pre_overlaps = step_result.get("overlapping_controls") or dom.get("overlapping_controls")
    if isinstance(pre_overlaps, list) and pre_overlaps:
        for pair in pre_overlaps:
            violations.append(f"overlapping interactive controls: {pair!r}")

    controls = (
        step_result.get("interactive_controls")
        if isinstance(step_result.get("interactive_controls"), list)
        else dom.get("interactive_controls")
    )
    if isinstance(controls, list) and len(controls) >= 2:
        tol = _first_number(sources, "overlap_tolerance_px") or 0.0
        boxes: list[tuple[str, str | None, tuple[float, float, float, float]]] = []
        for idx, ctrl in enumerate(controls):
            if not isinstance(ctrl, dict) or ctrl.get("visible") is False:
                continue
            rect = _extract_rect(ctrl)
            if rect is None:
                continue
            label = str(ctrl.get("id") or ctrl.get("selector") or ctrl.get("label") or f"control[{idx}]")
            parent_id = str(ctrl["parent_id"]) if ctrl.get("parent_id") is not None else None
            boxes.append((label, parent_id, rect))
        for i in range(len(boxes)):
            a_id, a_parent, (ax1, ay1, ax2, ay2) = boxes[i]
            for j in range(i + 1, len(boxes)):
                b_id, b_parent, (bx1, by1, bx2, by2) = boxes[j]
                if a_parent == b_id or b_parent == a_id:
                    continue
                inter_w = min(ax2, bx2) - max(ax1, bx1)
                inter_h = min(ay2, by2) - max(ay1, by1)
                if inter_w > tol and inter_h > tol:
                    violations.append(
                        f"overlapping interactive controls: `{a_id}` and `{b_id}` "
                        f"(overlap {inter_w:.1f}x{inter_h:.1f}px)"
                    )

    return violations


# ---------------------------------------------------------------------------
# L2 Baseline Visual Diff Filter & Compact VLM Queue
# ---------------------------------------------------------------------------


def parse_png_info(raw: bytes) -> dict[str, Any] | None:
    """Parse PNG header and IDAT stream metadata using stdlib only."""
    if len(raw) < 33 or not raw.startswith(_PNG_SIG):
        return None
    pos = 8
    ihdr: dict[str, Any] | None = None
    idat_parts: list[bytes] = []
    n = len(raw)
    while pos + 12 <= n:
        length = struct.unpack(">I", raw[pos:pos + 4])[0]
        ctype = raw[pos + 4:pos + 8]
        data_start = pos + 8
        data_end = data_start + length
        if data_end + 4 > n:
            return None
        cdata = raw[data_start:data_end]
        if ctype == b"IHDR" and length == 13:
            w, h, bd, ct, comp, flt, ilace = struct.unpack(">IIBBBBB", cdata)
            ihdr = {
                "width": w,
                "height": h,
                "bit_depth": bd,
                "color_type": ct,
                "compression": comp,
                "filter_method": flt,
                "interlace": ilace,
            }
        elif ctype == b"IDAT":
            idat_parts.append(cdata)
        elif ctype == b"IEND":
            break
        pos = data_end + 4
    if ihdr is None:
        return None
    idat_bytes = b"".join(idat_parts)
    return {
        **ihdr,
        "idat_bytes": idat_bytes,
        "idat_sha256": hashlib.sha256(idat_bytes).hexdigest(),
    }


def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def _decode_png_pixels(info: dict[str, Any]) -> tuple[bytes, int] | None:
    """Decode non-interlaced 8-bit PNG pixels for exact stdlib pixel diff on bounded images."""
    w = int(info["width"])
    h = int(info["height"])
    if w <= 0 or h <= 0 or w * h > _MAX_STDLIB_PIXEL_COUNT:
        return None
    if info["bit_depth"] != 8 or info["interlace"] != 0 or info["color_type"] not in _PNG_COLOR_BPP:
        return None
    bpp = _PNG_COLOR_BPP[info["color_type"]]
    try:
        inflated = zlib.decompress(info["idat_bytes"])
    except zlib.error:
        return None
    stride = w * bpp
    expected = h * (stride + 1)
    if len(inflated) < expected:
        return None

    out = bytearray(h * stride)
    prev = bytearray(stride)
    src_off = 0
    dst_off = 0
    for _ in range(h):
        ftype = inflated[src_off]
        src_off += 1
        row = bytearray(stride)
        if ftype == 0:
            row[:] = inflated[src_off:src_off + stride]
        elif ftype == 1:
            for x in range(stride):
                left = row[x - bpp] if x >= bpp else 0
                row[x] = (inflated[src_off + x] + left) & 0xFF
        elif ftype == 2:
            for x in range(stride):
                row[x] = (inflated[src_off + x] + prev[x]) & 0xFF
        elif ftype == 3:
            for x in range(stride):
                left = row[x - bpp] if x >= bpp else 0
                row[x] = (inflated[src_off + x] + ((left + prev[x]) >> 1)) & 0xFF
        elif ftype == 4:
            for x in range(stride):
                left = row[x - bpp] if x >= bpp else 0
                up = prev[x]
                up_left = prev[x - bpp] if x >= bpp else 0
                row[x] = (inflated[src_off + x] + _paeth(left, up, up_left)) & 0xFF
        else:
            return None
        out[dst_off:dst_off + stride] = row
        prev = row
        src_off += stride
        dst_off += stride
    return bytes(out), bpp


def _run_external_visual_diff(current_png: Path, baseline_png: Path, total_pixels: int) -> tuple[float, str] | None:
    """Optional bridge to `pixelmatch` or ImageMagick `compare` CLI when installed."""
    if total_pixels <= 0:
        return None
    pixelmatch_bin = shutil.which("pixelmatch")
    if pixelmatch_bin:
        try:
            proc = subprocess.run(
                [pixelmatch_bin, str(current_png), str(baseline_png), os.devnull],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            combined = f"{proc.stdout}\n{proc.stderr}"
            m_pct = re.search(r"error:\s*([0-9]+(?:\.[0-9]+)?)%", combined, re.I)
            if m_pct:
                return min(1.0, max(0.0, float(m_pct.group(1)) / 100.0)), "pixelmatch"
            m_px = re.search(r"different pixels:\s*([0-9]+)", combined, re.I)
            if m_px:
                return min(1.0, max(0.0, float(m_px.group(1)) / float(total_pixels))), "pixelmatch"
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return None
    magick_compare = shutil.which("compare")
    if magick_compare:
        try:
            proc = subprocess.run(
                [magick_compare, "-metric", "AE", str(current_png), str(baseline_png), "null:"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            raw_num = (proc.stderr or proc.stdout).strip().split()[0] if (proc.stderr or proc.stdout).strip() else ""
            if proc.returncode in (0, 1) and raw_num:
                diff_px = float(raw_num)
                return min(1.0, max(0.0, diff_px / float(total_pixels))), "imagemagick_compare"
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return None
    return None


def _chunked_byte_diff_ratio(a: bytes, b: bytes, chunk_size: int = 256) -> float:
    max_len = max(len(a), len(b))
    if max_len == 0:
        return 0.0
    total_chunks = (max_len + chunk_size - 1) // chunk_size
    diff_chunks = 0
    for off in range(0, max_len, chunk_size):
        if a[off:off + chunk_size] != b[off:off + chunk_size]:
            diff_chunks += 1
    return diff_chunks / float(total_chunks)


def compare_visual_baseline(
    current_png: Path,
    baseline_png: Path,
    *,
    max_diff_ratio: float = 0.01,
    use_external: bool = True,
) -> dict[str, Any]:
    """Compare current PNG against baseline PNG; queue for L3 VLM only on missing baseline or diff > threshold."""
    if not current_png.is_file() or current_png.stat().st_size <= 0:
        return {
            "ok": False,
            "status": "current_missing",
            "method": "stat",
            "identical": False,
            "diff_ratio": 1.0,
            "max_diff_ratio": max_diff_ratio,
            "needs_vlm_review": True,
            "reason": f"current screenshot missing or empty: {current_png}",
        }
    if not baseline_png.is_file() or baseline_png.stat().st_size <= 0:
        return {
            "ok": True,
            "status": "baseline_missing",
            "method": "stat",
            "identical": False,
            "diff_ratio": 1.0,
            "max_diff_ratio": max_diff_ratio,
            "needs_vlm_review": True,
            "reason": f"baseline screenshot missing: {baseline_png}",
        }

    cur_bytes = current_png.read_bytes()
    base_bytes = baseline_png.read_bytes()
    cur_sha = hashlib.sha256(cur_bytes).hexdigest()
    base_sha = hashlib.sha256(base_bytes).hexdigest()
    if cur_sha == base_sha:
        cur_info = parse_png_info(cur_bytes)
        dims = [cur_info["width"], cur_info["height"]] if cur_info else None
        return {
            "ok": True,
            "status": "identical",
            "method": "sha256",
            "identical": True,
            "diff_ratio": 0.0,
            "max_diff_ratio": max_diff_ratio,
            "needs_vlm_review": False,
            "current_sha256": cur_sha,
            "baseline_sha256": base_sha,
            "dimensions": dims,
            "reason": "exact byte match",
        }

    cur_info = parse_png_info(cur_bytes)
    base_info = parse_png_info(base_bytes)
    if cur_info and base_info:
        cur_dims = [cur_info["width"], cur_info["height"]]
        base_dims = [base_info["width"], base_info["height"]]
        if cur_dims != base_dims:
            return {
                "ok": True,
                "status": "dimension_mismatch",
                "method": "png_ihdr",
                "identical": False,
                "diff_ratio": 1.0,
                "max_diff_ratio": max_diff_ratio,
                "needs_vlm_review": True,
                "current_sha256": cur_sha,
                "baseline_sha256": base_sha,
                "dimensions": cur_dims,
                "baseline_dimensions": base_dims,
                "reason": f"PNG dimensions changed: {base_dims[0]}x{base_dims[1]} -> {cur_dims[0]}x{cur_dims[1]}",
            }
        if (
            cur_info["bit_depth"] == base_info["bit_depth"]
            and cur_info["color_type"] == base_info["color_type"]
            and cur_info["interlace"] == base_info["interlace"]
            and cur_info["idat_sha256"] == base_info["idat_sha256"]
        ):
            return {
                "ok": True,
                "status": "identical",
                "method": "png_idat_sha256",
                "identical": True,
                "diff_ratio": 0.0,
                "max_diff_ratio": max_diff_ratio,
                "needs_vlm_review": False,
                "current_sha256": cur_sha,
                "baseline_sha256": base_sha,
                "dimensions": cur_dims,
                "reason": "identical PNG pixel payload (metadata chunks only)",
            }

        total_pixels = cur_info["width"] * cur_info["height"]
        decoded_cur = _decode_png_pixels(cur_info)
        decoded_base = _decode_png_pixels(base_info)
        diff_ratio: float | None = None
        method = "png_idat_chunk"

        if decoded_cur is not None and decoded_base is not None and decoded_cur[1] == decoded_base[1]:
            cur_px, bpp = decoded_cur
            base_px, _ = decoded_base
            diff_pixels = 0
            for off in range(0, len(cur_px), bpp):
                if cur_px[off:off + bpp] != base_px[off:off + bpp]:
                    diff_pixels += 1
            diff_ratio = diff_pixels / float(total_pixels)
            method = "stdlib_png_pixels"
        elif use_external:
            ext = _run_external_visual_diff(current_png, baseline_png, total_pixels)
            if ext is not None:
                diff_ratio, method = ext

        if diff_ratio is None:
            try:
                cur_raw = zlib.decompress(cur_info["idat_bytes"])
                base_raw = zlib.decompress(base_info["idat_bytes"])
                diff_ratio = _chunked_byte_diff_ratio(cur_raw, base_raw)
                method = "png_scanline_chunks"
            except zlib.error:
                diff_ratio = _chunked_byte_diff_ratio(cur_info["idat_bytes"], base_info["idat_bytes"])
                method = "png_idat_chunks"

        needs_vlm = diff_ratio > max_diff_ratio
        return {
            "ok": True,
            "status": "changed" if needs_vlm else "within_threshold",
            "method": method,
            "identical": diff_ratio == 0.0,
            "diff_ratio": round(diff_ratio, 6),
            "max_diff_ratio": max_diff_ratio,
            "needs_vlm_review": needs_vlm,
            "current_sha256": cur_sha,
            "baseline_sha256": base_sha,
            "dimensions": cur_dims,
            "reason": (
                f"visual diff {diff_ratio:.4f} exceeds threshold {max_diff_ratio:.4f}"
                if needs_vlm
                else f"visual diff {diff_ratio:.4f} within threshold {max_diff_ratio:.4f}"
            ),
        }

    diff_ratio = _chunked_byte_diff_ratio(cur_bytes, base_bytes)
    needs_vlm = diff_ratio > max_diff_ratio
    return {
        "ok": True,
        "status": "changed" if needs_vlm else "within_threshold",
        "method": "raw_byte_chunks",
        "identical": False,
        "diff_ratio": round(diff_ratio, 6),
        "max_diff_ratio": max_diff_ratio,
        "needs_vlm_review": needs_vlm,
        "current_sha256": cur_sha,
        "baseline_sha256": base_sha,
        "reason": (
            f"raw byte diff {diff_ratio:.4f} exceeds threshold {max_diff_ratio:.4f}"
            if needs_vlm
            else f"raw byte diff {diff_ratio:.4f} within threshold {max_diff_ratio:.4f}"
        ),
    }


def write_vlm_queue(
    out_path: Path,
    journey: str,
    items: list[dict[str, Any]],
    *,
    total_screenshots: int = 0,
    covers_hash: str | None = None,
    tree_sha: str | None = None,
) -> Path:
    """Write compact `vlm_queue.json` listing only screenshots requiring selective L3 VLM inspection."""
    queued = [it for it in items if it.get("needs_vlm_review")]
    total = max(total_screenshots, len(items))
    doc: dict[str, Any] = {
        "schema": 1,
        "journey": journey,
        "generated_at": _utc_now_iso(),
        "tree_sha": tree_sha,
        "covers_hash": covers_hash,
        "total_screenshots": total,
        "skipped_unchanged": max(0, total - len(queued)),
        "queued_for_vlm": len(queued),
        "items": queued,
    }
    _atomic_write_json(out_path, doc)
    return out_path


# ---------------------------------------------------------------------------
# Probe Execution Engine (HTTP native + External Driver Delegation)
# ---------------------------------------------------------------------------


def _run_http_request(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body_bytes: bytes | None = None,
    timeout_s: float = 15.0,
) -> tuple[int | None, bytes, dict[str, str], str | None]:
    req = urllib.request.Request(url, data=body_bytes, headers=headers or {}, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            status = int(getattr(resp, "status", None) or resp.getcode())
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return status, resp.read(), resp_headers, None
    except urllib.error.HTTPError as exc:
        err_body = exc.read() if exc.fp is not None else b""
        resp_headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
        return int(exc.code), err_body, resp_headers, None
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return None, b"", {}, str(exc)


def _join_url(base_url: str, target: str) -> str:
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", target):
        return target
    if not base_url:
        return target
    return urljoin(base_url.rstrip("/") + "/", target.lstrip("/"))


def _run_doctor(doctor_cfg: dict[str, Any] | None, base_url: str, cwd: Path) -> dict[str, Any]:
    if not doctor_cfg:
        return {"ok": True, "detail": "no doctor check configured"}
    timeout_s = float(doctor_cfg.get("timeout_s", 10.0))
    raw_url = str(doctor_cfg.get("url") or "").strip()
    if raw_url:
        full_url = _join_url(base_url, raw_url)
        expect = doctor_cfg.get("expect_status", 200)
        allowed = set(expect) if isinstance(expect, list) else {int(expect)}
        status, _, _, err = _run_http_request(full_url, method="GET", timeout_s=timeout_s)
        if err or status not in allowed:
            return {"ok": False, "detail": f"doctor GET {full_url} failed: status={status} err={err}"}
        return {"ok": True, "detail": f"doctor GET {full_url} -> {status}"}
    cmd = str(doctor_cfg.get("cmd") or "").strip()
    if not cmd:
        return {"ok": True, "detail": "doctor check skipped"}
    try:
        proc = subprocess.run(
            cmd,
            shell=True,
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"ok": False, "detail": f"doctor command failed: {exc}"}
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        return {"ok": False, "detail": detail[:300]}
    return {"ok": True, "detail": (proc.stdout.strip() or "doctor command ok")[:200]}


def _execute_http_steps(steps: list[dict[str, Any]], base_url: str) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    last_body_text = ""

    for step in steps:
        sid = str(step["id"])
        action = str(step["action"])
        expect = str(step.get("expect") or action)
        net_failures: list[str] = []
        observed_parts: list[str] = []
        state: dict[str, Any] = {}
        ok = True

        if action in ("navigate", "assert_http"):
            raw_target = str(step.get("url") or step.get("path") or "/")
            full_url = _join_url(base_url, raw_target)
            method = str(step.get("method") or "GET").upper()
            headers = {str(k): str(v) for k, v in (step.get("headers") or {}).items()}
            body_bytes: bytes | None = None
            if "json" in step:
                body_bytes = json.dumps(step["json"]).encode("utf-8")
                headers.setdefault("Content-Type", "application/json")
            elif "body" in step and step["body"] is not None:
                body_bytes = str(step["body"]).encode("utf-8")
            timeout_s = float(step.get("timeout_s", 15.0))
            status, body, _, req_err = _run_http_request(
                full_url, method=method, headers=headers, body_bytes=body_bytes, timeout_s=timeout_s
            )
            state["url"] = full_url
            state["method"] = method
            state["status"] = status
            state["bytes"] = len(body)
            if req_err is not None or status is None:
                ok = False
                net_failures.append(f"{method} {full_url} -> error: {req_err}")
                observed_parts.append(f"request failed: {req_err}")
            else:
                last_body_text = body.decode("utf-8", errors="replace")
                observed_parts.append(f"{method} {full_url} -> {status} ({len(body)}B)")
                expect_status = step.get("expect_status", 200)
                allowed = set(expect_status) if isinstance(expect_status, list) else {int(expect_status)}
                if status not in allowed:
                    ok = False
                    net_failures.append(f"{method} {full_url} -> {status} (expected {sorted(allowed)})")
                exp_contains = step.get("expect_contains")
                if exp_contains is not None:
                    needles = exp_contains if isinstance(exp_contains, list) else [str(exp_contains)]
                    for needle in needles:
                        if str(needle) not in last_body_text:
                            ok = False
                            observed_parts.append(f"missing substring {needle!r}")
                exp_keys = step.get("expect_json_keys")
                if isinstance(exp_keys, list) and exp_keys:
                    try:
                        parsed = json.loads(last_body_text)
                    except json.JSONDecodeError as exc:
                        ok = False
                        observed_parts.append(f"response is not JSON: {exc}")
                    else:
                        if not isinstance(parsed, dict):
                            ok = False
                            observed_parts.append("JSON root is not an object")
                        else:
                            missing = [k for k in exp_keys if k not in parsed]
                            if missing:
                                ok = False
                                observed_parts.append(f"missing JSON keys {missing}")
        elif action == "assert_dom":
            needle = str(step.get("expect_text") or step.get("selector") or "").strip()
            if needle and needle not in last_body_text:
                ok = False
                observed_parts.append(f"HTML missing expected text/token {needle!r}")
            else:
                observed_parts.append(f"HTML contains {needle!r}" if needle else "HTML body checked")
        else:
            ok = False
            observed_parts.append(f"action `{action}` requires browser/GUI driver (not `http`)")

        step_rec: dict[str, Any] = {
            "id": sid,
            "action": action,
            "expect": expect,
            "observed": "; ".join(observed_parts),
            "verdict": "pass" if ok else "fail",
            "screenshot": str(step.get("screenshot") or ""),
            "console_errors": [],
            "network_failures": net_failures,
            "state": state,
        }
        l1_errs = evaluate_l1_invariants(step_rec)
        if l1_errs:
            step_rec["l1_violations"] = l1_errs
            step_rec["verdict"] = "fail"
        results.append(step_rec)

    return results


def _resolve_external_driver_cmd(driver: str, spec: dict[str, Any], override: str | None) -> str | None:
    if override and override.strip():
        return override.strip()
    spec_cmd = spec.get("driver_cmd")
    if isinstance(spec_cmd, list) and spec_cmd:
        return " ".join(shlex.quote(str(x)) for x in spec_cmd)
    if isinstance(spec_cmd, str) and spec_cmd.strip():
        return spec_cmd.strip()
    env_specific = f"DEVLOOP_PROBE_{driver.upper().replace('-', '_')}_CMD"
    for key in (env_specific, "DEVLOOP_PROBE_DRIVER_CMD"):
        val = (os.environ.get(key) or "").strip()
        if val:
            return val
    return None


def _execute_external_driver(
    cmd: str,
    spec: dict[str, Any],
    *,
    repo_root: Path,
    out_dir: Path,
    base_url: str,
    timeout_s: int = 120,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    out_dir.mkdir(parents=True, exist_ok=True)
    spec_text = json.dumps(spec, ensure_ascii=False, indent=2)
    with tempfile.NamedTemporaryFile("w", prefix="devloop-probe-spec-", suffix=".json", encoding="utf-8", delete=False) as tf:
        tf.write(spec_text)
        spec_file = Path(tf.name)
    try:
        env = {
            **os.environ,
            "DEVLOOP_PROBE_SPEC_FILE": str(spec_file),
            "DEVLOOP_PROBE_OUT_DIR": str(out_dir),
            "DEVLOOP_PROBE_BASE_URL": base_url,
            "DEVLOOP_PROBE_JOURNEY": str(spec["journey"]),
        }
        try:
            proc = subprocess.run(
                cmd,
                shell=True,
                cwd=str(repo_root),
                env=env,
                input=spec_text,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {"ok": False, "detail": f"external driver execution failed: {exc}"}, [], []
    finally:
        try:
            spec_file.unlink()
        except OSError:
            pass

    if proc.returncode == EX_TEMPFAIL:
        detail = (proc.stderr or proc.stdout or "external driver returned EX_TEMPFAIL").strip()
        return {"ok": False, "detail": detail[:300]}, [], []
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        detail = (proc.stderr or f"invalid driver JSON stdout: {exc}").strip()
        return {"ok": False, "detail": detail[:300]}, [], []
    if not isinstance(payload, dict):
        return {"ok": False, "detail": "external driver stdout must be a JSON object"}, [], []

    doctor = payload.get("doctor")
    if not isinstance(doctor, dict) or not isinstance(doctor.get("ok"), bool):
        doctor = {"ok": proc.returncode == 0, "detail": (proc.stderr.strip() or "external driver completed")[:200]}

    raw_steps = payload.get("steps")
    steps: list[dict[str, Any]] = []
    if isinstance(raw_steps, list):
        for idx, st_item in enumerate(raw_steps, 1):
            if not isinstance(st_item, dict):
                continue
            item = dict(st_item)
            item.setdefault("id", f"S{idx}")
            item.setdefault("console_errors", [])
            item.setdefault("network_failures", [])
            item.setdefault("verdict", "pass")
            l1_errs = evaluate_l1_invariants(item)
            if l1_errs:
                item["l1_violations"] = l1_errs
                item["verdict"] = "fail"
            steps.append(item)

    raw_ideas = payload.get("ux_ideas")
    ux_ideas = [x for x in raw_ideas if isinstance(x, dict)] if isinstance(raw_ideas, list) else []
    return doctor, steps, ux_ideas


def _start_launch_server(
    launch_cfg: dict[str, Any],
    repo_root: Path,
    repo_name: str,
    *,
    pool_dir: Path | None = None,
) -> tuple[str | None, subprocess.Popen[Any] | None, bool, str | None]:
    warm_key = str(launch_cfg.get("warm_key") or "").strip()
    if warm_key:
        existing = get_warm_entry(repo_name, warm_key, pool_dir=pool_dir)
        if existing is not None:
            endpoint = str(existing.get("endpoint") or "").strip()
            return endpoint or None, None, True, None

    cmd = str(launch_cfg.get("cmd") or "").strip()
    if not cmd:
        return None, None, False, "launch config missing `cmd`"

    cwd_raw = str(launch_cfg.get("cwd") or "").strip()
    launch_cwd = (repo_root / cwd_raw).resolve() if cwd_raw else repo_root
    extra_env = {str(k): str(v) for k, v in (launch_cfg.get("env") or {}).items()} if isinstance(launch_cfg.get("env"), dict) else {}
    proc = subprocess.Popen(
        cmd,
        shell=True,
        cwd=str(launch_cwd),
        env={**os.environ, **extra_env},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )

    host = str(launch_cfg.get("host") or "127.0.0.1")
    port = int(launch_cfg["port"]) if isinstance(launch_cfg.get("port"), int) else 0
    ready_url = str(launch_cfg.get("ready_url") or "").strip() or None
    endpoint = str(launch_cfg.get("endpoint") or "").strip()
    if not endpoint and port > 0:
        endpoint = f"http://{host}:{port}"
    if port <= 0 and ready_url:
        parsed = urlsplit(ready_url)
        if parsed.hostname:
            host = parsed.hostname
        if parsed.port:
            port = parsed.port
        if not endpoint and parsed.scheme and parsed.netloc:
            endpoint = f"{parsed.scheme}://{parsed.netloc}"

    timeout_s = float(launch_cfg.get("startup_timeout_s", 15.0))
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return None, None, False, f"launch process exited early with code {proc.returncode}"
        if (port > 0 or ready_url) and probe_port_health(host, port, health_url=ready_url, timeout_s=0.5):
            if warm_key:
                register_warm_entry(
                    repo_name,
                    warm_key,
                    {
                        "kind": str(launch_cfg.get("kind") or "server"),
                        "pid": proc.pid,
                        "host": host,
                        "port": port,
                        "endpoint": endpoint,
                        "health_url": ready_url or "",
                    },
                    pool_dir=pool_dir,
                )
            return endpoint or None, proc, False, None
        if port <= 0 and not ready_url:
            return endpoint or None, proc, False, None
        time.sleep(0.1)

    _terminate_proc(proc)
    return None, None, False, f"launch process did not become ready within {timeout_s}s"


def _terminate_proc(proc: subprocess.Popen[Any] | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        proc.terminate()
    try:
        proc.wait(timeout=3.0)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()


def _has_symlink_under(root: Path, rel_path: Path) -> bool:
    cur = root
    for part in rel_path.parts:
        cur = cur / part
        if cur.is_symlink():
            return True
    return False


def _resolve_spec_baseline_dir(
    spec_baseline: Any,
    *,
    resolved_root: Path,
    ev_root: Path,
    repo_name: str,
    journey: str,
) -> tuple[Path | None, str | None]:
    if not spec_baseline:
        return ev_root / repo_name / "baselines" / journey, None
    raw = str(spec_baseline).strip()
    if not raw or "\0" in raw:
        return None, f"invalid baseline_dir: {spec_baseline!r}"
    cand = Path(raw).expanduser()
    resolved = cand.resolve() if cand.is_absolute() else (resolved_root / cand).resolve()
    allowed_roots = (resolved_root.resolve(), (ev_root / repo_name).resolve())
    for allowed in allowed_roots:
        try:
            resolved.relative_to(allowed)
            return resolved, None
        except ValueError:
            continue
    return None, f"spec baseline_dir {raw!r} escapes repository and evidence roots (pass CLI --baseline-dir to override)"


def _mirror_evidence_dir(src_dir: Path, dst_dir: Path) -> None:
    src_resolved = src_dir.resolve()
    dst_resolved = dst_dir.resolve()
    if src_resolved == dst_resolved:
        return
    if dst_dir.is_symlink():
        raise OSError(f"refusing to mirror evidence into symlink {dst_dir}")
    dst_dir.mkdir(parents=True, exist_ok=True)

    # Collect valid non-symlink source files first.
    valid_rels: set[Path] = set()
    for item in src_dir.rglob("*"):
        if item.is_symlink() or not item.is_file():
            continue
        rel = item.relative_to(src_dir)
        if _has_symlink_under(src_dir, rel):
            continue
        try:
            item.resolve().relative_to(src_resolved)
        except ValueError:
            continue
        valid_rels.add(rel)

    # Remove stale files in dst_dir that are not in the new evidence set.
    for existing in list(dst_dir.rglob("*")):
        if existing.is_symlink() or existing.is_file():
            rel = existing.relative_to(dst_dir)
            if rel not in valid_rels:
                existing.unlink()

    # Copy non-report files atomically first, then report.json last so readers never see partial state.
    ordered = sorted(valid_rels, key=lambda r: (r.as_posix() == "report.json", r.as_posix()))
    for rel in ordered:
        if _has_symlink_under(dst_dir, rel):
            raise OSError(f"refusing to write through symlink under {dst_dir}: {rel}")
        target = dst_dir / rel
        _devloop_store.atomic_copy_file(src_dir / rel, target)


def run_probe(
    repo_root: Path,
    journey: str,
    *,
    evidence_root: Path | None = None,
    baseline_dir: Path | None = None,
    driver_cmd: str | None = None,
    pool_dir: Path | None = None,
    update_baseline: bool = False,
) -> tuple[int, dict[str, Any]]:
    """Run declarative journey probe, enforce L1/L2 visual oracle, write validated dual-path report.json."""
    resolved_root, repo_name, is_git = verify_report.resolve_repo_info(str(repo_root))
    spec, spec_errs = load_probe_spec(resolved_root, journey)
    if spec_errs or spec is None:
        return 1, {"ok": False, "exit_code": 1, "journey": journey, "repo": repo_name, "errors": spec_errs}

    tree_sha: str
    if is_git:
        computed_tree, terr = verify_report.compute_worktree_tree(resolved_root)
        if terr or not computed_tree:
            return 1, {"ok": False, "exit_code": 1, "journey": journey, "repo": repo_name, "errors": [terr or "git tree failed"]}
        tree_sha = computed_tree
    else:
        tree_sha = "nogit"

    covers = list(spec.get("covers") or [])
    covers_hash: str | None = None
    if is_git and covers:
        ch, ch_err = verify_report.compute_covers_hash(resolved_root, covers, tree_sha=tree_sha)
        if not ch_err and ch:
            covers_hash = ch

    ev_root = evidence_root.expanduser().resolve() if evidence_root is not None else verify_report.resolve_evidence_root(None)
    tree_dir = ev_root / repo_name / tree_sha / journey
    covers_dir = (ev_root / repo_name / f"covers-{covers_hash}" / journey) if covers_hash else None
    tree_dir.mkdir(parents=True, exist_ok=True)

    if baseline_dir is not None:
        base_dir_cfg = baseline_dir.expanduser().resolve()
    else:
        resolved_base, base_err = _resolve_spec_baseline_dir(
            spec.get("baseline_dir"),
            resolved_root=resolved_root,
            ev_root=ev_root,
            repo_name=repo_name,
            journey=journey,
        )
        if base_err or resolved_base is None:
            return 1, {"ok": False, "exit_code": 1, "journey": journey, "repo": repo_name, "errors": [base_err or "invalid baseline_dir"]}
        base_dir_cfg = resolved_base
    base_url = str(spec.get("base_url") or "")
    launched_proc: subprocess.Popen[Any] | None = None
    warm_pool_hit = False
    keep_warm = bool((spec.get("cleanup") or {}).get("keep_warm")) or bool((spec.get("launch") or {}).get("warm_key"))

    try:
        if spec.get("launch"):
            endpoint, launched_proc, warm_pool_hit, lerr = _start_launch_server(
                spec["launch"], resolved_root, repo_name, pool_dir=pool_dir
            )
            if lerr:
                doctor_res = {"ok": False, "detail": lerr}
                report = {
                    "schema": 1,
                    "journey": journey,
                    "tier": spec["tier"],
                    "driver": spec["driver"],
                    "tree_sha": tree_sha,
                    "covers_hash": covers_hash,
                    "covers": covers,
                    "generated_at": _utc_now_iso(),
                    "doctor": doctor_res,
                    "steps": [],
                    "ux_ideas": [],
                }
                _atomic_write_json(tree_dir / "report.json", report)
                return EX_TEMPFAIL, {
                    "ok": False,
                    "exit_code": EX_TEMPFAIL,
                    "status": "doctor_failed",
                    "journey": journey,
                    "repo": repo_name,
                    "tree_sha": tree_sha,
                    "covers_hash": covers_hash,
                    "doctor": doctor_res,
                    "report_path": str(tree_dir / "report.json"),
                }
            if endpoint and not base_url:
                base_url = endpoint

        doctor_res = _run_doctor(spec.get("doctor"), base_url, resolved_root)
        step_results: list[dict[str, Any]] = []
        ux_ideas: list[dict[str, Any]] = []

        if doctor_res.get("ok"):
            if spec["driver"] == "http":
                step_results = _execute_http_steps(spec["steps"], base_url)
            else:
                ext_cmd = _resolve_external_driver_cmd(spec["driver"], spec, driver_cmd)
                if not ext_cmd:
                    doctor_res = {
                        "ok": False,
                        "detail": f"driver `{spec['driver']}` command not configured (pass --driver-cmd or set DEVLOOP_PROBE_DRIVER_CMD)",
                    }
                else:
                    doctor_res, step_results, ux_ideas = _execute_external_driver(
                        ext_cmd,
                        spec,
                        repo_root=resolved_root,
                        out_dir=tree_dir,
                        base_url=base_url,
                    )

        # L2 Visual Diff Filter + Compact VLM Queue
        visual_items: list[dict[str, Any]] = []
        max_diff = float(spec.get("max_diff_ratio", 0.01))
        for st_item in step_results:
            shot_rel = str(st_item.get("screenshot") or "").strip()
            if not shot_rel or not _is_safe_rel_path(shot_rel):
                continue
            cur_shot = tree_dir / shot_rel
            base_shot = base_dir_cfg / shot_rel
            cur_rel_p = Path(shot_rel)
            if _has_symlink_under(tree_dir, cur_rel_p) or _has_symlink_under(base_dir_cfg, cur_rel_p):
                visual_items.append({
                    "step_id": st_item.get("id"),
                    "screenshot": shot_rel,
                    "baseline": str(base_shot),
                    "ok": False,
                    "status": "symlink_rejected",
                    "needs_vlm_review": True,
                    "reason": "symlinked screenshot or baseline path rejected",
                })
                continue
            if update_baseline and cur_shot.is_file():
                _devloop_store.atomic_copy_file(cur_shot, base_shot)
            diff_res = compare_visual_baseline(cur_shot, base_shot, max_diff_ratio=max_diff)
            visual_items.append({
                "step_id": st_item.get("id"),
                "screenshot": shot_rel,
                "baseline": str(base_shot),
                **diff_res,
            })

        vlm_queue_path = write_vlm_queue(
            tree_dir / "vlm_queue.json",
            journey,
            visual_items,
            total_screenshots=len(visual_items),
            covers_hash=covers_hash,
            tree_sha=tree_sha,
        )
        queued_count = sum(1 for x in visual_items if x.get("needs_vlm_review"))

        report = {
            "schema": 1,
            "journey": journey,
            "tier": spec["tier"],
            "driver": spec["driver"],
            "tree_sha": tree_sha,
            "covers_hash": covers_hash,
            "covers": covers,
            "generated_at": _utc_now_iso(),
            "doctor": doctor_res,
            "steps": step_results,
            "ux_ideas": ux_ideas,
            "visual_diff": {
                "total_screenshots": len(visual_items),
                "queued_for_vlm": queued_count,
                "skipped_unchanged": len(visual_items) - queued_count,
                "vlm_queue": "vlm_queue.json",
            },
        }
        _atomic_write_json(tree_dir / "report.json", report)

        check_rc, check_out = verify_report.check_report(
            str(resolved_root),
            journey,
            evidence_root_arg=str(ev_root),
            tree_arg=tree_sha,
            require_steps=len(spec["steps"]),
        )
        # Only mirror evidence into `covers-<hash>` on passing runs so transient EX_TEMPFAIL
        # or failed probes never poison a valid cached covers-hash report.
        if check_rc == 0 and covers_dir is not None:
            _mirror_evidence_dir(tree_dir, covers_dir)
        out: dict[str, Any] = {
            "ok": check_rc == 0,
            "exit_code": check_rc,
            "journey": journey,
            "repo": repo_name,
            "driver": spec["driver"],
            "tree_sha": tree_sha,
            "covers_hash": covers_hash,
            "warm_pool_hit": warm_pool_hit,
            "report_path": str(tree_dir / "report.json"),
            "covers_report_path": str(covers_dir / "report.json") if covers_dir is not None else None,
            "vlm_queue_path": str(vlm_queue_path),
            "visual_diff": report["visual_diff"],
            "validation": check_out,
        }
        if not doctor_res.get("ok"):
            out["status"] = "doctor_failed"
            out["doctor"] = doctor_res
        return check_rc, out
    finally:
        if launched_proc is not None and not keep_warm:
            _terminate_proc(launched_proc)
        cleanup_cmd = str((spec.get("cleanup") or {}).get("cmd") or "").strip()
        if cleanup_cmd:
            try:
                subprocess.run(
                    cleanup_cmd,
                    shell=True,
                    cwd=str(resolved_root),
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                pass


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="python3 -m devloop.probe",
        description="Executable Living Probe runner, warm pool manager, and L1/L2 visual oracle.",
    )
    sub = ap.add_subparsers(dest="subcmd", required=True)

    p_run = sub.add_parser("run", help="Run declarative probe for <journey> and emit validated report.json.")
    p_run.add_argument("journey", help="Feature Map journey slug.")
    p_run.add_argument("--repo", default=".", help="Repository path (default: .).")
    p_run.add_argument("--evidence-root", default=None, help="Override evidence root directory.")
    p_run.add_argument("--baseline-dir", default=None, help="Override L2 baseline screenshot directory.")
    p_run.add_argument("--driver-cmd", default=None, help="External driver command override.")
    p_run.add_argument("--pool-dir", default=None, help="Override warm pool registry directory.")
    p_run.add_argument("--update-baseline", action="store_true", help="Copy captured screenshots into baseline dir.")

    p_val = sub.add_parser("validate", help="Validate declarative journey probe spec.")
    p_val.add_argument("journey", help="Feature Map journey slug.")
    p_val.add_argument("--repo", default=".", help="Repository path (default: .).")

    p_diff = sub.add_parser("diff", help="Run L2 baseline visual diff filter between two PNGs.")
    p_diff.add_argument("current_png", help="Path to current screenshot PNG.")
    p_diff.add_argument("baseline_png", help="Path to baseline screenshot PNG.")
    p_diff.add_argument("--max-diff-ratio", type=float, default=0.01, help="Max allowed diff ratio (default: 0.01).")
    p_diff.add_argument("--queue-out", default=None, help="Optional path to write compact vlm_queue.json.")

    p_pool = sub.add_parser("pool-status", help="Inspect or evict stale entries in the warm pool registry.")
    p_pool.add_argument("--repo", default=".", help="Repository path (default: .).")
    p_pool.add_argument("--pool-dir", default=None, help="Override warm pool registry directory.")
    p_pool.add_argument("--evict", action="store_true", help="Probe entries and atomically evict stale ones.")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.subcmd == "run":
        rc, out = run_probe(
            Path(args.repo),
            args.journey,
            evidence_root=Path(args.evidence_root) if args.evidence_root else None,
            baseline_dir=Path(args.baseline_dir) if args.baseline_dir else None,
            driver_cmd=args.driver_cmd,
            pool_dir=Path(args.pool_dir) if args.pool_dir else None,
            update_baseline=bool(args.update_baseline),
        )
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return rc
    if args.subcmd == "validate":
        repo_root, _, _ = verify_report.resolve_repo_info(args.repo)
        spec, errs = load_probe_spec(repo_root, args.journey)
        ok = not errs and spec is not None
        print(json.dumps({"ok": ok, "spec": spec, "errors": errs}, ensure_ascii=False, indent=2))
        return 0 if ok else 1
    if args.subcmd == "diff":
        cur = Path(args.current_png).expanduser().resolve()
        base = Path(args.baseline_png).expanduser().resolve()
        res = compare_visual_baseline(cur, base, max_diff_ratio=float(args.max_diff_ratio))
        if args.queue_out:
            write_vlm_queue(
                Path(args.queue_out).expanduser().resolve(),
                journey=cur.stem,
                items=[{"step_id": cur.stem, "screenshot": str(cur), "baseline": str(base), **res}],
                total_screenshots=1,
            )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1
    _, repo_name, _ = verify_report.resolve_repo_info(args.repo)
    pdir = Path(args.pool_dir) if args.pool_dir else None
    if args.evict:
        live, evicted = evict_stale_entries(repo_name, pool_dir=pdir)
        print(json.dumps({"ok": True, "repo": repo_name, "live": live, "evicted": evicted}, ensure_ascii=False, indent=2))
        return 0
    pool = load_warm_pool(repo_name, pool_dir=pdir)
    print(json.dumps({"ok": True, "repo": repo_name, "pool": pool}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
