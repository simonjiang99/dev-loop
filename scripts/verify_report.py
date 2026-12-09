#!/usr/bin/env python3
"""Universal Tier B verification report validator, UX ideas sync, and Feature Map anti-drift linter.

Runs under Python 3.9+ with stdlib only.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Iterable

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from devloop.store import SNAP_EXCLUDE_PATHS

EX_TEMPFAIL = 75
DEFAULT_EVIDENCE_ROOT = Path.home() / ".local" / "state" / "devloop" / "evidence"
VALID_TIERS = ("A", "B")
VALID_DRIVERS = ("ego-browser", "orca-browser", "playwright", "curl", "http", "canvas", "wechatide", "agent-desktop")
REQUIRED_HEADINGS = ("Launch", "Doctor", "Drive", "Evidence", "Cleanup", "Gotchas", "Ideas")
LOCKFILE_GLOBS = (
    "**/package-lock.json",
    "**/pnpm-lock.yaml",
    "**/yarn.lock",
    "**/bun.lock",
    "**/bun.lockb",
    "**/poetry.lock",
    "**/uv.lock",
    "**/Pipfile.lock",
    "**/requirements.lock",
    "**/Cargo.lock",
    "**/go.sum",
    "**/Gemfile.lock",
    "**/composer.lock",
    "**/Package.resolved",
    "**/flake.lock",
)

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_H2_RE = re.compile(r"^##\s+(.+?)\s*#*\s*$")
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_DRIVE_STEP_RE = re.compile(r"^ ?\d+[.)]\s+\S")
_DATE_PREFIX_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")
_IDEA_LINE_RE = re.compile(r"^\s*-\s+\[\d{4}-\d{2}-\d{2}\]\s+\(([^)·]+?)\s*·\s*([^)]+?)\)\s+(.+?)\s+->\s+.*$")
_GLOB_TOK = re.compile(r"\*\*/|/\*\*|\*\*|\*|\?|[^*?]+")
_GLOB_MAP = {"**/": "(?:.*/)?", "/**": "(?:/.*)?", "**": ".*", "*": "[^/]*", "?": "[^/]"}


def _norm_ws(text: str) -> str:
    return " ".join(text.split())


def _is_clean_slug(value: str) -> bool:
    return bool(_SLUG_RE.fullmatch(value))


def _is_clean_tree_sha(value: str) -> bool:
    if not value or "/" in value or "\\" in value or "\0" in value:
        return False
    return value not in (".", "..") and ".." not in value


def _git_run(cwd: Path, args: list[str], env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    merged_env = {**os.environ, **env} if env else None
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=merged_env,
        text=True,
        capture_output=True,
        check=False,
    )


def _git_stdout(cwd: Path, *args: str) -> str | None:
    res = _git_run(cwd, list(args))
    if res.returncode != 0:
        return None
    return res.stdout.strip()


def resolve_repo_info(repo_arg: str) -> tuple[Path, str, bool]:
    """Return (repo_root, repo_name, is_git_repo). Resolves linked worktrees to the common repo name."""
    start = Path(repo_arg).resolve()
    top = _git_stdout(start, "rev-parse", "--show-toplevel")
    if not top:
        return start, start.name, False
    repo_root = Path(top).resolve()
    common = _git_stdout(repo_root, "rev-parse", "--git-common-dir")
    if common:
        raw_common = Path(common)
        common_path = (raw_common if raw_common.is_absolute() else repo_root / raw_common).resolve()
        if common_path.name == ".git":
            return repo_root, common_path.parent.name, True
    return repo_root, repo_root.name, True


def compute_worktree_tree(repo_root: Path) -> tuple[str | None, str | None]:
    """Compute candidate tree SHA matching dev-loop's snap_tree semantics (HEAD when clean, temp index when dirty)."""
    head_tree = _git_stdout(repo_root, "rev-parse", "HEAD^{tree}")
    with tempfile.TemporaryDirectory(prefix="verify-report-idx-") as tmp:
        env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
        if head_tree:
            r_read = _git_run(repo_root, ["read-tree", "HEAD"], env=env)
            if r_read.returncode != 0:
                return None, f"git read-tree HEAD failed: {r_read.stderr.strip()}"
        r_add = _git_run(repo_root, ["add", "-A", "--", "."], env=env)
        if r_add.returncode != 0:
            return None, f"git add -A failed: {r_add.stderr.strip()}"
        if head_tree:
            reset_cmd = ["reset", "-q", "HEAD", "--", *(f":(literal){p}" for p in SNAP_EXCLUDE_PATHS)]
            r_reset = _git_run(repo_root, reset_cmd, env=env)
            if r_reset.returncode != 0:
                return None, f"git reset excludes failed: {r_reset.stderr.strip()}"
        if not head_tree:
            rm_cmd = ["rm", "-rf", "--cached", "--ignore-unmatch", "-q", "--", *SNAP_EXCLUDE_PATHS]
            _git_run(repo_root, rm_cmd, env=env)
        r_tree = _git_run(repo_root, ["write-tree"], env=env)
        if r_tree.returncode != 0:
            return None, f"git write-tree failed: {r_tree.stderr.strip()}"
        return r_tree.stdout.strip(), None


