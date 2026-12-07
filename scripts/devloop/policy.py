"""Pure v5.1 policy: manifest validation, suppression scanning, examiner disclosure, K-cap, and contract parsing.

Deterministic and side-effect free: stdlib only, zero file/subprocess/clock I/O.
"""

from __future__ import annotations

import ast
import hashlib
import io
import json
import re
import shlex
import tokenize
from typing import Any, Iterable

HARNESS_CONFIG_GLOBS = (
    "**/*.config.*", "**/eslint.config.*", "**/.eslintrc*", "**/biome.json*", "**/ruff.toml", "**/.ruff.toml",
    "**/.flake8", "**/mypy.ini", "**/pyrightconfig.json", "**/.pylintrc", "**/pytest.ini",
    "**/tox.ini", "**/conftest.py", "**/jest.config.*", "**/vitest.config.*",
    "**/.golangci.y*ml", "**/.swiftlint.yml", "**/.pre-commit-config.yaml",
    "**/tsconfig*.json", "**/jsconfig*.json", "**/.npmrc", "**/.yarnrc*",
    "**/pnpm-workspace.yaml", "**/.github/workflows/**", "**/.gitlab-ci.yml",
    "**/.circleci/**", "**/Jenkinsfile", "**/azure-pipelines.y*ml", ".devloop/manifest.json",
)

_TEST_PATH_RX = re.compile(
    r"(?:^|/)(?:tests?|specs?|__tests__|conftest\.py)(?:/|$)"
    r"|(?:^|/)test_[^/]+$"
    r"|_test\.[^/]+$"
    r"|\.(?:test|spec)\.[^/]+$",
    re.I,
)

_GLOB_TOK = re.compile(r"\*\*/|/\*\*|\*\*|\*|\?|[^*?]+")
_GLOB_MAP = {"**/": "(?:.*/)?", "/**": "(?:/.*)?", "**": ".*", "*": "[^/]*", "?": "[^/]"}

DEFAULT_PYTEST = ["python3", "-m", "pytest"]
MANIFEST_KEYS = {"schema", "gate", "protect", "pytest", "suppressions", "verify", "repro", "examiner_configs"}
TOKEN_KINDS = {
    "noqa", "file-noqa", "type-ignore", "pyright-ignore", "pylint-disable", "nosec", "no-cover",
    "ts-ignore", "ts-nocheck", "ts-expect-error", "eslint-disable-next-line", "eslint-disable-line",
    "eslint-disable-block", "biome-ignore", "cov-ignore", "test-skip", "excuse-comment", "silent-except",
}

PY_EXT = {".py", ".pyi"}
JS_EXT = {".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts"}
AUDIT_EXT = {
    ".go", ".rs", ".swift", ".kt", ".java", ".rb", ".php",
    ".c", ".cc", ".cpp", ".h", ".m", ".mm", ".cs", ".scala", ".sh",
}
TEST_SKIP_NAMES = {
    "pytest.mark.skip", "pytest.mark.skipif", "pytest.mark.xfail", "pytest.skip", "pytest.xfail",
    "pytest.importorskip", "unittest.skip", "unittest.skipIf", "unittest.skipUnless",
    "unittest.expectedFailure", "self.skipTest",
}
_AUDIT_RX = re.compile(
    r"nolint|NOLINT|#\[allow\(|#\[ignore\]|swiftlint:disable|@SuppressWarnings\(|t\.Skip\(|@Ignore\b|@Disabled\b|shellcheck disable"
)
_SHORTCUT_RX = re.compile(r"^(?:#|//)\s*(shortcut|ponytail):\s*(.+)$")
_EXCUSE_COMMENT_RX = re.compile(
    r"\b(?:FIXME|HACK|XXX)\b"
    r"|(?i:\b(?:workaround|quick[\s-]*fix|temp(?:orary)?\s+(?:fix|hack|workaround|bypass)|for\s+now\s*,?\s+(?:just|we|use|skip|bypass))\b)"
    r"|(?:临时(?:特判|绕过|修复|方案|处理|兜底|hack)|权宜之计|先(?:特判|绕过|硬编码|糊弄)|后续再(?:统一)?(?:修|改|重构))"
)
_JS_SKIP_RX = re.compile(
    r"^(?:(?:it|test|describe|context)\.(?:skip|only|todo)|x(?:it|describe|test)|f(?:it|describe))\s*\("
)
_GIT_C_ESC = {"a": 7, "b": 8, "f": 12, "n": 10, "r": 13, "t": 9, "v": 11, "\\": 92, '"': 34}


def norm_path(raw: Any) -> str:
    p = str(raw or "").strip().strip("`").replace("\\", "/")
    p = re.sub(r":\d+(?:[-:]\d+)?$", "", p)
    while p.startswith("./"):
        p = p[2:]
    return p


def match_globs(files: Iterable[str], globs: Iterable[str]) -> list[str]:
    rxs = [
        re.compile("^" + _GLOB_TOK.sub(lambda m: _GLOB_MAP.get(m.group(0), re.escape(m.group(0))), g.replace("\\", "/")) + "$")
        for g in globs
        if g
    ]
    return sorted({norm_path(f) for f in files if any(rx.match(norm_path(f)) for rx in rxs)})


def validate_scope_glob(g: str) -> str | None:
    s = g.strip()
    if not s:
        return "empty glob"
    if s.startswith("/") or ".." in s.split("/"):
        return f"{s!r}: must be a repo-relative path"
    if any(c in s.split("/", 1)[0] for c in "*?["):
        return f"{s!r}: unanchored wildcard is too broad to pre-authorize"
    if "[" in s or "]" in s:
        return f"{s!r}: character classes [...] are not supported in globs"
    if "migration" in s.lower() and any(c in s for c in "*?["):
        return f"{s!r}: migration files must be listed as exact file paths"
    return None


