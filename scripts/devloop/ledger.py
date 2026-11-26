"""Append-only decision ledger at `.devloop/decisions.jsonl` (legacy read compat: `.trellis/decisions.jsonl`).

Trust boundary: only entries committed at the task's `base_sha` may auto-settle findings (like REVIEW.md);
the working-tree file only adds non-settling context such as council follow-up notes.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Iterable

from .policy import CLASSES, match_globs

LEDGER_REL = ".devloop/decisions.jsonl"
LEGACY_LEDGER_REL = ".trellis/decisions.jsonl"
LEDGER_RELS = (LEGACY_LEDGER_REL, LEDGER_REL)  # merge order: legacy first, new second (never deduped by id)
KINDS = ("do", "dont", "waive_class")
SETTLING_KINDS = ("waive_class",)  # `dont` is binding guidance for reviewers, never an auto-settlement
_DEC_RE = re.compile(r"DEC-(\d+)")  # module-level: no backslash inside f-string expressions (Python <= 3.11)


def valid(rec: Any) -> bool:
    if not isinstance(rec, dict) or rec.get("kind") not in KINDS or not re.fullmatch(r"DEC-\d+", str(rec.get("id") or "")):
        return False
    m = rec.get("match", {})
    if not isinstance(rec.get("text"), str) or not rec["text"].strip() or not isinstance(m, dict):
        return False
    globs, cls = m.get("globs"), m.get("class")
    if globs is not None and not (isinstance(globs, list) and all(isinstance(g, str) and g.strip() for g in globs)):
        return False
    return cls is None or (isinstance(cls, str) and cls in CLASSES)


def parse(text: str) -> list[dict[str, Any]]:
    out = []
    for line in text.splitlines():
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if valid(rec):
            out.append(rec)
    return out


def read(repo: Path) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for rel in LEDGER_RELS:
        p = repo / rel
        if p.is_file():
            out.extend(parse(p.read_text(encoding="utf-8", errors="ignore")))
    return out


def append(repo: Path, entry: dict[str, Any]) -> dict[str, Any]:
    """Caller must hold the repo lock. Ids are monotonic over every DEC-<n> ever written across both ledgers."""
    max_id = 0
    for rel in LEDGER_RELS:
        lp = repo / rel
        if lp.is_file():
            raw = lp.read_text(encoding="utf-8", errors="ignore")
            max_id = max(max_id, max((int(n) for n in _DEC_RE.findall(raw)), default=0))
    nxt = max_id + 1
    p = repo / LEDGER_REL
    rec = {"id": f"DEC-{nxt}", **entry}
    if not valid(rec):
        raise ValueError("ledger entry needs a valid kind, non-empty text, and a {globs: [str], class: str} match")
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    return rec


def matches(entry: dict[str, Any], path: str, cls: str | None = None) -> bool:
    if not isinstance(entry, dict):
        return False
    m = entry.get("match", {})
    if not isinstance(m, dict):
        return False
    globs, mcls = m.get("globs"), m.get("class")
    if globs is not None:
        if not (isinstance(globs, list) and all(isinstance(g, str) and g.strip() for g in globs)):
            return False
        if globs and not (path and match_globs([path], globs)):
            return False
    if mcls is not None:
        return isinstance(mcls, str) and mcls in CLASSES and mcls == cls
    return True


def relevant(entries: list[dict[str, Any]], paths: Iterable[str]) -> list[dict[str, Any]]:
    ps = list(paths)
    return [e for e in entries if not (e.get("match") or {}).get("globs") or any(matches({"match": {"globs": e["match"]["globs"]}}, p) for p in ps)]


def is_exact_path(g: Any) -> bool:
    return isinstance(g, str) and bool(g.strip()) and not any(c in g for c in "*?[")


def is_settling(e: dict[str, Any]) -> bool:
    """Only a user's class waiver for exact file paths may settle a finding; `dont`/`do` are context only."""
    m = e.get("match") or {}
    globs = m.get("globs")
    return (e.get("kind") == "waive_class" and e.get("by") == "user" and bool(m.get("class"))
            and isinstance(globs, list) and bool(globs) and all(is_exact_path(g) for g in globs))


def settling_entries(entries: list[dict[str, Any]], path: str, cls: str | None) -> list[dict[str, Any]]:
    return [e for e in entries if is_settling(e) and matches(e, path, cls)]