def _normalize_covers(covers: Iterable[str]) -> list[str]:
    out: list[str] = []
    for raw in covers:
        if not isinstance(raw, str):
            continue
        g = raw.strip().replace("\\", "/")
        while g.startswith("./"):
            g = g[2:]
        if g and g not in out:
            out.append(g)
    return sorted(out)


def compute_covers_hash(
    repo_root: Path,
    covers: Iterable[str],
    *,
    tree_sha: str | None = None,
) -> tuple[str | None, str | None]:
    """Compute Merkle hash over candidate-tree blobs matching `covers` globs plus present lockfiles."""
    norm_covers = _normalize_covers(covers)
    if not norm_covers:
        return None, "covers globs must be non-empty"
    target_tree = tree_sha
    if not target_tree:
        target_tree, terr = compute_worktree_tree(repo_root)
        if terr or not target_tree:
            return None, terr or "failed to compute git tree SHA"
    res = _git_run(repo_root, ["ls-tree", "-r", "-z", target_tree])
    if res.returncode != 0:
        return None, f"git ls-tree failed: {res.stderr.strip()}"
    entries: dict[str, tuple[str, str]] = {}
    for item in res.stdout.split("\0"):
        if not item or "\t" not in item:
            continue
        meta_part, rel_path = item.split("\t", 1)
        parts = meta_part.split(" ", 2)
        if len(parts) != 3:
            continue
        mode, _, obj_sha = parts
        entries[rel_path.replace("\\", "/")] = (mode, obj_sha)
    all_paths = sorted(entries)
    matched = sorted(set(match_globs(all_paths, norm_covers)) | set(match_globs(all_paths, LOCKFILE_GLOBS)))
    digest = hashlib.sha256()
    digest.update(b"covers-v1\0")
    for glob_pat in norm_covers:
        digest.update(glob_pat.encode("utf-8"))
        digest.update(b"\0")
    digest.update(b"\n")
    for rel_path in matched:
        mode, obj_sha = entries[rel_path]
        digest.update(f"{mode} {obj_sha} {rel_path}\n".encode("utf-8"))
    return digest.hexdigest()[:24], None


def resolve_evidence_root(cli_root: str | None) -> Path:
    raw = cli_root or os.environ.get("DEVLOOP_EVIDENCE_ROOT") or str(DEFAULT_EVIDENCE_ROOT)
    return Path(raw).expanduser().resolve()


def match_globs(files: Iterable[str], globs: Iterable[str]) -> list[str]:
    rxs: list[re.Pattern[str]] = []
    for raw_g in globs:
        g = raw_g.strip().replace("\\", "/")
        while g.startswith("./"):
            g = g[2:]
        if not g:
            continue
        pat = "^" + _GLOB_TOK.sub(lambda m: _GLOB_MAP.get(m.group(0), re.escape(m.group(0))), g) + "$"
        rxs.append(re.compile(pat))
    return sorted({f.replace("\\", "/") for f in files if any(rx.match(f.replace("\\", "/")) for rx in rxs)})


def _list_repo_files(repo_root: Path, is_git: bool) -> list[str]:
    if is_git:
        res = _git_run(repo_root, ["ls-files", "-co", "--exclude-standard", "-z"])
        if res.returncode == 0:
            return sorted(p for p in res.stdout.split("\0") if p and (repo_root / p).is_file())
    out: list[str] = []
    for root, dirs, files in os.walk(repo_root):
        dirs[:] = [d for d in dirs if d != ".git"]
        base = Path(root)
        for fname in files:
            p = base / fname
            if p.is_file():
                out.append(p.relative_to(repo_root).as_posix())
    return sorted(out)


def _strip_yaml_comment(raw: str) -> str:
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(raw):
        if escaped:
            escaped = False
            continue
        if in_double and ch == "\\":
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            continue
        if ch == "#" and not in_single and not in_double and (idx == 0 or raw[idx - 1].isspace()):
            return raw[:idx].strip()
    return raw.strip()


def _unquote_yaml(val: str) -> str:
    s = val.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        return s[1:-1]
    return s


