"""Pure v4 review policy: artifact classification, P2/P4 blocking rules, round funnel, impact gate, council table.

Every function here is deterministic and side-effect free; git/file lookups are injected as callables.
"""

from __future__ import annotations

import difflib
import re
from typing import Any, Callable, Iterable

CLASSES = {
    "irreversible", "contract_conflict", "untestable_acceptance", "correctness", "security", "regression",
    "scope_split", "test_gap", "doc_sync", "style_nit", "performance", "process_meta",
}
CLASS_ALIASES = {
    "irreversible_risk": "irreversible", "data_loss": "irreversible", "contract": "contract_conflict",
    "conflict": "contract_conflict", "untestable": "untestable_acceptance", "acceptance": "untestable_acceptance",
    "bug": "correctness", "logic": "correctness", "sec": "security", "split": "scope_split", "scope": "scope_split",
    "test": "test_gap", "tests": "test_gap", "doc": "doc_sync", "docs": "doc_sync", "style": "style_nit",
    "nit": "style_nit", "perf": "performance", "process": "process_meta", "meta": "process_meta",
}
P2_CONTRACT_DOCS = ("prd.md", "design.md", "check.jsonl")
P2_ADVICE_DOCS = ("implement.md", "implement.jsonl")
P2_R1_CLASSES = {"irreversible", "contract_conflict", "untestable_acceptance"}
P2_R2_CLASSES = {"irreversible", "contract_conflict"}
RULE_TEST_GLOBS = [
    "REVIEW.md", ".trellis/spec/**", "**/tests/**", "**/__tests__/**",
    "**/test_*", "**/*_test.*", "**/*.test.*", "**/*.spec.*",
]
TEST_GLOBS = RULE_TEST_GLOBS[2:]
SPEC_PROSE_GLOBS = [".trellis/spec/**"]
VOTES = {"uphold": "uphold", "upheld": "uphold", "keep": "uphold", "dismiss": "dismiss", "dismissed": "dismiss",
         "withdraw": "dismiss", "withdrawn": "dismiss", "defer": "defer", "deferred": "defer"}

_GLOB_TOK = re.compile(r"\*\*/|/\*\*|\*\*|\*|\?|[^*?]+")
_GLOB_MAP = {"**/": "(?:^|.*/)", "/**": "(?:/.*)?", "**": ".*", "*": "[^/]*", "?": "[^/]"}


def match_globs(files: Iterable[str], globs: Iterable[str]) -> list[str]:
    rxs = [
        re.compile("^" + _GLOB_TOK.sub(lambda m: _GLOB_MAP.get(m.group(0), re.escape(m.group(0))), g.replace("\\", "/")) + "$")
        for g in globs
    ]
    return sorted({f.replace("\\", "/") for f in files if any(rx.match(f.replace("\\", "/")) for rx in rxs)})


def is_under_any(rel_path: str, allowed_dirs: Iterable[str]) -> bool:
    norm = rel_path.replace("\\", "/").strip("/")
    return any(norm == (dn := d.replace("\\", "/").strip("/")) or norm.startswith(dn + "/") for d in allowed_dirs)


def normalize_class(raw: Any) -> str | None:
    s = str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    return s if s in CLASSES else CLASS_ALIASES.get(s)


def norm_path(raw: Any) -> str:
    """Repo-relative path with any trailing `:line[-line]` anchor removed."""
    p = str(raw or "").strip().strip("`").replace("\\", "/")
    p = re.sub(r":\d+(?:[-:]\d+)?$", "", p)
    while p.startswith("./"):
        p = p[2:]
    return p


def anchor_line(raw_line: Any, raw_ref: Any = None) -> int | None:
    for v in (raw_line, raw_ref):
        m = re.search(r"(?:^|:)(\d+)", str(v or ""))
        if m:
            return int(m.group(1))
    return None


# ---------------------------------------------------------------------------
# P2 Risk Gate
# ---------------------------------------------------------------------------

def resolve_plan_path(raw: Any, task_dir: str) -> str:
    p = norm_path(raw)
    if p and "/" not in p and p in P2_CONTRACT_DOCS + P2_ADVICE_DOCS:
        return f"{task_dir}/{p}"
    return p