def is_blanket(token: str) -> bool:
    return (token.endswith(":*") or token.startswith("test-skip:") or token == "silent-except:bare") and token != "ts-expect-error:*"


def validate_manifest(obj: Any) -> tuple[dict[str, Any] | None, list[str]]:
    if obj is None:
        return {
            "schema": 1,
            "gate": [],
            "protect": [],
            "pytest": list(DEFAULT_PYTEST),
            "suppressions": {"allow": []},
            "verify": [],
            "repro": {},
            "examiner_configs": [],
        }, []
    if not isinstance(obj, dict):
        return None, ["manifest must be a JSON object"]
    errs: list[str] = []
    if obj.get("schema") != 1:
        errs.append("schema must be 1")
    if unknown := sorted(set(obj) - MANIFEST_KEYS):
        errs.append(f"unknown top-level keys {unknown}")
    gate, names = obj.get("gate", []), set()
    if not isinstance(gate, list):
        errs.append("gate must be a list")
        gate = []
    for g in gate:
        if not (isinstance(g, dict) and isinstance(g.get("name"), str) and g["name"].strip() and isinstance(g.get("cmd"), str) and g["cmd"].strip()):
            errs.append(f"gate entry needs non-empty string name and cmd: {g!r}")
        elif g["name"].strip() in names:
            errs.append(f"duplicate gate name {g['name']!r}")
        else:
            names.add(g["name"].strip())
    protect = obj.get("protect", [])
    if not (isinstance(protect, list) and all(isinstance(p, str) for p in protect)):
        errs.append("protect must be a list of strings")
        protect = []
    errs += [f"protect: {e}" for p in protect if (e := validate_scope_glob(p))]
    runner = obj.get("pytest", list(DEFAULT_PYTEST))
    if not (isinstance(runner, list) and runner and all(isinstance(x, str) and x.strip() for x in runner)):
        errs.append("pytest must be a non-empty list of strings")
    sup = obj.get("suppressions", {"allow": []})
    allow = sup.get("allow", []) if isinstance(sup, dict) else None
    if not isinstance(allow, list) or (isinstance(sup, dict) and set(sup) - {"allow"}):
        errs.append('suppressions must be {"allow": [...]}')
        allow = []
    for a in allow:
        rule = a.get("rule") if isinstance(a, dict) else None
        paths = a.get("paths") if isinstance(a, dict) else None
        if not (isinstance(rule, str) and re.fullmatch(r"[a-z-]+:\S+", rule) and rule.split(":", 1)[0] in TOKEN_KINDS):
            errs.append(f"allow rule {rule!r} is not a normalized suppression token")
        elif is_blanket(rule):
            errs.append(f"allow rule {rule!r} is blanket or test-weakening and can never be allow-listed")
        if not (isinstance(paths, list) and paths and all(isinstance(p, str) and p.strip() and not any(c in p for c in "*?[") for p in paths)):
            errs.append(f"allow paths for {rule!r} must be a non-empty list of exact file paths")
        if not (isinstance(a, dict) and isinstance(a.get("reason"), str) and a["reason"].strip()):
            errs.append(f"allow entry for {rule!r} needs a non-empty reason")
    verify_raw = obj.get("verify", [])
    verify_out: list[dict[str, Any]] = []
    if not isinstance(verify_raw, list) or not isinstance(obj.get("repro", {}), dict):
        errs.append("verify must be a list and repro an object")
        verify_raw = [] if not isinstance(verify_raw, list) else verify_raw
    for v in verify_raw:
        if not isinstance(v, dict):
            errs.append(f"verify entry must be an object: {v!r}")
            continue
        if extra_vk := sorted(set(v) - {"name", "cmd", "covers", "artifacts"}):
            errs.append(f"verify entry has unknown keys {extra_vk}: {v!r}")
        vname = v.get("name").strip() if isinstance(v.get("name"), str) else ""
        vcmd = v.get("cmd") if isinstance(v.get("cmd"), str) and v.get("cmd", "").strip() else ""
        if not vname or not vcmd:
            errs.append(f"verify entry needs non-empty string name and cmd: {v!r}")
        elif vname in names:
            errs.append(f"duplicate gate/verify name {v['name']!r}")
        else:
            names.add(vname)
        vcovers_raw = v.get("covers")
        vcovers: list[str] = []
        if not (isinstance(vcovers_raw, list) and vcovers_raw and all(isinstance(c, str) and c.strip() for c in vcovers_raw)):
            errs.append(f"verify entry {vname or '<unnamed>'!r} needs a non-empty list of covers globs")
        else:
            for c in vcovers_raw:
                cg = norm_path(c)
                if ce := validate_scope_glob(cg):
                    errs.append(f"verify covers: {ce}")
                elif cg not in vcovers:
                    vcovers.append(cg)
        varts_raw = v.get("artifacts", [])
        varts: list[str] = []
        if not isinstance(varts_raw, list) or not all(isinstance(a, str) for a in varts_raw):
            errs.append(f"verify artifacts for {vname or '<unnamed>'!r} must be a list of relative file paths")
        else:
            for a in varts_raw:
                ca = a.strip()
                if not ca or "\\" in ca or ca.startswith("/") or any(seg in ("", ".", "..") for seg in ca.split("/")) or any(ch in ca for ch in "*?["):
                    errs.append(f"verify artifact {a!r} must be a normalized relative file path")
                elif ca not in varts:
                    varts.append(ca)
        if vname and vcmd and vcovers:
            verify_out.append({"name": vname, "cmd": vcmd, "covers": vcovers, "artifacts": varts})
    ex_cfg = obj.get("examiner_configs", [])
    if not (isinstance(ex_cfg, list) and all(isinstance(x, str) and x.strip() for x in ex_cfg)):
        errs.append("examiner_configs must be a list of glob strings")
        ex_cfg = []
    if errs:
        return None, errs
    return {
        "schema": 1,
        "gate": [{"name": g["name"].strip(), "cmd": g["cmd"].strip()} for g in gate],
        "protect": list(protect),
        "pytest": list(runner),
        "suppressions": {"allow": allow},
        "verify": verify_out,
        "repro": obj.get("repro", {}),
        "examiner_configs": list(ex_cfg),
    }, []