def _parse_inline_list(val: str) -> list[str]:
    inner = val[1:-1].strip()
    if not inner:
        return []
    items: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    for ch in inner:
        if ch == "'" and not in_double:
            in_single = not in_single
            buf.append(ch)
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            buf.append(ch)
            continue
        if ch == "," and not in_single and not in_double:
            item = _unquote_yaml("".join(buf))
            if item:
                items.append(item)
            buf = []
            continue
        buf.append(ch)
    tail = _unquote_yaml("".join(buf))
    if tail:
        items.append(tail)
    return items


def _scan_h2_sections(lines: list[str]) -> list[tuple[str, int, int]]:
    """Return [(heading_title, start_line_idx, end_line_idx)] for level-2 headings outside code fences."""
    found: list[tuple[str, int]] = []
    fence_char = ""
    fence_len = 0
    for idx, line in enumerate(lines):
        fm = _FENCE_RE.match(line)
        if fm:
            marker = fm.group(1)
            if not fence_char:
                fence_char, fence_len = marker[0], len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len and not line[fm.end():].strip():
                fence_char, fence_len = "", 0
            continue
        if fence_char:
            continue
        hm = _H2_RE.match(line)
        if hm:
            found.append((hm.group(1).strip(), idx))
    return [
        (title, start, found[i + 1][1] if i + 1 < len(found) else len(lines))
        for i, (title, start) in enumerate(found)
    ]


def _count_drive_steps(section_lines: list[str]) -> int:
    count = 0
    fence_char = ""
    fence_len = 0
    for line in section_lines:
        fm = _FENCE_RE.match(line)
        if fm:
            marker = fm.group(1)
            if not fence_char:
                fence_char, fence_len = marker[0], len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len and not line[fm.end():].strip():
                fence_char, fence_len = "", 0
            continue
        if fence_char:
            continue
        if _DRIVE_STEP_RE.match(line):
            count += 1
    return count


def parse_feature_map(text: str) -> tuple[dict[str, Any] | None, dict[str, list[str]], int, list[str]]:
    """Parse Feature Map front-matter, level-2 headings, and ## Drive numbered step count."""
    lines = text.lstrip("\ufeff").splitlines()
    if not lines or lines[0].strip() != "---":
        return None, {}, 0, ["missing YAML front-matter opening `---`"]
    end_idx = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if end_idx is None:
        return None, {}, 0, ["missing YAML front-matter closing `---`"]

    meta: dict[str, Any] = {}
    errs: list[str] = []
    current_list_key: str | None = None
    for lineno, line in enumerate(lines[1:end_idx], 2):
        cleaned = _strip_yaml_comment(line)
        if not cleaned:
            continue
        if cleaned == "-" or cleaned.startswith("- "):
            if current_list_key is None:
                errs.append(f"front-matter line {lineno}: list item without parent key")
                continue
            item = _unquote_yaml(cleaned[1:].strip())
            if not item:
                errs.append(f"front-matter line {lineno}: empty list item under `{current_list_key}`")
                continue
            meta[current_list_key].append(item)
            continue
        if ":" not in cleaned:
            errs.append(f"front-matter line {lineno}: expected `key: value`")
            continue
        key, _, rest = cleaned.partition(":")
        key = key.strip()
        val = rest.strip()
        if not key:
            errs.append(f"front-matter line {lineno}: empty key")
            continue
        if not val:
            meta[key] = []
            current_list_key = key
            continue
        current_list_key = None
        if val.startswith("[") and val.endswith("]"):
            meta[key] = _parse_inline_list(val)
            continue
        meta[key] = _unquote_yaml(val)

    body_lines = lines[end_idx + 1:]
    sections = {title: body_lines[start + 1:end] for title, start, end in _scan_h2_sections(body_lines)}
    return meta, sections, _count_drive_steps(sections.get("Drive", [])), errs


def _has_symlink_segment(base: Path, rel_segments: Iterable[str]) -> bool:
    cur = base
    for seg in rel_segments:
        cur = cur / seg
        if cur.is_symlink():
            return True
    return False


def _safe_report_file(report_dir: Path, rel: str) -> tuple[Path | None, str | None]:
    if not isinstance(rel, str) or not rel.strip():
        return None, "empty relative path"
    if rel.startswith("/") or "\\" in rel or "\0" in rel:
        return None, f"path must be relative inside report dir: {rel!r}"
    segs = rel.split("/")
    if any(seg in ("", ".", "..") for seg in segs):
        return None, f"path traversal rejected: {rel!r}"
    if _has_symlink_segment(report_dir, segs):
        return None, f"symlink rejected: {rel!r}"
    candidate = report_dir.joinpath(*segs)
    root_resolved = report_dir.resolve()
    try:
        resolved = candidate.resolve()
    except OSError as exc:
        return None, f"cannot resolve {rel!r}: {exc}"
    if not resolved.is_relative_to(root_resolved):
        return None, f"path escapes report dir: {rel!r}"
    if not candidate.is_file():
        return None, f"missing file: {rel!r}"
    if candidate.stat().st_size <= 0:
        return None, f"empty file: {rel!r}"
    return candidate, None


