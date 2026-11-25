"""Append-only decision ledger at `.trellis/decisions.jsonl`."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Iterable

from .policy import match_globs

LEDGER_REL = ".trellis/decisions.jsonl"
KINDS = ("do", "dont", "waive_class", "scope_auth")
SETTLING_KINDS = ("dont", "waive_class")


def read(repo: Path) -> list[dict[str, Any]]:
    p = repo / LEDGER_REL
    if not p.is_file():
        return []
    out = []
    for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict) and rec.get("id") and rec.get("kind") in KINDS:
            out.append(rec)
    return out


def append(repo: Path, entry: dict[str, Any]) -> dict[str, Any]:
    """Caller must hold the repo lock; ids are sequential DEC-<n>."""
    if entry.get("kind") not in KINDS or not str(entry.get("text") or "").strip():
        raise ValueError("ledger entry needs a valid kind and non-empty text")
    rec = {"id": f"DEC-{len(read(repo)) + 1}", **entry}
    p = repo / LEDGER_REL
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    return rec


def matches(entry: dict[str, Any], path: str, cls: str | None = None) -> bool:
    m = entry.get("match") or {}
    globs = m.get("globs") or []
    if globs and not (path and match_globs([path], globs)):
        return False
    return not m.get("class") or m["class"] == cls


def relevant(entries: list[dict[str, Any]], paths: Iterable[str]) -> list[dict[str, Any]]:
    ps = list(paths)
    return [e for e in entries if not (e.get("match") or {}).get("globs") or any(matches({"match": {"globs": e["match"]["globs"]}}, p) for p in ps)]


def settling_entry(entries: list[dict[str, Any]], path: str, cls: str | None) -> dict[str, Any] | None:
    for e in entries:
        m = e.get("match") or {}
        # An unscoped entry (or a class waiver without a class) would settle every finding.
        if (e["kind"] == "waive_class" and not m.get("class")) or not (m.get("globs") or m.get("class")):
            continue
        if e["kind"] in SETTLING_KINDS and matches(e, path, cls):
            return e
    return None