def select_verify_rules(verify_rules: Iterable[dict[str, Any]], changed_files: Iterable[str]) -> list[dict[str, Any]]:
    files = list(changed_files)
    out: list[dict[str, Any]] = []
    for v in verify_rules:
        norm_covers = list(dict.fromkeys(norm_path(c) for c in (v.get("covers") or []) if str(c).strip()))
        if matched := match_globs(files, norm_covers):
            out.append({
                "name": v["name"],
                "cmd": v["cmd"],
                "covers": norm_covers,
                "artifacts": list(v.get("artifacts") or []),
                "matched": matched,
            })
    return out


def check_protect_hits(changed_files: Iterable[str], manifest_protect: Iterable[str]) -> list[str]:
    """Always treat .devloop/manifest.json as self-protected alongside explicit manifest.protect globs."""
    globs: list[str] = [".devloop/manifest.json"]
    for raw in manifest_protect:
        g = norm_path(raw).rstrip("/")
        if not g:
            continue
        globs.append(g)
        if not any(ch in g for ch in "*?["):
            globs.append(f"{g}/**")
    return match_globs(changed_files, list(dict.fromkeys(globs)))


def classify_examiner_changes(
    status_entries: Iterable[tuple[str, str]],
    gate_cmds: Iterable[str],
    repo_files: Iterable[str],
    extra_config_globs: Iterable[str] = (),
) -> dict[str, list[str]]:
    """Heuristic examiner disclosure (~30 lines): warn-only, NEVER halts.

    Only flags Modified ('M'), Deleted ('D'), or Renamed ('R') EXISTING test/config/gate-referenced
    files. Newly added ('A') tests stay noise-free.
    """
    repo_set = {norm_path(p) for p in repo_files if p}
    gate_files: set[str] = set()
    for cmd in gate_cmds:
        try:
            tokens = shlex.split(cmd)
        except ValueError:
            tokens = cmd.split()
        for tok in tokens:
            cand = norm_path(tok.split("=", 1)[-1] if "=" in tok else tok)
            if cand in repo_set:
                gate_files.add(cand)
    config_globs = list(HARNESS_CONFIG_GLOBS) + list(extra_config_globs)
    modified_or_renamed: list[str] = []
    deleted_tests: list[str] = []
    config_changed: list[str] = []
    for raw_code, raw_path in status_entries:
        code = raw_code.strip().upper()[:1]
        if code not in ("M", "D", "R"):
            continue
        path = norm_path(raw_path)
        is_cfg = bool(match_globs([path], config_globs)) or path in gate_files
        is_test = bool(_TEST_PATH_RX.search(path))
        if is_cfg:
            config_changed.append(path)
        if is_test:
            if code == "D":
                deleted_tests.append(path)
            else:
                modified_or_renamed.append(path)
    return {
        "modified_or_renamed": sorted(set(modified_or_renamed)),
        "deleted_tests": sorted(set(deleted_tests)),
        "config_changed": sorted(set(config_changed)),
    }


def parse_acceptance_specs(raw_items: Iterable[str]) -> tuple[list[dict[str, Any]], list[str]]:
    """Parse language-agnostic acceptance items: `pass: <cmd>`, `red: <cmd>`, `show: <cmd>`."""
    items: list[dict[str, Any]] = []
    errs: list[str] = []
    for idx, raw in enumerate(raw_items, 1):
        s = str(raw or "").strip()
        if not s:
            continue
        m = re.match(r"^(pass|red|show)\s*:\s*(.+)$", s, re.I)
        if m:
            kind = m.group(1).lower()
            cmd = m.group(2).strip()
        else:
            kind = "pass"
            cmd = s
        if not cmd:
            errs.append(f"acceptance[{idx}]: empty command")
            continue
        items.append({"id": f"A{idx}", "kind": kind, "cmd": cmd})
    return items, errs


def parse_contract_goal(raw_goal: str, extra_non_goals: Iterable[str] = (), mechanism: str = "") -> dict[str, Any]:
    """Extract Goal, Mechanism, and Non-goal clauses from --goal text + explicit flags."""
    goal_lines: list[str] = []
    non_goals: list[str] = [ng.strip() for ng in extra_non_goals if str(ng).strip()]
    mech = mechanism.strip()
    for line in (raw_goal or "").splitlines():
        s = line.strip()
        if not s:
            continue
        if m := re.match(r"^non-goal\s*:\s*(.+)$", s, re.I):
            non_goals.append(m.group(1).strip())
        elif m := re.match(r"^mechanism\s*:\s*(.+)$", s, re.I):
            if not mech:
                mech = m.group(1).strip()
        elif m := re.match(r"^goal\s*:\s*(.+)$", s, re.I):
            goal_lines.append(m.group(1).strip())
        else:
            goal_lines.append(s)
    return {
        "goal": "\n".join(goal_lines).strip() or (raw_goal or "").strip(),
        "mechanism": mech,
        "non_goals": list(dict.fromkeys(ng for ng in non_goals if ng)),
    }