def _load_feature_map_covers(repo_root: Path, journey: str) -> list[str] | None:
    fm_path = repo_root / "features" / f"{journey}.md"
    if not fm_path.is_file():
        return None
    try:
        meta, _, _, _ = parse_feature_map(fm_path.read_text(encoding="utf-8"))
    except OSError:
        return None
    if not isinstance(meta, dict):
        return None
    raw_covers = meta.get("covers")
    if not isinstance(raw_covers, list):
        return None
    norm = _normalize_covers(raw_covers)
    return norm or None


def _is_git_tree_object(repo_root: Path, ref: str) -> bool:
    return _git_stdout(repo_root, "cat-file", "-t", ref) == "tree"


def _resolve_min_steps(repo_root: Path, journey: str, require_steps: int | None) -> int:
    if require_steps is not None:
        return max(1, require_steps)
    fm_path = repo_root / "features" / f"{journey}.md"
    if not fm_path.is_file():
        return 1
    try:
        _, _, drive_steps, _ = parse_feature_map(fm_path.read_text(encoding="utf-8"))
    except OSError:
        return 1
    return max(1, drive_steps)


def _format_idea_line(idea: dict[str, Any], date_str: str) -> tuple[str | None, tuple[str, str] | None, str | None]:
    if not isinstance(idea, dict):
        return None, None, "ux_ideas entry must be an object"
    step = _norm_ws(str(idea.get("step") or ""))
    area = _norm_ws(str(idea.get("area") or "general"))
    obs = _norm_ws(str(idea.get("observation") or ""))
    sug = _norm_ws(str(idea.get("suggestion") or ""))
    shot = _norm_ws(str(idea.get("screenshot") or ""))
    if not step or not obs or not sug:
        return None, None, f"ux_ideas entry requires non-empty step, observation, and suggestion: {idea!r}"
    ref = f" (ref: {shot})" if shot else ""
    return f"- [{date_str}] ({step} · {area}) {obs} -> {sug}{ref}", (step, obs), None


def sync_ideas(repo_root: Path, journey: str, report_path: Path) -> tuple[int, dict[str, Any]]:
    """Merge ux_ideas from report.json into ## Ideas of features/<journey>.md (idempotent, never touches code)."""
    if not _is_clean_slug(journey):
        return 1, {"ok": False, "journey": journey, "errors": [f"invalid journey slug: {journey!r}"]}
    fm_path = repo_root / "features" / f"{journey}.md"
    if not fm_path.is_file():
        return 1, {"ok": False, "journey": journey, "errors": [f"missing Feature Map: {fm_path}"]}
    if not report_path.is_file():
        return 1, {"ok": False, "journey": journey, "errors": [f"missing report file: {report_path}"]}
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return 1, {"ok": False, "journey": journey, "errors": [f"invalid report JSON: {exc}"]}
    if not isinstance(report, dict):
        return 1, {"ok": False, "journey": journey, "errors": ["report root must be a JSON object"]}

    raw_ideas = report.get("ux_ideas", [])
    if not isinstance(raw_ideas, list):
        return 1, {"ok": False, "journey": journey, "errors": ["report.ux_ideas must be a list"]}

    date_m = _DATE_PREFIX_RE.match(str(report.get("generated_at") or ""))
    date_str = date_m.group(0) if date_m else datetime.now(timezone.utc).strftime("%Y-%m-%d")

    lines = fm_path.read_text(encoding="utf-8").splitlines()
    ideas_sec = next(((start, end) for title, start, end in _scan_h2_sections(lines) if title == "Ideas"), None)
    if ideas_sec is None:
        return 1, {"ok": False, "journey": journey, "errors": [f"{fm_path}: missing `## Ideas` heading"]}

    ideas_start, ideas_end = ideas_sec
    existing_slice = lines[ideas_start + 1:ideas_end]
    existing_lines = {ln.strip() for ln in existing_slice if ln.strip()}
    seen: set[tuple[str, str]] = set()
    for line in existing_slice:
        m = _IDEA_LINE_RE.match(line)
        if m:
            seen.add((_norm_ws(m.group(1)), _norm_ws(m.group(3))))

    to_add: list[str] = []
    skipped = 0
    errs: list[str] = []
    for idea in raw_ideas:
        formatted, key, err = _format_idea_line(idea, date_str)
        if err or formatted is None or key is None:
            errs.append(err or "invalid ux_idea")
            continue
        if key in seen or formatted.strip() in existing_lines:
            skipped += 1
            continue
        seen.add(key)
        existing_lines.add(formatted.strip())
        to_add.append(formatted)
    if errs:
        return 1, {"ok": False, "journey": journey, "feature_map": str(fm_path), "errors": errs}

    if to_add:
        insert_at = ideas_end
        while insert_at > ideas_start + 1 and not lines[insert_at - 1].strip():
            insert_at -= 1
        block = ["", *to_add] if insert_at == ideas_start + 1 else to_add
        updated_lines = lines[:insert_at] + block + lines[insert_at:]
        fm_path.write_text("\n".join(updated_lines) + "\n", encoding="utf-8")

    return 0, {
        "ok": True,
        "journey": journey,
        "feature_map": str(fm_path),
        "added": len(to_add),
        "skipped_duplicates": skipped,
        "total_in_report": len(raw_ideas),
    }