def classify_plan_artifact(path: str, task_dir: str) -> str:
    """contract | advice_doc | task_other | out_of_scope | repo | none."""
    if not path:
        return "none"
    if is_under_any(path, [task_dir]):
        rel = path[len(task_dir.rstrip("/")) + 1:]
        return "contract" if rel in P2_CONTRACT_DOCS else "advice_doc" if rel in P2_ADVICE_DOCS else "task_other"
    if path.startswith(".trellis/tasks/"):
        return "out_of_scope"
    return "repo"


def p2_decide(
    f: dict[str, Any], *, task_dir: str, rnd: int, base_has: Callable[[str], bool],
    changed: dict[str, set[int]] | None = None,
) -> tuple[str, str]:
    """Return (blocking|advice|out_of_scope, reason) for one P2 finding.

    `changed` maps contract paths changed since the R1 snapshot to their changed line numbers (R2 only).
    """
    anchors = [resolve_plan_path(f.get(k), task_dir) for k in ("file", "evidence_ref") if f.get(k)]
    kinds = {a: classify_plan_artifact(a, task_dir) for a in anchors}
    if anchors and all(k == "out_of_scope" for k in kinds.values()):
        return "out_of_scope", "unauthorized_task_dir"
    classes = P2_R1_CLASSES if rnd <= 1 else P2_R2_CLASSES
    if not (f.get("class") in classes or f.get("severity") == "blocker"):
        return "advice", "class_not_blocking"
    resolved = [a for a in anchors if kinds[a] == "contract" or (kinds[a] == "repo" and base_has(a))]
    if not resolved:
        return "advice", "implement_doc_advice" if "advice_doc" in kinds.values() else "unresolved_evidence"
    if not str(f.get("failure_scenario") or "").strip():
        return "advice", "missing_failure_scenario"
    if rnd >= 2:
        line = anchor_line(f.get("line"), f.get("evidence_ref"))
        ch = changed or {}
        if not any(a in ch and (line is None or not ch[a] or line in ch[a]) for a in resolved):
            return "advice", "outside_r2_delta"
    return "blocking", "p2_risk_gate"


def p2_residual(f: dict[str, Any]) -> str:
    """Disposition for a P2 finding still open after R2: council | defer."""
    if f.get("class") == "irreversible" or (f.get("class") == "contract_conflict" and f.get("severity") == "blocker"):
        return "council"
    return "defer"


def changed_lines(old: str, new: str) -> set[int]:
    """1-based line numbers in `new` touched by the edit (deletions mark the following line)."""
    a, b = old.splitlines(), new.splitlines()
    out: set[int] = set()
    for tag, _i1, _i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag != "equal":
            out.update(range(j1 + 1, max(j2, j1 + 1) + 1))
    return out


def validate_split(raw: Any) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(raw, dict):
        return None, "split must be an object"
    slices = raw.get("slices")
    if not str(raw.get("reason") or "").strip():
        return None, "split.reason required"
    if not isinstance(slices, list) or not 2 <= len(slices) <= 3:
        return None, "split.slices must list 2-3 slices"
    clean = []
    for s in slices:
        if not isinstance(s, dict) or not str(s.get("name") or "").strip() or not str(s.get("acceptance") or "").strip():
            return None, "each slice needs name and acceptance"
        clean.append({"name": str(s["name"]).strip(), "acceptance": str(s["acceptance"]).strip()})
    return {"reason": str(raw["reason"]).strip(), "slices": clean}, None


# ---------------------------------------------------------------------------
# P4 artifact boundary + monotonic round funnel
# ---------------------------------------------------------------------------

def p4_decide(
    f: dict[str, Any], *, rnd: int, scope: str, product_diff: set[str], rework_changed: set[str] | None,
    task_dirs: list[str], registered_checks: list[str], cand_has: Callable[[str], bool],
) -> tuple[str, str, str]:
    """Return (blocking|advice|out_of_scope, effective_severity, reason) for one new code finding."""
    sev, path, caller = f.get("severity"), norm_path(f.get("file")), norm_path(f.get("caller_of"))
    if scope in ("recheck", "council"):
        return "advice", sev, "scope_rejects_new"
    if sev == "blocker" and match_globs([path], SPEC_PROSE_GLOBS):
        sev = "important"
    if path in product_diff:
        anchors = [path]
    elif caller and caller in product_diff and cand_has(path):
        anchors = [path, caller]
    elif is_under_any(path, task_dirs):
        if not any(path in c for c in registered_checks):
            return "out_of_scope", sev, "task_artifact"
        anchors = [path]
    else:
        return "advice", sev, "outside_product_diff"
    if rnd <= 1:
        return "blocking", sev, "round1_full"
    in_rework = rework_changed is None or any(a in rework_changed for a in anchors)
    if rnd == 2 and (sev == "blocker" or in_rework):
        return "blocking", sev, "round2_funnel"
    if rnd >= 3 and sev == "blocker" and in_rework:
        return "blocking", sev, "round3_funnel"
    return "advice", sev, "round_funnel"