def truncate_findings(findings: list[dict[str, Any]], max_items: int) -> tuple[list[dict[str, Any]], int]:
    """Deterministically rank findings by severity and truncate to K."""
    rank = {"blocker": 0, "high": 1, "important": 2, "medium": 3, "low": 4}
    ordered = sorted(
        findings,
        key=lambda f: (
            rank.get(str(f.get("severity") or "low").lower(), 9),
            str(f.get("file") or ""),
            int(f.get("line") or 0),
            str(f.get("summary") or ""),
        ),
    )
    if len(ordered) <= max_items:
        return ordered, 0
    return ordered[:max_items], len(ordered) - max_items


def validate_disposition(action: str, reason: str | None, note: str | None) -> str | None:
    if action not in ("adopt", "defer", "reject"):
        return f"invalid disposition action {action!r}; expected adopt|defer|reject"
    if action == "reject":
        if reason not in ("false_positive", "out_of_scope", "disproportionate", "wont_fix"):
            return f"reject requires --reason in false_positive|out_of_scope|disproportionate|wont_fix (got {reason!r})"
        if not str(note or "").strip():
            return "reject requires a one-line --note explaining why"
    return None


def eval_family_quota_ok(
    family_cfg: dict[str, Any],
    raw_entries: list[Any],
    quota_policy: dict[str, Any],
    *,
    parse_balance_fn: Any,
    metered_channels: set[str] | None = None,
) -> tuple[bool, str]:
    """Pure quota floor check for one reviewer family using existing role_floors / balance_floors."""
    sources = [s for s in (family_cfg.get("quota_sources") or []) if isinstance(s, dict)]
    if not sources or not raw_entries:
        return True, "unmetered"
    ignored = {str(w).lower() for w in (quota_policy.get("ignored_windows") or [])}
    rfl = (quota_policy.get("role_floors") or {}).get("reviewer") or {"5h": 10.0, "7d": 8.0}
    f5 = float(rfl.get("5h", 10.0))
    f7 = float(rfl.get("7d", 8.0))
    bfloors = quota_policy.get("balance_floors") or {}

    for src in sources:
        prov = str(src.get("provider") or "").strip()
        kind = str(src.get("kind") or "subscription").strip()
        pool_filter = src.get("pool")
        user_filter = src.get("user")
        matches = [
            e for e in raw_entries
            if isinstance(e, dict)
            and e.get("provider") == prov
            and (not user_filter or e.get("user") == user_filter)
            and (
                (kind == "subscription" and e.get("kind") in ("subscription", "plan", None))
                or e.get("kind") == kind
            )
        ]
        if not matches:
            src_channel = "agy-cli" if prov == "agy-cli" else "magpie"
            if metered_channels is not None and src_channel not in metered_channels:
                continue
            return False, f"provider `{prov}` missing from quota snapshot"
        for entry in matches:
            if entry.get("error"):
                return False, f"{prov}: {entry['error']}"
            if kind == "balance":
                if entry.get("balance") is None:
                    continue
                amt, cur = parse_balance_fn(entry.get("balance"))
                if amt is None or cur is None:
                    return False, f"{prov}: unparseable balance"
                fl = float(src.get("floor", bfloors.get(cur, bfloors.get("default", 0.0))))
                if amt <= fl:
                    return False, f"{prov}: balance {amt} <= floor {fl} {cur}"
                continue
            for w in entry.get("windows") or []:
                if not isinstance(w, dict):
                    continue
                wn = str(w.get("name") or "")
                if wn.lower() in ignored or w.get("unlimited") is True:
                    continue
                if pool_filter:
                    wp = w.get("pool")
                    if (wp is not None and wp != pool_filter) or (wp is None and str(pool_filter).lower() not in wn.lower()):
                        continue
                rem = w.get("remaining")
                if not isinstance(rem, (int, float)) or isinstance(rem, bool):
                    continue
                low_w = wn.lower()
                floor = f5 if ("5h" in low_w or "5 hour" in low_w) else f7 if ("7d" in low_w or "7 day" in low_w or "week" in low_w) else max(f5, f7)
                if float(rem) < floor:
                    resets = w.get("resetsAt") or "unknown"
                    return False, f"{prov}/{wn}: {rem:.1f}% < {floor:.1f}% (resets {resets})"
    return True, "ok"


# ---------------------------------------------------------------------------
# Diff hunk parser & whole-file suppression scanner (Python + JS/TS + audit)
# ---------------------------------------------------------------------------

def _parse_diff_path(raw: str) -> str:
    if raw == "/dev/null":
        return raw
    if raw.startswith('"'):
        out = bytearray()
        i, n = 1, len(raw)
        while i < n and raw[i] != '"':
            ch = raw[i]
            if ch == "\\" and i + 1 < n:
                nxt = raw[i + 1]
                if nxt in _GIT_C_ESC:
                    out.append(_GIT_C_ESC[nxt])
                    i += 2
                    continue
                if i + 3 < n and all(c in "01234567" for c in raw[i + 1:i + 4]):
                    out.append(int(raw[i + 1:i + 4], 8))
                    i += 4
                    continue
            out.extend(ch.encode("utf-8"))
            i += 1
        decoded = out.decode("utf-8", "replace")
    else:
        decoded = raw.split("\t", 1)[0]
    return decoded[2:] if decoded[:2] in ("a/", "b/") else decoded