def _resolve_target_tree(repo_root: Path, is_git: bool, tree_arg: str | None) -> tuple[str | None, str | None]:
    if tree_arg is not None:
        sha = tree_arg.strip()
        if not _is_clean_tree_sha(sha):
            return None, f"invalid --tree value: {tree_arg!r}"
        return sha, None
    if not is_git:
        return None, "not a git repository (pass --tree <sha> explicitly)"
    return compute_worktree_tree(repo_root)


def _validate_steps(
    steps: Any,
    min_steps: int,
    report_dir: Path,
) -> tuple[list[str], list[str]]:
    if not isinstance(steps, list) or not steps:
        return [], ["report.steps must be a non-empty list"]
    errs: list[str] = []
    screenshots: list[str] = []
    if len(steps) < min_steps:
        errs.append(f"report has {len(steps)} step(s), fewer than required minimum {min_steps}")
    for idx, step in enumerate(steps):
        if not isinstance(step, dict):
            errs.append(f"steps[{idx}] must be an object")
            continue
        sid = str(step.get("id") or f"steps[{idx}]")
        verdict = step.get("verdict")
        if verdict != "pass":
            errs.append(f"step {sid}: verdict is {verdict!r} (expected 'pass')")
        ce = step.get("console_errors")
        if not isinstance(ce, list):
            errs.append(f"step {sid}: console_errors must be a list")
        elif ce:
            errs.append(f"step {sid}: {len(ce)} console error(s): {ce[0]!r}")
        nf = step.get("network_failures")
        if not isinstance(nf, list):
            errs.append(f"step {sid}: network_failures must be a list")
        elif nf:
            errs.append(f"step {sid}: {len(nf)} network failure(s): {nf[0]!r}")
        shot = step.get("screenshot")
        if shot is None or shot == "":
            continue
        if not isinstance(shot, str):
            errs.append(f"step {sid}: screenshot must be a string")
            continue
        _, serr = _safe_report_file(report_dir, shot)
        if serr:
            errs.append(f"step {sid}: invalid screenshot {shot!r} ({serr})")
            continue
        if shot not in screenshots:
            screenshots.append(shot)
    return screenshots, errs