def impact_triggers(
    rework_files: list[str] | None, line_delta: int | None, open_files: Iterable[str],
    sensitive_globs: list[str], threshold: int, diff_err: str | None,
) -> list[str]:
    """Reasons a clean slot must re-review rework it did not request (empty list = inherit coverage)."""
    if diff_err or rework_files is None or line_delta is None:
        return [f"diff_failed: {diff_err or 'unknown'}"]
    opened = {norm_path(p) for p in open_files if p}
    stems = {re.sub(r"\.[^.]+$", "", p.rsplit("/", 1)[-1]) for p in opened}
    tests = set(match_globs(rework_files, TEST_GLOBS))
    # Tests named after an open-finding file are the rework's own regression tests, not new surface.
    own_tests = {t for t in tests if any(s and s in t.rsplit("/", 1)[-1] for s in stems)}
    out: list[str] = []
    if extra := sorted(set(rework_files) - opened - own_tests):
        out.append(f"outside_open_findings: {extra[:5]}")
    if hits := sorted(set(match_globs(rework_files, sensitive_globs)) | (set(match_globs(rework_files, RULE_TEST_GLOBS)) - own_tests)):
        out.append(f"sensitive_or_rule_test: {hits[:5]}")
    if line_delta > threshold:
        out.append(f"lines_changed {line_delta} > {threshold}")
    return out


# ---------------------------------------------------------------------------
# Council decision table
# ---------------------------------------------------------------------------

def normalize_vote(raw: Any) -> str | None:
    return VOTES.get(str(raw or "").strip().lower().replace("-", "_"))


def council_decide(severity: str, cls: str | None, votes: list[str]) -> str:
    """blocking | upheld | settled | withdrawn | deferred. A Blocker can never be dismissed by council."""
    ups = sum(v == "uphold" for v in votes)
    if severity == "blocker" or (cls == "irreversible" and ups):
        return "blocking"
    if votes and ups == len(votes):
        return "upheld"
    if ups:
        return "settled"
    if votes and all(v == "dismiss" for v in votes):
        return "withdrawn"
    return "deferred"


# ---------------------------------------------------------------------------
# Plan-time pre-authorized sensitive scope
# ---------------------------------------------------------------------------

def validate_scope_glob(g: str) -> str | None:
    s = g.strip()
    if not s:
        return "empty glob"
    if s.startswith("/") or ".." in s.split("/"):
        return f"{s!r}: must be a repo-relative path"
    if s.startswith("**") or s in ("*", "*/**"):
        return f"{s!r}: unanchored wildcard is too broad to pre-authorize"
    if "migration" in s.lower() and any(c in s for c in "*?["):
        return f"{s!r}: migration files must be listed as exact file paths"
    return None


def parse_sensitive_scope(text: str) -> list[str]:
    """Globs from a ```sensitive_scope fenced block or a YAML `sensitive_scope:` list."""
    out: list[str] = []
    for m in re.finditer(r"```sensitive_scope[^\n]*\n(.*?)```", text, re.S):
        out += [ln.strip().lstrip("-").strip().strip("'\"") for ln in m.group(1).splitlines() if ln.strip() and not ln.strip().startswith("#")]
    for m in re.finditer(r"(?m)^sensitive_scope:[ \t]*(\[[^\]\n]*\])?[ \t]*\n?((?:[ \t]*-[^\n]*\n?)*)", text):
        if m.group(1):
            out += [x.strip().strip("'\"") for x in m.group(1)[1:-1].split(",") if x.strip()]
        out += [ln.strip()[1:].strip().strip("'\"") for ln in m.group(2).splitlines() if ln.strip().startswith("-")]
    return list(dict.fromkeys(g for g in out if g))