def hunk_lines(diff: str) -> dict[str, tuple[set[int], set[int]]]:
    out: dict[str, tuple[set[int], set[int]]] = {}
    path, old, header = None, None, False
    for raw_line in diff.split("\n"):
        line = raw_line[:-1] if raw_line.endswith("\r") else raw_line
        if line.startswith("diff --git "):
            path, old, header = None, None, True
        elif header and line.startswith("--- "):
            old = _parse_diff_path(line[4:])
        elif header and line.startswith("+++ "):
            new = _parse_diff_path(line[4:])
            path = new if new != "/dev/null" else (old or "")
            out.setdefault(path, (set(), set()))
        elif line.startswith("@@") and path is not None:
            header = False
            m = re.match(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", line)
            if m:
                a, b = int(m.group(1)), int(m.group(2) if m.group(2) is not None else 1)
                c, d = int(m.group(3)), int(m.group(4) if m.group(4) is not None else 1)
                out[path][0].update(range(a, a + b))
                out[path][1].update(range(c, c + d))
    return out


def _codes(raw: str | None, star: str, upper: bool = False) -> list[str]:
    codes = [c for c in re.split(r"[\s,]+", raw or "") if c]
    return [f"{star}:{c.upper() if upper else c}" for c in codes] or [f"{star}:*"]


def _py_comment_tokens(comment: str) -> list[str]:
    toks: list[str] = []
    for seg in comment.split("#")[1:]:
        s = seg.strip()
        if m := re.match(r"(?i)((?:ruff|flake8)\s*:\s*)?noqa\b(?:\s*:\s*([A-Z]+[0-9]+(?:[\s,]+[A-Z]+[0-9]+)*))?", s):
            toks += _codes(m.group(2), "file-noqa" if m.group(1) else "noqa", upper=True)
        elif m := re.match(r"type:\s*ignore\b(?:\[([^\]]*)\])?", s):
            toks += _codes(m.group(1), "type-ignore")
        elif m := re.match(r"pyright:\s*ignore\b(?:\[([^\]]*)\])?", s):
            toks += _codes(m.group(1), "pyright-ignore")
        elif m := re.match(r"pylint:\s*disable(?:-next)?\s*=\s*([\w\-]+(?:\s*,\s*[\w\-]+)*)", s):
            toks += _codes(m.group(1), "pylint-disable")
        elif m := re.match(r"nosec\b(?:\s+([A-Z]\d+(?:[\s,]+[A-Z]\d+)*))?", s):
            toks += _codes(m.group(1), "nosec")
        elif re.match(r"pragma:\s*no\s*(?:cover|branch)\b", s):
            toks.append("no-cover:*")
    return toks


def _is_trivial_except_body(body: list[ast.stmt]) -> bool:
    if not body:
        return False
    for stmt in body:
        if isinstance(stmt, ast.Pass):
            continue
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and (
            stmt.value.value in (Ellipsis, None) or isinstance(stmt.value.value, str)
        ):
            continue
        return False
    return True


def _py_markers(text: str, shortcut_lines: set[int]) -> tuple[dict[str, list[int]], list[tuple[int, str]]]:
    toks: dict[str, list[int]] = {}
    comments: list[tuple[int, str]] = []
    stream = list(tokenize.generate_tokens(io.StringIO(text).readline))
    code = [t for t in stream if t.type in (tokenize.NAME, tokenize.OP)]
    for t in stream:
        if t.type == tokenize.COMMENT:
            if t.start[0] in shortcut_lines:
                comments.append((t.start[0], t.string))
            ctoks = _py_comment_tokens(t.string)
            for tok in ctoks:
                toks.setdefault(tok, []).append(t.start[0])
            if not ctoks and not _SHORTCUT_RX.match(t.string.strip()) and _EXCUSE_COMMENT_RX.search(t.string):
                toks.setdefault("excuse-comment:*", []).append(t.start[0])
    for j, t in enumerate(code):
        if t.type != tokenize.NAME or (j and code[j - 1].string == "."):
            continue
        parts, k = [t.string], j
        while k + 2 < len(code) and code[k + 1].string == "." and code[k + 2].type == tokenize.NAME:
            parts.append(code[k + 2].string)
            k += 2
        dotted = ".".join(parts)
        if dotted in TEST_SKIP_NAMES:
            toks.setdefault(f"test-skip:{dotted}", []).append(t.start[0])
    try:
        tree = ast.parse(text)
    except SyntaxError:
        tree = None
    if tree is not None:
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler) and _is_trivial_except_body(node.body):
                if node.type is None:
                    toks.setdefault("silent-except:bare", []).append(node.lineno)
                elif isinstance(node.type, ast.Name) and node.type.id in ("Exception", "BaseException"):
                    toks.setdefault("silent-except:Exception", []).append(node.lineno)
    return toks, comments


def _js_rules(kind: str, rest: str) -> list[str]:
    rest = re.split(r"\s--|:", rest.replace("*/", ""), maxsplit=1)[0]
    return _codes(rest.replace(",", " "), kind)


def _js_comment_tokens(body: str, is_block: bool, line_start: bool) -> list[str]:
    toks: list[str] = []
    if body.startswith("@ts-ignore"):
        toks.append("ts-ignore:*")
    elif body.startswith("@ts-nocheck"):
        toks.append("ts-nocheck:*")
    elif body.startswith("@ts-expect-error"):
        toks.append("ts-expect-error:*")
    elif (is_block or line_start) and (m := re.match(r"eslint-disable(-next-line|-line)?(?=\s|\*/|$)(.*)", body)):
        kind = {"-next-line": "eslint-disable-next-line", "-line": "eslint-disable-line"}.get(m.group(1) or "", "eslint-disable-block")
        toks += _js_rules(kind, m.group(2))
    elif (not is_block) and (m := re.match(r"eslint-disable-(next-line|line)(?=\s|$)(.*)", body)):
        toks += _js_rules(f"eslint-disable-{m.group(1)}", m.group(2))
    elif m := re.match(r"biome-ignore\S*\s+(.*)", body):
        toks += _js_rules("biome-ignore", m.group(1))
    elif re.match(r"(?:istanbul|c8|v8)\s+ignore\b", body):
        toks.append("cov-ignore:*")
    return toks