def check_report(
    repo_arg: str,
    journey: str,
    *,
    evidence_root_arg: str | None = None,
    tree_arg: str | None = None,
    covers_hash_arg: str | None = None,
    require_steps: int | None = None,
    do_sync_ideas: bool = False,
) -> tuple[int, dict[str, Any]]:
    """Validate Tier B report.json against current worktree tree SHA or Merkle covers hash."""
    if not _is_clean_slug(journey):
        return 1, {"ok": False, "exit_code": 1, "journey": journey, "errors": [f"invalid journey slug: {journey!r}"]}
    explicit_covers_hash: str | None = None
    if covers_hash_arg is not None:
        explicit_covers_hash = covers_hash_arg.strip()
        if not _is_clean_tree_sha(explicit_covers_hash):
            return 1, {
                "ok": False, "exit_code": 1, "journey": journey,
                "errors": [f"invalid --covers-hash value: {covers_hash_arg!r}"],
            }
    repo_root, repo_name, is_git = resolve_repo_info(repo_arg)
    tree_sha, terr = _resolve_target_tree(repo_root, is_git, tree_arg)
    if (terr or not tree_sha) and explicit_covers_hash is None:
        return 1, {
            "ok": False, "exit_code": 1, "journey": journey, "repo": repo_name,
            "errors": [terr or "failed to compute git tree SHA"],
        }
    if terr:
        tree_sha = None

    feature_covers = _load_feature_map_covers(repo_root, journey)
    current_covers_hash: str | None = None
    if is_git and feature_covers and tree_sha:
        if tree_arg is None or _is_git_tree_object(repo_root, tree_sha):
            computed_ch, ch_err = compute_covers_hash(repo_root, feature_covers, tree_sha=tree_sha)
            if not ch_err and computed_ch:
                current_covers_hash = computed_ch
    expected_covers_hash = explicit_covers_hash if explicit_covers_hash is not None else current_covers_hash

    ev_root = resolve_evidence_root(evidence_root_arg)
    candidates: list[tuple[str, str]] = []
    if explicit_covers_hash is not None:
        candidates.append((f"covers-{explicit_covers_hash}", "covers_hash"))
        if tree_sha:
            candidates.append((tree_sha, "tree_sha"))
    if explicit_covers_hash is None:
        if tree_sha:
            candidates.append((tree_sha, "tree_sha"))
        if expected_covers_hash:
            candidates.append((f"covers-{expected_covers_hash}", "covers_hash"))

    default_seg = candidates[0][0]
    report_dir = ev_root / repo_name / default_seg / journey
    report_path = report_dir / "report.json"

    base_out: dict[str, Any] = {
        "ok": False,
        "exit_code": 1,
        "journey": journey,
        "repo": repo_name,
        "tree_sha": tree_sha,
        "covers_hash": expected_covers_hash,
        "report_path": str(report_path),
        "ux_ideas_count": 0,
        "ux_ideas": [],
        "errors": [],
    }

    found_report = False
    for seg, _ in candidates:
        if _has_symlink_segment(ev_root, (repo_name, seg, journey, "report.json")):
            base_out["report_path"] = str(ev_root / repo_name / seg / journey / "report.json")
            base_out["errors"] = ["symlinked evidence path or report.json rejected"]
            return 1, base_out
        cand_dir = ev_root / repo_name / seg / journey
        cand_path = cand_dir / "report.json"
        if cand_path.is_file():
            report_dir = cand_dir
            report_path = cand_path
            base_out["report_path"] = str(report_path)
            found_report = True
            break

    if not found_report:
        base_out["errors"] = [f"missing report.json at {report_path}"]
        return 1, base_out
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        base_out["errors"] = [f"invalid JSON in report.json: {exc}"]
        return 1, base_out
    if not isinstance(report, dict):
        base_out["errors"] = ["report.json root must be a JSON object"]
        return 1, base_out

    header_errs: list[str] = []
    schema = report.get("schema")
    if isinstance(schema, bool) or schema != 1:
        header_errs.append(f"schema must be 1, got {schema!r}")
    if report.get("journey") != journey:
        header_errs.append(f"report journey {report.get('journey')!r} does not match {journey!r}")

    tree_match = bool(tree_sha and report.get("tree_sha") == tree_sha)
    report_ch = report.get("covers_hash")
    covers_match = False
    covers_mismatch_reason: str | None = None
    if expected_covers_hash and isinstance(report_ch, str) and report_ch == expected_covers_hash:
        report_covers_raw = report.get("covers")
        if feature_covers and isinstance(report_covers_raw, list):
            norm_report_covers = _normalize_covers(report_covers_raw)
            if norm_report_covers == feature_covers:
                covers_match = True
            if norm_report_covers != feature_covers:
                covers_mismatch_reason = (
                    f"report covers {norm_report_covers!r} does not match Feature Map covers {feature_covers!r}"
                )
        if not (feature_covers and isinstance(report_covers_raw, list)):
            covers_match = True

    if not tree_match and not covers_match:
        if covers_mismatch_reason:
            header_errs.append(covers_mismatch_reason)
        if not covers_mismatch_reason and expected_covers_hash:
            header_errs.append(
                f"report tree_sha {report.get('tree_sha')!r} / covers_hash {report_ch!r} "
                f"does not match expected tree_sha {tree_sha!r} or covers_hash {expected_covers_hash!r}"
            )
        if not covers_mismatch_reason and not expected_covers_hash:
            header_errs.append(f"report tree_sha {report.get('tree_sha')!r} does not match expected {tree_sha!r}")

    tier = report.get("tier")
    if tier is not None and tier not in VALID_TIERS:
        header_errs.append(f"invalid tier {tier!r} (expected one of {VALID_TIERS})")
    if header_errs:
        base_out["errors"] = header_errs
        return 1, base_out

    base_out["matched_by"] = "tree_sha" if tree_match else "covers_hash"

    doctor = report.get("doctor")
    if not isinstance(doctor, dict) or not isinstance(doctor.get("ok"), bool):
        base_out["errors"] = ["report.doctor must be an object with boolean `ok`"]
        return 1, base_out
    if doctor["ok"] is False:
        base_out["exit_code"] = EX_TEMPFAIL
        base_out["status"] = "doctor_failed"
        base_out["doctor"] = doctor
        base_out["errors"] = [f"doctor failed: {doctor.get('detail') or 'environment check failed'}"]
        return EX_TEMPFAIL, base_out

    raw_ideas = report.get("ux_ideas", [])
    errs: list[str] = []
    ux_ideas: list[dict[str, Any]] = []
    if not isinstance(raw_ideas, list):
        errs.append("report.ux_ideas must be a list")
    if isinstance(raw_ideas, list):
        for idx, item in enumerate(raw_ideas):
            if not isinstance(item, dict):
                errs.append(f"ux_ideas[{idx}] must be an object")
                continue
            ux_ideas.append(item)

    min_steps = _resolve_min_steps(repo_root, journey, require_steps)
    steps = report.get("steps")
    screenshots, step_errs = _validate_steps(steps, min_steps, report_dir)
    errs.extend(step_errs)

    base_out["driver"] = report.get("driver")
    base_out["steps_count"] = len(steps) if isinstance(steps, list) else 0
    base_out["min_steps"] = min_steps
    base_out["screenshots_count"] = len(screenshots)
    base_out["ux_ideas_count"] = len(ux_ideas)
    base_out["ux_ideas"] = ux_ideas

    if errs:
        base_out["errors"] = errs
        return 1, base_out

    copied: list[str] = []
    art_dir_raw = os.environ.get("DEVLOOP_ARTIFACT_DIR", "").strip()
    if art_dir_raw:
        art_dir = Path(art_dir_raw)
        art_dir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(report_path, art_dir / "report.json")
        copied.append("report.json")
        for rel in screenshots:
            dst = art_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(report_dir / rel, dst)
            copied.append(rel)

    base_out["ok"] = True
    base_out["exit_code"] = 0
    base_out["artifacts_copied"] = copied

    if do_sync_ideas:
        sync_rc, sync_res = sync_ideas(repo_root, journey, report_path)
        if sync_rc != 0:
            base_out["ok"] = False
            base_out["exit_code"] = 1
            base_out["errors"] = sync_res.get("errors", ["sync-ideas failed"])
            return 1, base_out
        base_out["ideas_synced"] = sync_res["added"]

    return 0, base_out


def _manifest_matches_journey(entry: dict[str, Any], journey: str) -> bool:
    name = str(entry.get("name") or "").strip()
    if name == journey:
        return True
    for prefix in ("verify-", "tier-b-", "tier-a-", "journey-", "feature-"):
        if name == f"{prefix}{journey}":
            return True
    cmd = str(entry.get("cmd") or "").strip()
    if not cmd:
        return False
    try:
        tokens = shlex.split(cmd)
    except ValueError:
        tokens = cmd.split()
    if journey in tokens:
        return True
    return bool(re.search(rf"(?<![A-Za-z0-9_./-]){re.escape(journey)}(?![A-Za-z0-9_./-])", cmd))


def _load_manifest_verify(repo_root: Path) -> tuple[list[dict[str, Any]], list[str]]:
    manifest_path = repo_root / ".devloop" / "manifest.json"
    if not manifest_path.is_file():
        return [], ["missing .devloop/manifest.json"]
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [], [f".devloop/manifest.json: invalid JSON ({exc})"]
    if not isinstance(manifest, dict):
        return [], [".devloop/manifest.json: root must be a JSON object"]
    raw_verify = manifest.get("verify", [])
    if not isinstance(raw_verify, list):
        return [], [".devloop/manifest.json: `verify` must be a list"]
    return [v for v in raw_verify if isinstance(v, dict)], []