_JS_REGEX_PREV = set("([{:;,=!?&|~^+-*%<>") | {"${", "=>", "??"}
_JS_REGEX_KW = {"return", "case", "throw", "typeof", "void", "delete", "in", "instanceof", "of", "yield", "await", "new", "else", "do"}
_JS_CTRL_PAREN_KW = {"if", "while", "for", "with", "switch", "catch"}
_JS_BLOCK_KW = {"else", "do", "try", "finally", "catch", "static"}
_JS_EXPR_OP = set("([,=!?&|~^+-*%<>/") | {"${", "??"}
_JS_EXPR_KW = {"return", "throw", "typeof", "void", "delete", "in", "instanceof", "of", "yield", "await", "new", "case", "extends"}
_JS_LT_RX = re.compile(r"[\n\r\u2028\u2029]")
_JS_NON_LF_LT_RX = re.compile(r"[\r\u2028\u2029]")


def _js_markers(text: str, shortcut_lines: set[int]) -> tuple[dict[str, list[int]], list[tuple[int, str]]]:
    toks: dict[str, list[int]] = {}
    line_comments: list[tuple[int, str]] = []
    state = "code"
    brace_stack: list[str] = []
    catch_body_stack: list[int | None] = []
    catch_stage: tuple[Any, ...] | None = None
    paren_stack: list[str] = []
    bracket_depth = 0
    ternary_stack: list[int] = [0]
    class_stack: list[list[str]] = [[]]
    pending_fn: str | None = None
    async_expr = False
    colon_is_stmt = False
    seen_nl = False
    in_regex_cls = False
    ln = 1
    line_has_code = False
    last_tok = ""
    line_start_state: dict[int, str] = {1: "code"}
    i, n = 0, len(text)

    def _in_expr() -> bool:
        if last_tok in ("return", "throw", "yield") and seen_nl:
            return False
        return (last_tok in _JS_EXPR_OP or last_tok in _JS_EXPR_KW or last_tok == "=>"
                or (last_tok == ":" and not colon_is_stmt))

    while i < n:
        ch = text[i]
        if state == "code":
            if ch == "\n":
                ln += 1
                line_has_code = False
                seen_nl = True
                line_start_state[ln] = "code"
                i += 1
                continue
            if ch in ("\r", "\u2028", "\u2029"):
                seen_nl = True
                if ch != "\r" or i + 1 >= n or text[i + 1] != "\n":
                    line_has_code = False
                i += 1
                continue
            if ch in " \t":
                i += 1
                continue
            if ch == "/" and i + 1 < n and text[i + 1] == "/":
                m_end = _JS_LT_RX.search(text, i + 2)
                end = m_end.start() if m_end else n
                body = text[i + 2:end]
                if ln in shortcut_lines and not line_has_code:
                    line_comments.append((ln, "//" + body))
                jtoks = _js_comment_tokens(body.strip(), is_block=False, line_start=not line_has_code)
                for tok in jtoks:
                    toks.setdefault(tok, []).append(ln)
                if not jtoks and not _SHORTCUT_RX.match("//" + body.rstrip()) and _EXCUSE_COMMENT_RX.search(body):
                    toks.setdefault("excuse-comment:*", []).append(ln)
                i = end
                continue
            if ch == "/" and i + 1 < n and text[i + 1] == "*":
                start_ln, start_has_code = ln, line_has_code
                end = text.find("*/", i + 2)
                raw = text[i + 2:end if end != -1 else n]
                for off, seg in enumerate(raw.split("\n")):
                    cur_ln = start_ln + off
                    if off > 0:
                        line_start_state[cur_ln] = "block"
                    cleaned = seg.rstrip("\r").lstrip("* \t").strip()
                    btoks = _js_comment_tokens(cleaned, is_block=True, line_start=(off > 0 or not start_has_code))
                    for tok in btoks:
                        toks.setdefault(tok, []).append(cur_ln)
                    if not btoks and cleaned and _EXCUSE_COMMENT_RX.search(cleaned):
                        toks.setdefault("excuse-comment:*", []).append(cur_ln)
                nl_cnt = raw.count("\n")
                ln = start_ln + nl_cnt
                if nl_cnt > 0 or _JS_NON_LF_LT_RX.search(raw):
                    line_has_code = False
                    seen_nl = True
                i = (end + 2) if end != -1 else n
                continue
            if catch_body_stack and catch_body_stack[-1] is not None and ch not in ("}", ";"):
                catch_body_stack[-1] = None
            if catch_stage is not None:
                if catch_stage[0] == "kw" and ch not in ("(", "{"):
                    catch_stage = None
                elif catch_stage[0] == "ready" and ch != "{":
                    catch_stage = None
            if ch in ("'", '"'):
                state = "sq" if ch == "'" else "dq"
                line_has_code, seen_nl, pending_fn, last_tok = True, False, None, ch
                i += 1
            elif ch == "`":
                state = "tmpl"
                line_has_code, seen_nl, pending_fn, last_tok = True, False, None, "`"
                i += 1
            elif ch == "=" and i + 1 < n and text[i + 1] == ">":
                line_has_code, seen_nl, pending_fn, last_tok = True, False, None, "=>"
                i += 2
            elif ch in ("+", "-") and i + 1 < n and text[i + 1] == ch:
                line_has_code, seen_nl, pending_fn, last_tok = True, False, None, ch * 2
                i += 2
            elif ch == "?" and i + 1 < n and text[i + 1] == "." and not (i + 2 < n and text[i + 2].isdigit()):
                line_has_code, seen_nl, pending_fn, last_tok = True, False, None, "."
                i += 2
            elif ch == "?" and i + 1 < n and text[i + 1] == "?":
                line_has_code, seen_nl, pending_fn, last_tok = True, False, None, "??"
                i += 2
            elif ch == "?":
                line_has_code, seen_nl, pending_fn = True, False, None
                k = i + 1
                while k < n and text[k] in " \t\r\n":
                    k += 1
                if k < n and text[k] not in (")", ",", ";", "}", "]"):
                    ternary_stack[-1] += 1
                last_tok = "?"
                i += 1
            elif ch == ":":
                line_has_code, seen_nl, pending_fn = True, False, None
                if ternary_stack[-1] > 0:
                    ternary_stack[-1] -= 1
                    colon_is_stmt = False
                else:
                    colon_is_stmt = (not paren_stack and bracket_depth == 0
                                     and (not brace_stack or brace_stack[-1] == "stmt"))
                last_tok = ":"
                i += 1
            elif ch == "(":
                if catch_stage is not None and catch_stage[0] == "kw":
                    catch_stage = ("param", catch_stage[1], len(paren_stack))
                if pending_fn is not None:
                    paren_stack.append(pending_fn)
                    pending_fn = None
                elif last_tok in _JS_CTRL_PAREN_KW:
                    paren_stack.append("ctrl")
                else:
                    paren_stack.append("expr")
                ternary_stack.append(0)
                class_stack.append([])
                line_has_code, seen_nl, last_tok = True, False, "("
                i += 1
            elif ch == ")":
                pk = paren_stack.pop() if paren_stack else "expr"
                if catch_stage is not None and catch_stage[0] == "param" and len(paren_stack) == catch_stage[2]:
                    catch_stage = ("ready", catch_stage[1])
                if len(ternary_stack) > 1:
                    ternary_stack.pop()
                if len(class_stack) > 1:
                    class_stack.pop()
                line_has_code, seen_nl, pending_fn = True, False, None
                last_tok = ")stmt" if pk == "ctrl" else ")fnexpr" if pk == "expr_fn" else ")fndecl" if pk == "stmt_fn" else ")"
                i += 1
            elif ch == "[":
                bracket_depth += 1
                ternary_stack.append(0)
                class_stack.append([])
                line_has_code, seen_nl, pending_fn, last_tok = True, False, None, "["
                i += 1
            elif ch == "]":
                bracket_depth = max(0, bracket_depth - 1)
                if len(ternary_stack) > 1:
                    ternary_stack.pop()
                if len(class_stack) > 1:
                    class_stack.pop()
                line_has_code, seen_nl, pending_fn, last_tok = True, False, None, "]"
                i += 1
            elif ch == "{":
                if class_stack[-1]:
                    bkind = class_stack[-1].pop()
                elif last_tok in ("", ";", "}stmt", ")stmt", ")fndecl", "=>") or last_tok in _JS_BLOCK_KW:
                    bkind = "stmt"
                elif last_tok == "{":
                    bkind = "stmt" if (brace_stack and brace_stack[-1] == "stmt") else "expr"
                elif last_tok == ":":
                    bkind = "stmt" if colon_is_stmt else "expr"
                elif last_tok == ")":
                    bkind = "stmt"
                elif last_tok == ")fnexpr":
                    bkind = "expr"
                elif (seen_nl and last_tok not in _JS_EXPR_OP
                      and (last_tok not in _JS_EXPR_KW or last_tok in ("return", "throw", "yield"))
                      and not paren_stack and bracket_depth == 0
                      and (not brace_stack or brace_stack[-1] == "stmt")):
                    bkind = "stmt"
                else:
                    bkind = "expr"
                brace_stack.append(bkind)
                if catch_stage is not None and catch_stage[0] in ("kw", "ready"):
                    catch_body_stack.append(catch_stage[1])
                    catch_stage = None
                else:
                    catch_body_stack.append(None)
                ternary_stack.append(0)
                class_stack.append([])
                line_has_code, seen_nl, pending_fn, last_tok = True, False, None, "{"
                i += 1
            elif ch == "}":
                bkind = brace_stack.pop() if brace_stack else "stmt"
                c_ln = catch_body_stack.pop() if catch_body_stack else None
                if c_ln is not None:
                    toks.setdefault("silent-except:catch", []).append(c_ln)
                if len(ternary_stack) > 1:
                    ternary_stack.pop()
                if len(class_stack) > 1:
                    class_stack.pop()
                pending_fn, line_has_code, seen_nl = None, True, False
                if bkind == "tmpl":
                    state, last_tok = "tmpl", "`"
                else:
                    last_tok = "}stmt" if bkind == "stmt" else "}expr"
                i += 1
            elif ch == "/":
                line_has_code, seen_nl, pending_fn = True, False, None
                if last_tok in ("", ")stmt", "}stmt") or last_tok in _JS_REGEX_PREV or last_tok in _JS_REGEX_KW:
                    state, in_regex_cls = "regex", False
                else:
                    last_tok = "/"
                i += 1
            elif ch.isalpha() or ch in ("_", "$"):
                j = i + 1
                while j < n and (text[j].isalnum() or text[j] in ("_", "$")):
                    j += 1
                word = text[i:j]
                if last_tok == ".":
                    last_tok, pending_fn = "prop", None
                else:
                    if word == "catch":
                        catch_stage = ("kw", ln)
                    if word == "async":
                        async_expr, pending_fn = _in_expr(), None
                    elif word == "function":
                        is_expr = async_expr if (last_tok == "async" and not seen_nl) else _in_expr()
                        pending_fn = "expr_fn" if is_expr else "stmt_fn"
                    elif word == "class":
                        class_stack[-1].append("expr" if _in_expr() else "stmt")
                        pending_fn = None
                    elif pending_fn is not None and last_tok not in ("function", "*"):
                        pending_fn = None
                    last_tok = word
                line_has_code, seen_nl = True, False
                i = j
            else:
                if ch == ";":
                    pending_fn = None
                    class_stack[-1].clear()
                    ternary_stack[-1] = 0
                elif ch != "*":
                    pending_fn = None
                line_has_code, seen_nl, last_tok = True, False, ch
                i += 1
        elif state in ("sq", "dq"):
            q = "'" if state == "sq" else '"'
            if ch == "\\" and i + 1 < n:
                if text[i + 1] == "\n":
                    ln += 1
                    line_start_state[ln] = state
                i += 2
            elif ch == "\n":
                ln += 1
                state, line_has_code, seen_nl = "code", False, True
                line_start_state[ln] = "code"
                i += 1
            elif ch == q:
                state = "code"
                i += 1
            else:
                i += 1
        elif state == "tmpl":
            if ch == "\\" and i + 1 < n:
                if text[i + 1] == "\n":
                    ln += 1
                    line_start_state[ln] = "tmpl"
                i += 2
            elif ch == "\n":
                ln += 1
                line_start_state[ln] = "tmpl"
                i += 1
            elif ch == "$" and i + 1 < n and text[i + 1] == "{":
                brace_stack.append("tmpl")
                catch_body_stack.append(None)
                ternary_stack.append(0)
                class_stack.append([])
                state, seen_nl, last_tok = "code", False, "${"
                i += 2
            elif ch == "`":
                state, last_tok = "code", "`"
                i += 1
            else:
                i += 1
        elif state == "regex":
            if ch == "\\" and i + 1 < n and text[i + 1] != "\n":
                i += 2
            elif ch == "\n":
                ln += 1
                state, line_has_code, seen_nl = "code", False, True
                line_start_state[ln] = "code"
                i += 1
            elif ch == "[":
                in_regex_cls = True
                i += 1
            elif ch == "]":
                in_regex_cls = False
                i += 1
            elif ch == "/" and not in_regex_cls:
                state, last_tok = "code", "regex"
                i += 1
            else:
                i += 1
    for n_ln, raw_ln in enumerate(text.split("\n"), 1):
        if line_start_state.get(n_ln) == "code" and _JS_SKIP_RX.match(raw_ln.lstrip()):
            toks.setdefault("test-skip:*", []).append(n_ln)
    return toks, line_comments


def scan_markers(
    path: str, base_text: str, cand_text: str, removed: set[int], added: set[int],
) -> tuple[dict[str, dict[str, list[int]]], list[dict[str, Any]], list[dict[str, Any]]]:
    ext = "." + path.rsplit(".", 1)[-1].lower() if "." in path.rsplit("/", 1)[-1] else ""
    sides: dict[str, dict[str, list[int]]] = {"removed": {}, "added": {}}
    audit: list[dict[str, Any]] = []
    cand_lines = cand_text.splitlines()
    if ext in PY_EXT:
        try:
            sides["removed"] = _py_markers(base_text, set())[0] if base_text else {}
            sides["added"], _ = _py_markers(cand_text, added) if cand_text else ({}, [])
        except (tokenize.TokenError, IndentationError, SyntaxError) as exc:
            return {"removed": {}, "added": {}}, [], [{"file": path, "line": None, "text": f"tokenize failed: {exc}"}]
    elif ext in JS_EXT:
        sides["removed"] = _js_markers(base_text, set())[0] if base_text else {}
        sides["added"], _ = _js_markers(cand_text, added) if cand_text else ({}, [])
    elif ext in AUDIT_EXT:
        audit += [
            {"file": path, "line": n, "text": cand_lines[n - 1].strip()[:160]}
            for n in sorted(added)
            if 1 <= n <= len(cand_lines) and _AUDIT_RX.search(cand_lines[n - 1])
        ]
    # Axiom 2: heuristic excuse-comment stays warn-only audit disclosure, never a hard block.
    exc_base = sides["removed"].pop("excuse-comment:*", [])
    exc_cand = sides["added"].pop("excuse-comment:*", [])
    if len(exc_cand) > len(exc_base):
        new_exc = [ln for ln in exc_cand if not added or ln in added]
        for ln in new_exc:
            txt = cand_lines[ln - 1].strip()[:160] if 1 <= ln <= len(cand_lines) else "excuse-comment"
            audit.append({"file": path, "line": ln, "text": f"[excuse-comment] {txt}"})
    return sides, [], audit


def net_unauthorized_suppressions(
    changed_texts: dict[str, tuple[str, str, set[int], set[int]]],
    allow_list: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Compute net-added unauthorized suppressions + multi-lang audit hits across changed files."""
    hits: list[dict[str, Any]] = []
    audits: list[dict[str, Any]] = []
    for rel, (base_txt, cand_txt, rem_lns, add_lns) in sorted(changed_texts.items()):
        sides, _, file_audits = scan_markers(rel, base_txt, cand_txt, rem_lns, add_lns)
        audits.extend(file_audits)
        for tok, cand_lns in sorted(sides["added"].items()):
            base_cnt = len(sides["removed"].get(tok) or [])
            net = len(cand_lns) - base_cnt
            if net <= 0:
                continue
            allowed = not is_blanket(tok) and any(
                a.get("rule") == tok and rel in (a.get("paths") or []) for a in allow_list
            )
            if not allowed:
                report_lns = [ln for ln in cand_lns if ln in add_lns] if add_lns else cand_lns
                hits.append({"file": rel, "token": tok, "net": net, "lines": report_lns or cand_lns})
    return hits, audits