def lint_feature_maps(repo_arg: str) -> tuple[int, dict[str, Any]]:
    """Lint features/*.md front-matter, headings, Drive steps, manifest verify wiring, and covers globs."""
    repo_root, repo_name, is_git = resolve_repo_info(repo_arg)
    features_dir = repo_root / "features"
    if not features_dir.is_dir():
        return 1, {"ok": False, "repo": repo_name, "checked": 0, "errors": ["missing features/ directory"]}

    map_paths = sorted(p for p in features_dir.glob("*.md") if p.name.lower() != "readme.md")
    if not map_paths:
        return 1, {"ok": False, "repo": repo_name, "checked": 0, "errors": ["no feature map *.md files under features/"]}

    verify_entries, errs = _load_manifest_verify(repo_root)
    repo_files = _list_repo_files(repo_root, is_git)
    checked: list[dict[str, Any]] = []

    for mpath in map_paths:
        rel = mpath.relative_to(repo_root).as_posix()
        meta, sections, drive_steps, perrs = parse_feature_map(mpath.read_text(encoding="utf-8"))
        errs.extend(f"{rel}: {e}" for e in perrs)
        if meta is None:
            continue

        journey = meta.get("journey")
        if not isinstance(journey, str) or not _is_clean_slug(journey):
            errs.append(f"{rel}: front-matter `journey` must be a valid slug, got {journey!r}")
        elif journey != mpath.stem:
            errs.append(f"{rel}: front-matter `journey` ({journey!r}) must match filename stem ({mpath.stem!r})")

        tier = meta.get("tier")
        if tier not in VALID_TIERS:
            errs.append(f"{rel}: front-matter `tier` must be one of {VALID_TIERS}, got {tier!r}")

        driver = meta.get("driver")
        if driver not in VALID_DRIVERS:
            errs.append(f"{rel}: front-matter `driver` must be one of {VALID_DRIVERS}, got {driver!r}")

        covers = meta.get("covers")
        valid_covers = isinstance(covers, list) and bool(covers) and all(isinstance(g, str) and g.strip() for g in covers)
        if not valid_covers:
            errs.append(f"{rel}: front-matter `covers` must be a non-empty list of globs")
        if valid_covers:
            for glob in covers:
                g = glob.strip().replace("\\", "/")
                if g.startswith("/") or ".." in g.split("/"):
                    errs.append(f"{rel}: covers glob {glob!r} must be repo-relative")
                    continue
                if not match_globs(repo_files, [g]):
                    errs.append(f"{rel}: covers glob {glob!r} matches 0 files in repo (stale/drifted Feature Map)")

        for heading in REQUIRED_HEADINGS:
            if heading not in sections:
                errs.append(f"{rel}: missing required heading `## {heading}`")

        if drive_steps < 1:
            errs.append(f"{rel}: `## Drive` must contain at least 1 numbered step")

        if isinstance(journey, str) and _is_clean_slug(journey):
            if not any(_manifest_matches_journey(v, journey) for v in verify_entries):
                errs.append(f"{rel}: no matching verify entry for journey `{journey}` in .devloop/manifest.json")

        checked.append({
            "file": rel,
            "journey": journey,
            "tier": tier,
            "driver": driver,
            "drive_steps": drive_steps,
            "covers_count": len(covers) if isinstance(covers, list) else 0,
        })

    return (0 if not errs else 1), {
        "ok": not errs,
        "repo": repo_name,
        "checked": len(checked),
        "maps": checked,
        "errors": errs,
    }


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="verify_report.py",
        description="Tier B verification report validator, UX ideas sync, and Feature Map drift linter",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_check = sub.add_parser("check", help="Validate Tier B report.json against current worktree tree SHA")
    p_check.add_argument("journey", help="Feature Map journey slug")
    p_check.add_argument("--repo", default=".", help="Repository path (default: .)")
    p_check.add_argument("--evidence-root", default=None, help="Override evidence root directory")
    p_check.add_argument("--tree", default=None, help="Explicit git tree SHA override")
    p_check.add_argument("--covers-hash", default=None, help="Explicit Merkle covers hash override")
    p_check.add_argument("--require-steps", type=int, default=None, help="Minimum required passing steps")
    p_check.add_argument("--sync-ideas", action="store_true", help="Also sync ux_ideas into features/<journey>.md")

    p_sync = sub.add_parser("sync-ideas", help="Merge ux_ideas from report.json into features/<journey>.md ## Ideas")
    p_sync.add_argument("journey", help="Feature Map journey slug")
    p_sync.add_argument("--report", required=True, help="Path to report.json")
    p_sync.add_argument("--repo", default=".", help="Repository path (default: .)")

    p_lint = sub.add_parser("lint", help="Lint features/*.md front-matter, headings, covers globs, and manifest wiring")
    p_lint.add_argument("--repo", default=".", help="Repository path (default: .)")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "check":
        rc, payload = check_report(
            args.repo,
            args.journey,
            evidence_root_arg=args.evidence_root,
            tree_arg=args.tree,
            covers_hash_arg=args.covers_hash,
            require_steps=args.require_steps,
            do_sync_ideas=args.sync_ideas,
        )
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return rc
    if args.cmd == "sync-ideas":
        repo_root, _, _ = resolve_repo_info(args.repo)
        rc, payload = sync_ideas(repo_root, args.journey, Path(args.report).expanduser().resolve())
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return rc
    rc, payload = lint_feature_maps(args.repo)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
