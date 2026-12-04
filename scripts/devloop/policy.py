"""Pure v4 review policy: artifact classification, P2/P4 blocking rules, round funnel, impact gate, council table.

Every function here is deterministic and side-effect free; git/file lookups are injected as callables.
"""

from __future__ import annotations

import ast
from decimal import Decimal, InvalidOperation
import difflib
import hashlib
import io
import json
import posixpath
import re
import tokenize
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
TASK_ROOTS = (".devloop/tasks", ".trellis/tasks")
EPHEMERAL_ROOT = ".devloop/.runtime/tasks"
ALL_TASK_ROOTS = (*TASK_ROOTS, EPHEMERAL_ROOT)
P2_R1_CLASSES = {"irreversible", "contract_conflict", "untestable_acceptance"}
P2_R2_CLASSES = {"irreversible", "contract_conflict"}
# Files whose main purpose is lint/type/test configuration: changing them can silently weaken a gate.
HARNESS_GLOBS = [
    "**/eslint.config.*", "**/.eslintrc*", "**/biome.json*", "**/ruff.toml", "**/.ruff.toml", "**/.flake8", "**/mypy.ini",
    "**/pyrightconfig.json", "**/.pylintrc", "**/pytest.ini", "**/tox.ini", "**/conftest.py", "**/jest.config.*",
    "**/vitest.config.*", "**/.golangci.y*ml", "**/.swiftlint.yml", "**/.pre-commit-config.yaml", "**/tsconfig*.json",
    "**/jsconfig*.json", "**/.npmrc", "**/.yarnrc*", "**/pnpm-workspace.yaml",
]
TEST_GLOBS = ["**/tests/**", "**/__tests__/**", "**/test_*", "**/*_test.*", "**/*.test.*", "**/*.spec.*"]
RULE_GLOBS = ["REVIEW.md", ".trellis/spec/**", ".devloop/**", "AGENTS.md", "CLAUDE.md", *HARNESS_GLOBS]
RULE_EXCLUDE = [".devloop/tasks/**", ".devloop/decisions.jsonl"]  # `.devloop/**` would otherwise match task docs
RULE_TEST_GLOBS = RULE_GLOBS + TEST_GLOBS
LEGACY_RULE_TEST_GLOBS = ["REVIEW.md", ".trellis/spec/**", *TEST_GLOBS]  # v3 runs keep the v3 drift set
SPEC_PROSE_GLOBS = [".trellis/spec/**"]
MIGRATION_GLOBS = ["**/migrations/**", "**/migration/**"]
LINE_TOLERANCE = 2  # a finding may cite a line adjacent to the edited hunk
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


def rule_test_hits(files: Iterable[str]) -> list[str]:
    fs = list(files)
    return sorted(set(match_globs(fs, RULE_TEST_GLOBS)) - set(match_globs(fs, RULE_EXCLUDE)))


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


def line_of(raw_line: Any) -> int | None:
    m = re.match(r"\s*(\d+)", str(raw_line if raw_line is not None else ""))
    return int(m.group(1)) if m else None


def ref_line(raw_ref: Any) -> int | None:
    m = re.search(r":(\d+)(?:[-:]\d+)?$", str(raw_ref or "").strip().strip("`"))
    return int(m.group(1)) if m else None


def near(line: int | None, lines: set[int] | None) -> bool:
    """File-level when no line or no hunk info; otherwise within LINE_TOLERANCE of an edited line."""
    return line is None or not lines or any(abs(line - c) <= LINE_TOLERANCE for c in lines)


_SHELL_GROUP_OPEN = {"{": "}", "if": "fi", "while": "done", "until": "done", "for": "done", "case": "esac"}
_SHELL_GROUP_CLOSE = {"}", "fi", "done", "esac"}


def _shell_tokens_scoped(cmd: str) -> list[tuple[str, Any]]:
    """POSIX-sh tokenizer preserving subshells `( ... )`, compound groups, pipelines `|`, `&&`/`||`, `&`, and `;`/`\\n`."""
    tokens: list[tuple[str, Any]] = []
    cur: list[list[tuple[str, bool]]] = []
    buf: list[tuple[str, bool]] = []
    in_word, quote, i, n = False, "", 0, len(cmd)

    def _flush_word() -> None:
        nonlocal buf, in_word
        if in_word:
            cur.append(buf)
            buf, in_word = [], False

    def _emit_words(words: list[list[tuple[str, bool]]]) -> None:
        idx = 0
        while idx < len(words):
            w0, q0 = _tok_str(words[idx]), _tok_quoted(words[idx])
            if (not q0 and w0 in {"!", "then", "else", "elif", "do"} and idx + 1 < len(words)
                    and not _tok_quoted(words[idx + 1]) and _tok_str(words[idx + 1]) in (_SHELL_GROUP_OPEN.keys() | _SHELL_GROUP_CLOSE)):
                idx += 1
                continue
            if not q0 and w0 in _SHELL_GROUP_CLOSE:
                tokens.append(("close_group", w0))
                idx += 1
                continue
            if not q0 and w0 in _SHELL_GROUP_OPEN:
                tokens.append(("open_group", _SHELL_GROUP_OPEN[w0]))
                if w0 == "{":
                    idx += 1
                    continue
            tokens.append(("seg", words[idx:]))
            return

    def _flush_seg() -> None:
        nonlocal cur
        _flush_word()
        if cur:
            words = cur
            cur = []
            _emit_words(words)

    while i < n:
        ch = cmd[i]
        if quote == "'":
            if ch == "'":
                quote = ""
            else:
                buf.append((ch, True))
            i += 1
        elif quote == '"':
            if ch == "\\" and i + 1 < n and cmd[i + 1] in ('"', "\\", "$", "`", "\n"):
                if cmd[i + 1] != "\n":
                    buf.append((cmd[i + 1], True))
                i += 2
            elif ch == '"':
                quote = ""
                i += 1
            else:
                buf.append((ch, True))
                i += 1
        else:
            if ch == "#" and not in_word:
                nl = cmd.find("\n", i)
                _flush_seg()
                if nl != -1:
                    tokens.append(("nl", "\n"))
                i = n if nl == -1 else nl + 1
            elif ch == "\\" and i + 1 < n:
                if cmd[i + 1] != "\n":
                    buf.append((cmd[i + 1], True))
                    in_word = True
                i += 2
            elif ch in ("'", '"'):
                quote, in_word = ch, True
                i += 1
            elif ch in ("<", ">"):
                _flush_word()
                i += 2 if (i + 1 < n and cmd[i + 1] == "&") else 1
            elif ch == "&" and i + 1 < n and cmd[i + 1] == ">":
                _flush_word()
                i += 2
            elif ch in " \t\r":
                _flush_word()
                i += 1
            elif ch == "(":
                _flush_seg()
                tokens.append(("lparen", "("))
                i += 1
            elif ch == ")":
                _flush_seg()
                tokens.append(("rparen", ")"))
                i += 1
            elif ch in ("&", "|"):
                _flush_seg()
                if i + 1 < n and cmd[i + 1] == ch:
                    tokens.append(("and_or", ch * 2))
                    i += 2
                elif ch == "|" and i + 1 < n and cmd[i + 1] == "&":
                    tokens.append(("pipe", "|&"))
                    i += 2
                else:
                    tokens.append(("pipe" if ch == "|" else "bg", ch))
                    i += 1
            elif ch == "\n":
                _flush_seg()
                tokens.append(("nl", "\n"))
                i += 1
            elif ch == ";":
                _flush_seg()
                tokens.append(("seq", ";"))
                i += 1
            else:
                buf.append((ch, False))
                in_word = True
                i += 1
    _flush_seg()
    return tokens


def _shell_segments_meta(cmd: str) -> list[list[list[tuple[str, bool]]]]:
    """Minimal POSIX-sh command splitter returning per-character `(char, quoted)` lists for each word in each segment."""
    return [seg for kind, seg in _shell_tokens_scoped(cmd) if kind == "seg"]


def _tok_str(tok: list[tuple[str, bool]]) -> str:
    return "".join(ch for ch, _ in tok)


def _tok_quoted(tok: list[tuple[str, bool]]) -> bool:
    return any(q for _, q in tok)


def _tok_has_unquoted_glob(tok: list[tuple[str, bool]]) -> bool:
    for i, (ch, q) in enumerate(tok):
        if q:
            continue
        if ch in ("*", "?"):
            return True
        if ch == "[" and any(c == "]" and not q2 for c, q2 in tok[i + 1:]):
            return True
    return False


def _shell_segments(cmd: str) -> list[list[str]]:
    return [[_tok_str(t) for t in seg] for seg in _shell_segments_meta(cmd)]


def _shell_words(cmd: str) -> list[str]:
    return [w for seg in _shell_segments(cmd) for w in seg]


def registered_paths(checks: Iterable[str]) -> set[str]:
    """Exact path tokens of registered check commands (so `check.py` never matches `check.py.bak`)."""
    out: set[str] = set()
    for c in checks:
        out.update(norm_path(t.split("::", 1)[0]) for t in _shell_words(c) if t.strip())  # pytest `file::node` -> file
    return out


_ENV_ASSIGN_RX = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_PY_INTERP_RX = re.compile(r"^python(?:\d+(?:\.\d+)*)?$")
_SH_INTERPS = {"sh", "bash", "zsh"}
_OTHER_INTERPS = {"node", "bun", "deno", "tsx", "ruby", "perl"}
_LONG_CONFIG_FLAGS = {"--config", "--config-file", "--file", "--settings"}
_TIMEOUT_VAL_FLAGS = {"-k", "--kill-after", "-s", "--signal"}
_STDBUF_VAL_FLAGS = {"-i", "--input", "-o", "--output", "-e", "--error"}
_SHELL_PREFIX_KW = {"if", "elif", "then", "else", "do", "while", "until", "!", "{"}
_SHELL_CLOSE_KW = {"fi", "done", "esac", "}"}


def _join_cwd(cwd: str, rel: str) -> str:
    if not cwd or rel.startswith("/"):
        return rel
    joined = posixpath.normpath(posixpath.join(cwd, rel))
    return "" if joined == "." else joined


def _env_split_string(s: str) -> list[list[tuple[str, bool]]]:
    """Split an `env -S` string into literal argv tokens (quoted=True: `env -S` never shell-globs)."""
    toks: list[list[tuple[str, bool]]] = []
    buf: list[tuple[str, bool]] = []
    in_word = False
    quote = ""
    i, n = 0, len(s)
    while i < n:
        ch = s[i]
        if quote == "'":
            if ch == "'":
                quote = ""
            else:
                buf.append((ch, True))
            i += 1
        elif quote == '"':
            if ch == "\\" and i + 1 < n:
                nx = s[i + 1]
                buf.append(({"t": "\t", "n": "\n", "r": "\r", "_": " "}.get(nx, nx), True))
                i += 2
            elif ch == '"':
                quote = ""
                i += 1
            else:
                buf.append((ch, True))
                i += 1
        else:
            if ch == "#" and not in_word:
                break
            elif ch == "\\" and i + 1 < n:
                nx = s[i + 1]
                if nx == "_":
                    if in_word:
                        toks.append(buf)
                        buf, in_word = [], False
                else:
                    buf.append(({"t": "\t", "n": "\n", "r": "\r"}.get(nx, nx), True))
                    in_word = True
                i += 2
            elif ch in ("'", '"'):
                quote, in_word = ch, True
                i += 1
            elif ch in " \t\r\n":
                if in_word:
                    toks.append(buf)
                    buf, in_word = [], False
                i += 1
            else:
                buf.append((ch, True))
                in_word = True
                i += 1
    if in_word:
        toks.append(buf)
    return toks


def _unwrap_segment(seg: list[list[tuple[str, bool]]]) -> tuple[list[tuple[str, bool]], list[list[tuple[str, bool]]], str] | None:
    """Strip compound-shell keywords, VAR=val assignments, and wrappers (`env` incl. `-C`/`-S`, `command`, `exec`,
    `time`, `nohup`, `nice`, `timeout`, `stdbuf`). Returns `(exe_tok, arg_toks, cwd_prefix)`."""
    toks = list(seg)
    cwd = ""
    i = 0
    while i < len(toks):
        tok = toks[i]
        w, any_q = _tok_str(tok), _tok_quoted(tok)
        if not any_q and w in _SHELL_PREFIX_KW:
            i += 1
            continue
        if not any_q and w in _SHELL_CLOSE_KW:
            return None
        if _ENV_ASSIGN_RX.match(w):
            i += 1
            continue
        base = w.rsplit("/", 1)[-1]
        if base == "env":
            i += 1
            while i < len(toks):
                aw = _tok_str(toks[i])
                if aw == "--":
                    i += 1
                    break
                if aw in ("-C", "--chdir") and i + 1 < len(toks):
                    cwd = _join_cwd(cwd, _tok_str(toks[i + 1]))
                    i += 2
                    continue
                if aw.startswith("-C") and len(aw) > 2:
                    cwd = _join_cwd(cwd, aw[2:])
                    i += 1
                    continue
                if aw.startswith("--chdir="):
                    cwd = _join_cwd(cwd, aw.split("=", 1)[1])
                    i += 1
                    continue
                if aw in ("-S", "--split-string") and i + 1 < len(toks):
                    spliced = _env_split_string(_tok_str(toks[i + 1]))
                    toks = toks[:i] + spliced + toks[i + 2:]
                    continue
                if aw.startswith("-S") and len(aw) > 2:
                    spliced = _env_split_string(aw[2:])
                    toks = toks[:i] + spliced + toks[i + 1:]
                    continue
                if aw.startswith("--split-string="):
                    spliced = _env_split_string(aw.split("=", 1)[1])
                    toks = toks[:i] + spliced + toks[i + 1:]
                    continue
                if aw in ("-u", "--unset"):
                    i += 2
                    continue
                if aw.startswith("-") or _ENV_ASSIGN_RX.match(aw):
                    i += 1
                    continue
                break
            continue
        if base == "command":
            i += 1
            while i < len(toks) and _tok_str(toks[i]).startswith("-"):
                aw = _tok_str(toks[i])
                if aw == "--":
                    i += 1
                    break
                if any(c in aw[1:] for c in "vV"):
                    return None
                i += 1
            continue
        if base == "exec":
            i += 1
            while i < len(toks) and _tok_str(toks[i]).startswith("-"):
                aw = _tok_str(toks[i])
                if aw == "--":
                    i += 1
                    break
                i += 2 if aw == "-a" else 1
            continue
        if base in ("time", "nohup"):
            i += 1
            while i < len(toks) and _tok_str(toks[i]).startswith("-"):
                aw = _tok_str(toks[i])
                i += 1
                if aw == "--":
                    break
            continue
        if base == "nice":
            i += 1
            while i < len(toks) and _tok_str(toks[i]).startswith("-"):
                aw = _tok_str(toks[i])
                if aw == "--":
                    i += 1
                    break
                i += 2 if aw in ("-n", "--adjustment") else 1
            continue
        if base == "timeout":
            i += 1
            while i < len(toks) and _tok_str(toks[i]).startswith("-"):
                aw = _tok_str(toks[i])
                if aw == "--":
                    i += 1
                    break
                i += 2 if aw in _TIMEOUT_VAL_FLAGS else 1
            if i < len(toks):
                i += 1
            continue
        if base == "stdbuf":
            i += 1
            while i < len(toks) and _tok_str(toks[i]).startswith("-"):
                aw = _tok_str(toks[i])
                if aw == "--":
                    i += 1
                    break
                i += 2 if aw in _STDBUF_VAL_FLAGS else 1
            continue
        return tok, toks[i + 1:], cwd
    return None


def command_executables(checks: Iterable[str]) -> set[str]:
    """Lowercase basenames of effective executables across all segments incl. nested sh -c (handles compound statements & wrappers)."""
    out: set[str] = set()
    for cmd in checks:
        for seg, _sh_cwd in _flatten_segments_with_cwd(cmd):
            if unwrapped := _unwrap_segment(seg):
                out.add(_tok_str(unwrapped[0]).rsplit("/", 1)[-1].lower())
    return out


def _interpreter_kind(exe: str) -> str | None:
    base = exe.rsplit("/", 1)[-1].lower()
    if _PY_INTERP_RX.match(base):
        return "python"
    if base in _SH_INTERPS:
        return "sh"
    if base in _OTHER_INTERPS:
        return base
    return None


def _repo_rel(raw: str, cwd: str = "") -> str | None:
    if not raw or raw.startswith("/"):
        return None
    base_raw = raw.split("::", 1)[0]
    p = norm_path(_join_cwd(cwd, base_raw))
    if not p or p.startswith("/") or ".." in p.split("/"):
        return None
    return p


def _tok_base(tok: list[tuple[str, bool]]) -> list[tuple[str, bool]]:
    """Strip pytest `::node` suffix and leading `./` segments without prepending `env -C` cwd."""
    cut = len(tok)
    for idx in range(len(tok) - 1):
        if tok[idx][0] == ":" and tok[idx + 1][0] == ":":
            cut = idx
            break
    parts = list(tok[:cut])
    while len(parts) >= 2 and parts[0][0] == "." and parts[1][0] == "/":
        parts = parts[2:]
    return parts


def _esc_cls(c: str) -> str:
    return re.escape(c) if c in "\\[]^-" else c


def _shell_glob_to_rx(parts: list[tuple[str, bool]]) -> re.Pattern[str]:
    out = ["^"]
    i, n = 0, len(parts)
    while i < n:
        ch, q = parts[i]
        if q:
            out.append(re.escape(ch))
            i += 1
        elif ch == "*":
            if i + 1 < n and parts[i + 1] == ("*", False):
                if i + 2 < n and parts[i + 2] == ("/", False):
                    out.append("(?:^|.*/)")
                    i += 3
                else:
                    out.append(".*")
                    i += 2
            else:
                out.append("[^/]*")
                i += 1
        elif ch == "?":
            out.append("[^/]")
            i += 1
        elif ch == "[":
            j = i + 1
            if j < n and parts[j][0] in ("!", "^") and not parts[j][1]:
                j += 1
            if j < n and parts[j][0] == "]" and not parts[j][1]:
                j += 1
            while j < n and not (parts[j][0] == "]" and not parts[j][1]):
                j += 1
            if j < n:
                neg = i + 1 < j and parts[i + 1][0] in ("!", "^") and not parts[i + 1][1]
                body = parts[(i + 2 if neg else i + 1):j]
                cls_parts: list[str] = []
                k = 0
                while k < len(body):
                    c, _ = body[k]
                    if k + 2 < len(body) and body[k + 1] == ("-", False):
                        end_c = body[k + 2][0]
                        if ord(c) <= ord(end_c):
                            cls_parts.append(f"{_esc_cls(c)}-{_esc_cls(end_c)}")
                        k += 3
                    else:
                        cls_parts.append(_esc_cls(c))
                        k += 1
                inner = "".join(cls_parts)
                if not inner:
                    out.append("[^/]" if neg else "(?!)")
                else:
                    out.append(f"[^{inner}/]" if neg else f"(?!/)([{inner}])")
                i = j + 1
            else:
                out.append(re.escape("["))
                i += 1
        else:
            out.append(re.escape(ch))
            i += 1
    out.append("$")
    return re.compile("".join(out))


def _is_excluded_test_path(p: str) -> bool:
    return bool(match_globs([p], TEST_GLOBS)) and not bool(match_globs([p], HARNESS_GLOBS))


def _collect_harness_specs(
    checks: Iterable[str], *, include_tests: bool = True, package_script: bool = False,
) -> tuple[set[str], dict[tuple[tuple[tuple[str, bool], ...], str, str, bool, bool], tuple[str, re.Pattern[str], str, str, bool, bool]]]:
    exact: set[str] = set()
    globs: dict[tuple[tuple[tuple[str, bool], ...], str, str, bool, bool], tuple[str, re.Pattern[str], str, str, bool, bool]] = {}
    arg_globs = (HARNESS_GLOBS + TEST_GLOBS) if include_tests else HARNESS_GLOBS

    def add_tok(
        tok: list[tuple[str, bool]], sh_cwd: str, env_cwd: str, *,
        allow_test_exclusion: bool = True, filter_expanded: bool = False,
    ) -> None:
        raw = _tok_str(tok)
        btok = _tok_base(tok)
        eff_cwd = _join_cwd(sh_cwd, env_cwd)
        if _tok_has_unquoted_glob(btok):
            # Outer shell expands unquoted globs in `sh_cwd` (after any prior `cd`) BEFORE `env -C` (`env_cwd`) chdirs;
            # each expanded relative argument is then resolved from `eff_cwd`.
            pref_tok = ([(ch, True) for ch in (sh_cwd.rstrip("/") + "/")] + btok) if sh_cwd and not raw.startswith("/") else btok
            exec_pat = _repo_rel(raw, eff_cwd) or _repo_rel(raw, sh_cwd)
            if exec_pat:
                globs.setdefault(
                    (tuple(pref_tok), sh_cwd, eff_cwd, allow_test_exclusion, filter_expanded),
                    (exec_pat, _shell_glob_to_rx(pref_tok), sh_cwd, eff_cwd, allow_test_exclusion, filter_expanded),
                )
        elif p := _repo_rel(raw, eff_cwd):
            if not include_tests and allow_test_exclusion and _is_excluded_test_path(p):
                return
            exact.add(p)

    for cmd in checks:
        for seg, sh_cwd in _flatten_segments_with_cwd(cmd):
            unwrapped = _unwrap_segment(seg)
            if not unwrapped:
                continue
            exe_tok, args, env_cwd = unwrapped
            exe = _tok_str(exe_tok)
            cwd = _join_cwd(sh_cwd, env_cwd)
            if cwd.startswith("/") or sh_cwd.startswith("/"):
                continue  # command runs outside repo
            if exe == "cd":
                continue
            # (1) Executable script itself (repo-relative path)
            if "/" in exe and not exe.startswith("/"):
                add_tok(exe_tok, sh_cwd, env_cwd, allow_test_exclusion=True)
            # (2) Positional script arg(s) to an interpreter (when not running -c/-m/-e)
            interp = _interpreter_kind(exe)
            py_mod_idx: int | None = None
            py_mod_name: str | None = None
            script_arg_start: int | None = None
            saw_test_runner = False
            if interp:
                j = 0
                while j < len(args):
                    a = _tok_str(args[j])
                    if a == "--":
                        j += 1
                        if j < len(args):
                            if saw_test_runner:
                                script_arg_start = j
                                for k in range(j, len(args)):
                                    add_tok(args[k], sh_cwd, env_cwd, allow_test_exclusion=True)
                            else:
                                add_tok(args[j], sh_cwd, env_cwd, allow_test_exclusion=True)
                                script_arg_start = j + 1
                        break
                    if interp == "python":
                        if a == "-m" or (a.startswith("-") and not a.startswith("--") and "m" in a[1:]):
                            if j + 1 < len(args):
                                py_mod_name, py_mod_idx = _tok_str(args[j + 1]), j + 2
                            break
                        if a == "-c" or (a.startswith("-") and not a.startswith("--") and "c" in a[1:]):
                            break
                        if a in ("-W", "-X", "--check-hash-based-pycs"):
                            j += 2
                            continue
                        if a.startswith("-"):
                            j += 1
                            continue
                    elif interp == "sh":
                        if a in ("-c", "-s") or (a.startswith("-") and not a.startswith("--") and any(c in a[1:] for c in "cs")):
                            break
                        if a in ("-o", "+o") or (a.startswith("-") and not a.startswith("--") and a.endswith("o")):
                            j += 2
                            continue
                        if a.startswith(("-", "+")):
                            j += 1
                            continue
                    else:
                        if a in ("-e", "--eval", "-p", "--print", "-c", "--check") or (
                                a.startswith("-") and not a.startswith("--") and any(c in a[1:] for c in "ec")):
                            break
                        if a in ("-r", "--require", "--loader", "--import", "-I"):
                            j += 2
                            continue
                        if a == "--test" and interp in ("node", "bun", "deno", "tsx"):
                            saw_test_runner = True
                            j += 1
                            continue
                        if a.startswith("-"):
                            j += 1
                            continue
                    if saw_test_runner:
                        script_arg_start = j
                        k = j
                        while k < len(args):
                            ak = _tok_str(args[k])
                            if ak == "--":
                                for m in range(k + 1, len(args)):
                                    add_tok(args[m], sh_cwd, env_cwd, allow_test_exclusion=True)
                                break
                            if ak in ("-r", "--require", "--loader", "--import", "-I", "-c", "-f") or ak in _LONG_CONFIG_FLAGS:
                                k += 2
                                continue
                            if ak.startswith("-"):
                                k += 1
                                continue
                            add_tok(args[k], sh_cwd, env_cwd, allow_test_exclusion=True)
                            k += 1
                        break
                    add_tok(args[j], sh_cwd, env_cwd, allow_test_exclusion=True)
                    script_arg_start = j + 1
                    break
            # (3) Explicit config flag values (-c/--config/--config-file/-f/--file/--settings)
            package_tool = package_script and exe.rsplit("/", 1)[-1].lower() in _BENIGN_PATH_ARG_TOOLS
            # The package script classifier handles -f as a path or builtin for these tools.
            short_config_flags = ("-c",) if package_tool else ("-c", "-f")
            short_ok = (not interp) or (script_arg_start is not None) or (py_mod_idx is not None and py_mod_name not in ("compileall", "py_compile"))
            short_start = 0 if not interp else (script_arg_start if script_arg_start is not None else (py_mod_idx if py_mod_idx is not None else len(args)))
            j = 0
            while j < len(args):
                a = _tok_str(args[j])
                if package_tool and a == "--":
                    break
                if "=" in a:
                    eq_i = a.index("=")
                    if a[:eq_i] in _LONG_CONFIG_FLAGS:
                        add_tok(args[j][eq_i + 1:], sh_cwd, env_cwd, allow_test_exclusion=False)
                elif a in _LONG_CONFIG_FLAGS or (short_ok and j >= short_start and a in short_config_flags):
                    if j + 1 < len(args) and not _tok_str(args[j + 1]).startswith("-"):
                        add_tok(args[j + 1], sh_cwd, env_cwd, allow_test_exclusion=False)
                        j += 1
                j += 1
            # (4) File arguments matching HARNESS_GLOBS (+ TEST_GLOBS for repo-level gates; skip pytest `-k`/`-m` filter expressions)
            skip_next = False
            for j, tok in enumerate(args):
                a = _tok_str(tok)
                if skip_next:
                    skip_next = False
                    continue
                if a in ("-k", "-m") and (not interp or (py_mod_idx is not None and j >= py_mod_idx)):
                    skip_next = True
                    continue
                if not a.startswith("-") and (p := _repo_rel(a, cwd)):
                    if _tok_has_unquoted_glob(_tok_base(tok)):
                        add_tok(
                            tok, sh_cwd, env_cwd, allow_test_exclusion=True,
                            filter_expanded=not (include_tests and bool(match_globs([p], HARNESS_GLOBS + TEST_GLOBS))),
                        )
                    elif match_globs([p], arg_globs):
                        add_tok(tok, sh_cwd, env_cwd, allow_test_exclusion=True)
    return exact, globs


def harness_command_specs(checks: Iterable[str], *, include_tests: bool = True) -> tuple[set[str], set[str]]:
    """Return `(exact_paths, unquoted_glob_patterns)` for harness/config/test files referenced by check commands."""
    exact, globs = _collect_harness_specs(checks, include_tests=include_tests)
    return exact, {exec_pat for exec_pat, *_ in globs.values()}


def expand_harness_globs(checks: Iterable[str], base_blobs: Iterable[str], *, include_tests: bool = True) -> set[str]:
    """Expand outer-shell unquoted globs (including `[a-z]` ranges and partial quotes) in `sh_cwd`,
    convert matched paths back to `sh_cwd`-relative argv tokens, and resolve them in `eff_cwd`."""
    _, globs = _collect_harness_specs(checks, include_tests=include_tests)
    if not globs:
        return set()
    arg_globs = (HARNESS_GLOBS + TEST_GLOBS) if include_tests else HARNESS_GLOBS
    blobs = list(base_blobs)
    out: set[str] = set()
    for _, rx, sh_cwd, eff_cwd, allow_excl, filter_exp in globs.values():
        for p in blobs:
            if rx.match(p):
                arg_rel = posixpath.relpath(p, sh_cwd) if sh_cwd else p
                if resolved := _repo_rel(arg_rel, eff_cwd):
                    if filter_exp and not match_globs([resolved], arg_globs):
                        continue
                    if not include_tests and allow_excl and _is_excluded_test_path(resolved):
                        continue
                    out.add(resolved)
    return out


def harness_command_paths(checks: Iterable[str], *, include_tests: bool = True) -> set[str]:
    exact, globs = harness_command_specs(checks, include_tests=include_tests)
    return exact | globs


_SH_ALL_INTERPS = {"sh", "bash", "zsh", "dash", "ksh"}
_NPM_LIFECYCLE_EXACT = {
    "install", "preinstall", "postinstall", "prepare", "prepublish", "prepublishOnly",
    "prepack", "postpack", "dependencies", "version", "preversion", "postversion",
    "publish", "postpublish", "restart", "prerestart", "postrestart",
    "start", "prestart", "poststart", "stop", "prestop", "poststop",
    "test", "pretest", "posttest", "shrinkwrap", "preshrinkwrap", "postshrinkwrap",
}
_NPM_BUILTIN_TARGETS = {"install", "pack", "publish", "restart", "shrinkwrap", "start", "stop", "test", "version"}
_DYN_PKG_RUNNERS = {"npm-run-all", "run-s", "run-p", "wsrun", "lerna", "turbo", "make", "gmake"}
_PKG_MANAGERS = {"npm", "pnpm", "yarn", "npx", "pnpx", "bun"}
_PKG_WS_FLAGS = {"-r", "--recursive", "--workspaces", "-w", "--workspace", "--filter", "foreach"}


_SCRIPT_FILE_EXTS = (
    ".js", ".mjs", ".cjs", ".ts", ".mts", ".cts", ".jsx", ".tsx",
    ".py", ".sh", ".bash", ".zsh", ".rb", ".pl",
)
_PKG_EXEC_RUNNERS = {"npx", "pnpx", "bunx", "ts-node", "vite-node", "jiti"}
_PKG_VAL_FLAGS = {
    "--cwd", "--dir", "-C", "--prefix", "--package", "-p", "--rcfile",
    "--mutex", "--modules-folder", "--cache-folder", "--registry",
    "--loglevel", "--reporter", "--network-timeout", "--workspace", "-w", "--filter",
}
_NODE_LOADER_FLAGS = {"-r", "--require", "--import", "--loader", "--experimental-loader"}
_SETUP_HOOK_FLAGS = {
    *_NODE_LOADER_FLAGS,
    "--preload", "--file", "--setupfiles", "--setupfilesafterenv",
    "--globalsetup", "--globalteardown", "--testsequencer", "--sequencer",
    "--resolver", "--transform", "--reporters",
}
_PKG_CODE_PATH_FLAGS = {
    "--rulesdir", "--rules-dir", "--resolve-plugins-relative-to", "--plugin", "--plugins",
    "-c", "--config", "--config-file", "--config-basedir", "--hooks", "--compiler",
    "--compilers", "--runner", "--testrunner", "--moduleloader", "--watchplugins",
    "--snapshotresolver", "--prettierpath", "--custom-syntax", "--custom-formatter",
}
_PKG_PATH_OR_BUILTIN_FLAGS = {
    "-f", "--format", "--formatter", "--reporter", "--parser", "--environment", "--testenvironment",
}
_BENIGN_PATH_ARG_TOOLS = {
    "vitest", "jest", "mocha", "ava", "uvu", "tap", "playwright", "cypress",
    "eslint", "biome", "oxlint", "prettier", "stylelint",
    "tsc", "vue-tsc", "svelte-check", "pyright", "mypy", "ruff", "flake8", "black", "isort", "pytest",
}


def _flatten_segments_with_cwd(
    cmd: str, start_cwd: str = "", _depth: int = 0,
) -> list[tuple[list[list[tuple[str, bool]]], str]]:
    """Flatten segments including nested `sh -c` bodies with POSIX subshell `( ... )`, pipeline `|`, and `&` cwd scoping."""
    tokens = _shell_tokens_scoped(cmd)
    ntok = len(tokens)
    pos = 0

    def _parse_list(paren_depth: int = 0, close_kw: str | None = None, nest: int = 0) -> tuple[str, Any]:
        nonlocal pos
        items: list[tuple[str, Any]] = []
        while pos < ntok:
            k, v = tokens[pos]
            if k == "rparen" and paren_depth > 0:
                break
            if k == "close_group" and close_kw is not None and v == close_kw:
                break
            if k in ("seq", "nl", "and_or", "pipe", "bg") or (k == "rparen" and paren_depth == 0) or k == "close_group":
                pos += 1
                continue
            before = pos
            ao = _parse_and_or(paren_depth, close_kw, nest)
            is_bg = False
            if pos < ntok and tokens[pos][0] == "bg":
                is_bg = True
                pos += 1
            elif pos < ntok and tokens[pos][0] in ("seq", "nl"):
                pos += 1
            if ao is not None:
                items.append(("bg" if is_bg else "fg", ao))
            if pos == before:
                pos += 1
        return ("list", items)

    def _parse_and_or(paren_depth: int, close_kw: str | None, nest: int) -> tuple[str, Any] | None:
        nonlocal pos
        first = _parse_pipeline(paren_depth, close_kw, nest)
        if first is None:
            return None
        pipes = [first]
        while pos < ntok and tokens[pos][0] == "and_or":
            pos += 1
            while pos < ntok and tokens[pos][0] == "nl":
                pos += 1
            nxt = _parse_pipeline(paren_depth, close_kw, nest)
            if nxt is not None:
                pipes.append(nxt)
        return pipes[0] if len(pipes) == 1 else ("and_or", pipes)

    def _parse_pipeline(paren_depth: int, close_kw: str | None, nest: int) -> tuple[str, Any] | None:
        nonlocal pos
        first = _parse_atom(paren_depth, close_kw, nest)
        if first is None:
            return None
        stages = [first]
        while pos < ntok and tokens[pos][0] == "pipe":
            pos += 1
            while pos < ntok and tokens[pos][0] == "nl":
                pos += 1
            nxt = _parse_atom(paren_depth, close_kw, nest)
            if nxt is not None:
                stages.append(nxt)
            else:
                stages.append(("noop", None))
        return stages[0] if len(stages) == 1 else ("pipe", stages)

    def _parse_single_atom(paren_depth: int, close_kw: str | None, nest: int) -> tuple[str, Any] | None:
        nonlocal pos
        if pos >= ntok:
            return None
        k, v = tokens[pos]
        if k == "seg":
            pos += 1
            return ("cmd", v)
        if k == "lparen":
            pos += 1
            body = _parse_list(paren_depth + 1, None, nest + 1) if nest < 32 else ("noop", None)
            if pos < ntok and tokens[pos][0] == "rparen":
                pos += 1
            return ("subshell", body)
        if k == "open_group":
            pos += 1
            sub_pdepth = 0 if str(v) == "esac" else paren_depth
            body = _parse_list(sub_pdepth, str(v), nest + 1) if nest < 32 else ("noop", None)
            if pos < ntok and tokens[pos][0] == "close_group" and tokens[pos][1] == v:
                pos += 1
            return ("group", body)
        return None

    def _parse_atom(paren_depth: int, close_kw: str | None, nest: int) -> tuple[str, Any] | None:
        first = _parse_single_atom(paren_depth, close_kw, nest)
        if first is None:
            return None
        parts = [first]
        # Absorb inline command substitutions `cmd $(...) arg` and negated groups within the same pipeline stage.
        while pos < ntok and tokens[pos][0] in ("lparen", "open_group", "seg") and (
            parts[-1][0] in ("subshell", "group") or tokens[pos][0] in ("lparen", "open_group")
        ):
            nxt = _parse_single_atom(paren_depth, close_kw, nest)
            if nxt is None:
                break
            parts.append(nxt)
        return parts[0] if len(parts) == 1 else ("seq_atoms", parts)

    ast_root = _parse_list()
    out: list[tuple[list[list[tuple[str, bool]]], str]] = []

    def _eval(node: tuple[str, Any], st: tuple[str, str]) -> tuple[str, str]:
        kind, payload = node
        if kind == "noop":
            return st
        if kind == "cmd":
            seg = payload
            cur_cwd, cur_old = st
            out.append((seg, cur_cwd))
            unwrapped = _unwrap_segment(seg)
            if not unwrapped:
                return st
            exe_tok, args, env_cwd = unwrapped
            exe = _tok_str(exe_tok)
            if exe == "cd":
                cd_args = [_tok_str(a) for a in args if not _tok_str(a).startswith("-")]
                if not cd_args:
                    return ("", cur_cwd)
                if cd_args[0] == "-":
                    return (cur_old, cur_cwd)
                if cd_args[0].startswith("/"):
                    return (cd_args[0], cur_cwd)
                return (_join_cwd(cur_cwd, cd_args[0]), cur_cwd)
            if _depth < 4 and exe.rsplit("/", 1)[-1].lower() in _SH_ALL_INTERPS:
                inner_cwd = _join_cwd(cur_cwd, env_cwd)
                j = 0
                while j < len(args):
                    a = _tok_str(args[j])
                    if a == "--":
                        break
                    if a == "-c" or (a.startswith("-") and not a.startswith("--") and "c" in a[1:]):
                        if j + 1 < len(args):
                            out.extend(_flatten_segments_with_cwd(_tok_str(args[j + 1]), inner_cwd, _depth + 1))
                        break
                    if a in ("-o", "+o") or (a.startswith("-") and not a.startswith("--") and a.endswith("o")):
                        j += 2
                        continue
                    if a.startswith(("-", "+")):
                        j += 1
                        continue
                    break
            return st
        if kind == "subshell" or kind == "bg":
            _eval(payload, st)
            return st
        if kind == "fg" or kind == "group":
            return _eval(payload, st)
        if kind == "pipe":
            for stage in payload:
                _eval(stage, st)
            return st
        if kind in ("list", "and_or", "seq_atoms"):
            cur_st = st
            for child in payload:
                cur_st = _eval(child, cur_st)
            return cur_st
        return st

    _eval(ast_root, (start_cwd, ""))
    return out


def _flatten_segments_meta(cmd: str, _depth: int = 0) -> list[list[list[tuple[str, bool]]]]:
    return [seg for seg, _ in _flatten_segments_with_cwd(cmd, "", _depth)]


def shell_script_entries(checks: Iterable[str], start_cwd: str = "") -> list[tuple[str, str]]:
    """`(repo_rel_script_path, exec_cwd)` for shell scripts executed directly or via sh/bash/zsh/dash/ksh."""
    out: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for cmd in checks:
        for seg, sh_cwd in _flatten_segments_with_cwd(cmd, start_cwd):
            unwrapped = _unwrap_segment(seg)
            if not unwrapped:
                continue
            exe_tok, args, env_cwd = unwrapped
            exe = _tok_str(exe_tok)
            if exe == "cd":
                continue
            eff_cwd = _join_cwd(sh_cwd, env_cwd)
            if eff_cwd.startswith("/") or sh_cwd.startswith("/"):
                continue
            exe_base = exe.rsplit("/", 1)[-1].lower()
            if exe_base in _SH_ALL_INTERPS:
                j = 0
                while j < len(args):
                    a = _tok_str(args[j])
                    if a == "--":
                        if j + 1 < len(args) and (p := _repo_rel(_tok_str(args[j + 1]), eff_cwd)):
                            if (p, eff_cwd) not in seen:
                                seen.add((p, eff_cwd))
                                out.append((p, eff_cwd))
                        break
                    if a in ("-c", "-s") or (a.startswith("-") and not a.startswith("--") and any(c in a[1:] for c in "cs")):
                        break
                    if a in ("-o", "+o") or (a.startswith("-") and not a.startswith("--") and a.endswith("o")):
                        j += 2
                        continue
                    if a.startswith(("-", "+")):
                        j += 1
                        continue
                    if p := _repo_rel(a, eff_cwd):
                        if (p, eff_cwd) not in seen:
                            seen.add((p, eff_cwd))
                            out.append((p, eff_cwd))
                    break
            elif "/" in exe and not exe.startswith("/") and _interpreter_kind(exe) is None:
                if (p := _repo_rel(exe, eff_cwd)) and (p.endswith((".sh", ".bash", ".zsh")) or "." not in p.rsplit("/", 1)[-1]):
                    if (p, eff_cwd) not in seen:
                        seen.add((p, eff_cwd))
                        out.append((p, eff_cwd))
    return out


def shell_script_paths(checks: Iterable[str], start_cwd: str = "") -> set[str]:
    """Repo-relative shell scripts executed directly or via sh/bash/zsh/dash/ksh (excludes pytest/config args)."""
    return {p for p, _ in shell_script_entries(checks, start_cwd)}


def _load_strict_json_dict(raw: bytes | None) -> dict[str, Any] | None:
    if raw is None or not raw or raw.startswith(b"\xef\xbb\xbf"):
        return None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None

    def _no_dups(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        obj: dict[str, Any] = {}
        for k, v in pairs:
            if k in obj:
                raise ValueError(f"duplicate key {k!r}")
            obj[k] = v
        return obj

    def _bad_const(val: str) -> Any:
        raise ValueError(f"non-standard JSON constant {val!r}")

    try:
        parsed = json.loads(text, object_pairs_hook=_no_dups, parse_constant=_bad_const, parse_float=Decimal)
    except (ValueError, TypeError, InvalidOperation, ArithmeticError, RecursionError):
        return None
    return parsed if type(parsed) is dict else None


def _strict_json_equal(a: Any, b: Any) -> bool:
    if type(a) is not type(b):
        return False
    if type(a) is dict:
        return set(a) == set(b) and all(_strict_json_equal(a[k], b[k]) for k in a)
    if type(a) is list:
        return len(a) == len(b) and all(_strict_json_equal(x, y) for x, y in zip(a, b))
    return bool(a == b)


def _has_dynamic_pkg_dispatch(cmd: str) -> bool:
    for seg in _flatten_segments_meta(cmd):
        unwrapped = _unwrap_segment(seg)
        all_toks = [*seg, *([unwrapped[0], *unwrapped[1]] if unwrapped else [])]
        for t in all_toks:
            w = _tok_str(t)
            if "package.json" in w or w.startswith("npm:") or w.rsplit("/", 1)[-1].lower() in _DYN_PKG_RUNNERS:
                return True
        if not unwrapped:
            continue
        exe_base = _tok_str(unwrapped[0]).rsplit("/", 1)[-1].lower()
        if exe_base in _PKG_MANAGERS:
            for atok in unwrapped[1]:
                aw = _tok_str(atok)
                if aw == "--":
                    break
                if aw in _PKG_WS_FLAGS or aw.startswith(("--workspace=", "--filter=")) or "*" in aw or "$" in aw:
                    return True
    return False


def _cmd_word_tokens(cmd: str) -> list[str]:
    out: list[str] = []
    for seg in _flatten_segments_meta(cmd):
        unwrapped = _unwrap_segment(seg)
        tok_stream = [*seg, *([unwrapped[0], *unwrapped[1]] if unwrapped else [])]
        for t in tok_stream:
            w = _tok_str(t)
            if not w:
                continue
            out.append(w)
            if w.startswith("npm:") and len(w) > 4:
                out.append(w[4:])
            if "=" in w:
                out.append(w.split("=", 1)[1])
    return out


def _pkg_script_executes_repo_file(body: str) -> bool:
    if shell_script_paths([body]) or any(_collect_harness_specs([body], include_tests=False, package_script=True)):
        return True
    for seg, sh_cwd in _flatten_segments_with_cwd(body):
        unwrapped = _unwrap_segment(seg)
        if not unwrapped:
            continue
        exe_tok, arg_toks, env_cwd = unwrapped
        eff_cwd = _join_cwd(sh_cwd, env_cwd)
        exe_str = _tok_str(exe_tok)
        exe_base = exe_str.rsplit("/", 1)[-1].lower()
        arg_strs = [_tok_str(a) for a in arg_toks]
        if exe_base in _PKG_EXEC_RUNNERS:
            return True
        if exe_base in ("npm", "pnpm", "yarn"):
            k = 0
            while k < len(arg_strs):
                aw = arg_strs[k]
                if aw == "--":
                    k += 1
                    break
                if aw in _PKG_VAL_FLAGS:
                    k += 2
                    continue
                if aw.startswith("-"):
                    k += 1
                    continue
                break
            if k < len(arg_strs) and arg_strs[k] in ("dlx", "exec"):
                return True
        if "/" in exe_str and not exe_str.startswith("/"):
            rp_exe = _repo_rel(exe_str, eff_cwd)
            if rp_exe and not _is_excluded_test_path(rp_exe):
                return True
        allow_dir_args = exe_base in _BENIGN_PATH_ARG_TOOLS
        code_path_flags = _PKG_CODE_PATH_FLAGS if allow_dir_args else set()
        path_or_builtin_flags = _PKG_PATH_OR_BUILTIN_FLAGS if allow_dir_args else set()
        value_flags = _SETUP_HOOK_FLAGS | code_path_flags | path_or_builtin_flags
        attached_flags = ("-r", "-c", "-f") if allow_dir_args else ("-r",)
        parse_options = True
        idx = 0
        while idx < len(arg_strs):
            raw_w = arg_strs[idx]
            idx += 1
            if allow_dir_args and raw_w == "--":
                parse_options = False
                continue
            flag = ""
            cand_w = raw_w
            is_opt_val = False
            if parse_options and raw_w.startswith("-"):
                option, equals, value = raw_w.partition("=")
                flag = option.lower()
                if len(option) > 2 and option[:2] in attached_flags:
                    flag, cand_w = option[:2], raw_w[2:]
                elif equals:
                    cand_w = value
                    is_opt_val = True
                elif flag in value_flags:
                    cand_w = ""
                    if idx < len(arg_strs) and not arg_strs[idx].startswith("-"):
                        cand_w = arg_strs[idx]
                        idx += 1
            if flag in _SETUP_HOOK_FLAGS:
                rp = _repo_rel(cand_w, eff_cwd)
                if rp and not _is_excluded_test_path(rp):
                    return True
                continue
            if flag in code_path_flags or flag in path_or_builtin_flags:
                path_like = (
                    "/" in cand_w or "\\" in cand_w or cand_w in (".", "..")
                    or cand_w.lower().endswith(_SCRIPT_FILE_EXTS)
                )
                if cand_w and (flag in code_path_flags or path_like):
                    path = posixpath.normpath(posixpath.join(eff_cwd, cand_w))
                    if _repo_rel(path):
                        return True
                continue
            if cand_w and not cand_w.startswith("-"):
                rp = _repo_rel(cand_w, eff_cwd)
                if rp and not _is_excluded_test_path(rp):
                    if rp.lower().endswith(_SCRIPT_FILE_EXTS):
                        return True
                    if "/" in cand_w and (not allow_dir_args or is_opt_val):
                        return True
    return False


def package_json_harness_equal(base_bytes: bytes | None, cand_bytes: bytes | None, cmds: Iterable[str]) -> bool:
    """True iff candidate package.json differs from base solely by benign, unreferenced, non-lifecycle additive scripts."""
    base_obj = _load_strict_json_dict(base_bytes)
    cand_obj = _load_strict_json_dict(cand_bytes)
    if base_obj is None or cand_obj is None:
        return False
    if "scripts" in base_obj and "scripts" not in cand_obj:
        return False
    for obj in (base_obj, cand_obj):
        if "scripts" in obj:
            sc = obj["scripts"]
            if type(sc) is not dict or not all(type(k) is str and type(v) is str for k, v in sc.items()):
                return False
    base_rest = {k: v for k, v in base_obj.items() if k != "scripts"}
    cand_rest = {k: v for k, v in cand_obj.items() if k != "scripts"}
    if not _strict_json_equal(base_rest, cand_rest):
        return False
    base_scripts: dict[str, str] = base_obj.get("scripts") or {}
    cand_scripts: dict[str, str] = cand_obj.get("scripts") or {}
    if not all(k in cand_scripts and cand_scripts[k] == v for k, v in base_scripts.items()):
        return False
    added = set(cand_scripts) - set(base_scripts)
    if not added:
        return True
    cmd_list = list(cmds)
    if any(_has_dynamic_pkg_dispatch(c) for c in cmd_list):
        return False
    seed_words = {w for c in cmd_list for w in _cmd_word_tokens(c)}
    queue: list[str] = []
    seen_scripts: set[str] = set()

    def _enqueue(name: str) -> None:
        for cand_name in (name, f"pre{name}", f"post{name}"):
            if cand_name in base_scripts and cand_name not in seen_scripts:
                seen_scripts.add(cand_name)
                queue.append(cand_name)

    for k in base_scripts:
        if k in seed_words:
            _enqueue(k)
    if seed_words & {"test", "tst", "t"}:
        _enqueue("test")
    if seed_words & {"install", "i", "ci", "add"}:
        for hook in ("preinstall", "install", "postinstall", "prepare", "prepublish", "prepublishOnly", "dependencies"):
            _enqueue(hook)
    for bt in _NPM_BUILTIN_TARGETS:
        if bt in seed_words:
            _enqueue(bt)
    while queue:
        cur_s = queue.pop(0)
        body = base_scripts[cur_s]
        if _has_dynamic_pkg_dispatch(body) or _pkg_script_executes_repo_file(body):
            return False
        for w in _cmd_word_tokens(body):
            if w in base_scripts:
                _enqueue(w)

    all_ref_words = {w for src in [*cmd_list, *base_scripts.values()] for w in _cmd_word_tokens(src)}
    glob_pats = [w for w in all_ref_words if "*" in w or "?" in w]
    for k in added:
        if k in _NPM_LIFECYCLE_EXACT:
            return False
        if k.startswith("pre") and (k[3:] in cand_scripts or k[3:] in _NPM_BUILTIN_TARGETS):
            return False
        if k.startswith("post") and (k[4:] in cand_scripts or k[4:] in _NPM_BUILTIN_TARGETS):
            return False
        if k in all_ref_words or (glob_pats and bool(match_globs([k], glob_pats))):
            return False
    return True


def scope_covers(path: str, globs: list[str]) -> bool:
    # Migrations are pre-authorized only by an exact path, never by a wildcard like `db/**`.
    return path in globs if match_globs([path], MIGRATION_GLOBS) else bool(match_globs([path], globs))


# ---------------------------------------------------------------------------
# P2 Risk Gate
# ---------------------------------------------------------------------------

def resolve_plan_path(raw: Any, task_dir: str) -> str:
    p = norm_path(raw)
    if p and "/" not in p and p in P2_CONTRACT_DOCS + P2_ADVICE_DOCS:
        return f"{task_dir}/{p}"
    return p


def classify_plan_artifact(path: str, task_dir: str) -> str:
    """contract | advice_doc | task_other | out_of_scope | request | repo | none."""
    if not path:
        return "none"
    if path == "user_request":
        return "request"
    if is_under_any(path, [task_dir]):
        rel = path[len(task_dir.rstrip("/")) + 1:]
        return "contract" if rel in P2_CONTRACT_DOCS else "advice_doc" if rel in P2_ADVICE_DOCS else "task_other"
    if any(path.startswith(r + "/") for r in ALL_TASK_ROOTS) or path.startswith(".devloop/.runtime/"):
        return "out_of_scope"
    return "repo"


def p2_decide(
    f: dict[str, Any], *, task_dir: str, rnd: int, base_has: Callable[[str], bool],
    changed: dict[str, set[int]] | None = None, request_lines: int = 0,
) -> tuple[str, str]:
    """Return (blocking|advice|out_of_scope, reason) for one P2 finding.

    Each anchor keeps its own line: `file` uses `line`, `evidence_ref` uses its `path:line` suffix.
    `changed` maps contract paths changed since the R1 snapshot to their changed line numbers (R2 only).
    `user_request:<n>` anchors resolve against the frozen kickoff request (1 <= n <= request_lines).
    """
    anchors = []
    if f.get("file"):
        p = resolve_plan_path(f["file"], task_dir)
        anchors.append((p, ref_line(f["file"]) if p == "user_request" else line_of(f.get("line"))))
    if f.get("evidence_ref"):
        anchors.append((resolve_plan_path(f["evidence_ref"], task_dir), ref_line(f["evidence_ref"])))
    kinds = {a: classify_plan_artifact(a, task_dir) for a, _ in anchors}
    if anchors and all(k == "out_of_scope" for k in kinds.values()):
        return "out_of_scope", "unauthorized_task_dir"
    if anchors and kinds[anchors[0][0]] == "advice_doc":
        return "advice", "implement_doc_advice"  # implementer notes never block, whatever they cite
    classes = P2_R1_CLASSES if rnd <= 1 else P2_R2_CLASSES
    if not (f.get("class") in classes or f.get("severity") == "blocker"):
        return "advice", "class_not_blocking"
    resolved = [(a, ln) for a, ln in anchors if kinds[a] == "contract" or (kinds[a] == "repo" and base_has(a))
                or (kinds[a] == "request" and ln is not None and 1 <= ln <= request_lines)]
    if not resolved:
        return "advice", "implement_doc_advice" if "advice_doc" in kinds.values() else "unresolved_evidence"
    if not str(f.get("failure_scenario") or "").strip():
        return "advice", "missing_failure_scenario"
    # irreversible risk blocks wherever it is found; a late conflict with the frozen kickoff goal is never "outside the delta"
    request_conflict = f.get("class") == "contract_conflict" and any(kinds[a] == "request" for a, _ in resolved)
    if rnd >= 2 and f.get("class") != "irreversible" and not request_conflict:
        ch = changed or {}
        if not any(a in ch and near(ln, ch[a]) for a, ln in resolved):
            return "advice", "outside_r2_delta"
    return "blocking", "p2_risk_gate"


def is_locked(f: dict[str, Any]) -> bool:
    """P2_LOCKED: never deferrable to P4 by any entry point."""
    return f.get("severity") == "blocker" or f.get("class") in ("irreversible", "contract_conflict")


def is_deferrable(f: dict[str, Any]) -> bool:
    return f.get("class") == "untestable_acceptance" and f.get("severity") != "blocker"


def p2_residual(f: dict[str, Any]) -> str:
    """Disposition for a P2 finding still open after R2: defer | council | decide (a human card, never a loop)."""
    if is_deferrable(f):
        return "defer" if str(f.get("verify_by") or "").strip() else "decide"
    return "council" if is_locked(f) and not f.get("council_ran") else "decide"


def p2_can_carry_to_p4(
    f: dict[str, Any],
    *,
    task_dir: str,
    request_lines: int = 0,
    risk: str = "normal",
    split_recommended: bool = False,
    allow_split_carry: bool = False,
) -> tuple[bool, str]:
    """True iff a post-cap open P2 finding is a technical obligation safe to carry into P3/P4."""
    _ = request_lines
    if split_recommended:
        return False, "split_recommended"
    if f.get("mode") != "plan" or f.get("status") != "open":
        return False, "not_open_plan_finding"
    is_split = bool(f.get("council_split") or f.get("needs_decision") == "council_split")
    if is_split and not allow_split_carry:
        return False, "council_split"
    cls = f.get("class")
    if cls in ("irreversible", "untestable_acceptance"):
        return False, f"excluded_class:{cls}"
    for raw_anchor in (f.get("file"), f.get("evidence_ref")):
        if not raw_anchor:
            continue
        raw_s = str(raw_anchor).strip().strip("`")
        resolved_p = resolve_plan_path(raw_anchor, task_dir)
        if raw_s == "user_request" or raw_s.startswith("user_request:") or classify_plan_artifact(resolved_p, task_dir) == "request":
            return False, "user_request_conflict"
    if f.get("council_ran"):
        raw_votes = list((f.get("council_votes") or {}).values())
        if not raw_votes:
            return False, "empty_council_votes"
        norm_votes: list[str] = []
        raw_norm_votes: list[str] = []
        for rv in raw_votes:
            nv = normalize_vote(rv.get("vote") if isinstance(rv, dict) else rv)
            if nv is None:
                return False, "invalid_council_vote"
            raw_norm_votes.append(nv)
            if nv == "defer" and cls == "contract_conflict":
                nv = "uphold"
            norm_votes.append(nv)
        if not is_split and all(v == "uphold" for v in norm_votes):
            return True, "consensus_technical_obligation"
        if (
            allow_split_carry
            and f.get("severity") != "blocker"
            and cls == "contract_conflict"
            and f.get("council_trigger") == "p2_residual"
            and len(raw_norm_votes) == 2
            and raw_norm_votes.count("uphold") == 1
            and raw_norm_votes.count("dismiss") == 1
        ):
            return True, "split_technical_obligation"
        return False, "council_split" if is_split else "non_unanimous_council"
    if is_split:
        return False, "council_split"
    if risk != "high" and f.get("residual_error") == "INSUFFICIENT_COUNCIL_QUORUM":
        return True, "single_reviewer_quorum_carry"
    return False, "not_consensus_upheld"


def changed_lines(old: str, new: str) -> set[int]:
    """1-based line numbers in `new` touched by the edit (a pure deletion marks the line now at that spot)."""
    a, b = old.splitlines(), new.splitlines()
    out: set[int] = set()
    for tag, _i1, _i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        if j2 > j1:
            out.update(range(j1 + 1, j2 + 1))
        elif b:
            out.add(max(1, min(j1 + 1, len(b))))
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
    """Return (blocking|advice|out_of_scope, effective_severity, reason) for one new code finding.

    `rework_changed` is the set of rework-changed files (None = unknown diff, fails closed).
    """
    sev, path, caller = f.get("severity"), norm_path(f.get("file")), norm_path(f.get("caller_of"))
    if scope in ("recheck", "council"):
        return "advice", sev, "scope_rejects_new"
    if sev == "blocker" and match_globs([path], SPEC_PROSE_GLOBS):
        sev = "important"
    if is_under_any(path, task_dirs):  # checked first: caller_of cannot smuggle a task-dir scratch file in
        if path not in registered_paths(registered_checks):
            return "out_of_scope", sev, "task_artifact"
        anchors = [path]
    elif path in product_diff:
        anchors = [path] + ([caller] if caller and caller in product_diff else [])
    elif caller and caller in product_diff and cand_has(path):
        anchors = [path, caller]
    else:
        return "advice", sev, "outside_product_diff"
    if rnd <= 1:
        return "blocking", sev, "round1_full"
    # File-level, not hunk-level: replay showed a real rework-induced bug ~20 lines from the edited hunk
    # (postArchive.ts:114 after a fix at :95). Later rounds narrow by severity, never by line distance.
    in_rework = rework_changed is None or any(a in rework_changed for a in anchors)
    if rnd == 2 and (sev == "blocker" or in_rework):
        return "blocking", sev, "round2_funnel"
    if rnd >= 3 and sev == "blocker":  # a late Blocker outside the rework files still blocks (and is counted)
        return "blocking", sev, "round3_funnel" if in_rework else "round3_late_blocker"
    return "advice", sev, "round_funnel"


def _stem(path: str) -> str:
    return re.sub(r"\.[^.]+$", "", path.rsplit("/", 1)[-1]).lower()


def impact_triggers(
    rework_files: list[str] | None, line_delta: int | None, open_files: Iterable[str],
    sensitive_globs: list[str], threshold: int, diff_err: str | None,
) -> list[str]:
    """Reasons a clean slot must re-review rework it did not request (empty list = inherit coverage)."""
    if diff_err or rework_files is None or line_delta is None:
        return [f"diff_failed: {diff_err or 'unknown'}"]
    opened = {norm_path(p) for p in open_files if p}
    stems = {_stem(p) for p in opened}
    tests = set(match_globs(rework_files, TEST_GLOBS))
    # Tests named exactly after an open-finding file are the rework's own regression tests, not new surface.
    own_tests = {t for t in tests if re.sub(r"^test_|(?:[._-]test|[._-]spec)$", "", _stem(t)) in stems}
    out: list[str] = []
    if extra := sorted(set(rework_files) - opened - own_tests):
        out.append(f"outside_open_findings: {extra[:5]}")
    if hits := sorted(set(match_globs(rework_files, sensitive_globs)) | (set(rule_test_hits(rework_files)) - own_tests)):
        out.append(f"sensitive_or_rule_test: {hits[:5]}")
    if line_delta > threshold:
        out.append(f"lines_changed {line_delta} > {threshold}")
    return out


# ---------------------------------------------------------------------------
# Council decision table
# ---------------------------------------------------------------------------

def normalize_vote(raw: Any) -> str | None:
    return VOTES.get(str(raw or "").strip().lower().replace("-", "_"))


def council_decide(
    severity: str, cls: str | None, votes: list[str], phase: str = "code", *, carried: bool = False,
    filer_retracted: bool = False,
) -> str:
    """blocking | upheld | split | withdrawn | deferred. A Blocker is withdrawn by council only on unanimous
    dismiss (quorum >= 2) including the original filer; a mixed vote with any uphold is its own `split` outcome."""
    if not votes:
        return "blocking"  # no jurors is never consensus
    if carried or cls == "irreversible" or (phase == "plan" and cls == "contract_conflict"):
        votes = ["uphold" if v == "defer" else v for v in votes]  # non-deferrable class / carried obligation: "defer" means "real"
    ups = votes.count("uphold")
    if votes.count("dismiss") == len(votes) and (severity != "blocker" or (filer_retracted and len(votes) >= 2)):
        return "withdrawn"
    if severity == "blocker" or (cls == "irreversible" and ups):
        return "blocking"
    if ups == len(votes):
        return "upheld"
    if ups:
        return "split"
    return "deferred"


def p4_auto_round_ok(
    findings: list[dict[str, Any]],
    rnd: int,
    round_open_counts: dict[str, int] | None = None,
    *,
    candidate_tree: str | None = None,
    base_rounds: int = 3,
    max_auto_rounds: int = 6,
    auto_rounds_used: int = 0,
) -> tuple[bool, str]:
    """True iff P4 at `rnd` made strict, non-churning reviewer-verified progress warranting an autonomous round."""
    if rnd < base_rounds:
        return False, "below_base_rounds"
    if auto_rounds_used >= max(0, max_auto_rounds - base_rounds):
        return False, "auto_round_cap_reached"
    open_f = [f for f in findings if f.get("status") == "open"]
    if not open_f:
        return False, "no_open_findings"
    if not any(f.get("severity") == "blocker" or bool(f.get("carry_to_p4")) for f in open_f):
        return False, "no_blocker_or_carried_obligation"
    if any(f.get("status") in ("recheck_failed", "ledger_reopened") for f in findings):
        return False, "pending_dispute_or_reopen"
    if any(f.get("needs_decision") or f.get("council_split") or f.get("needs_stop") for f in open_f):
        return False, "human_gated_open_finding"

    # Spin Guard 1: reject if any open finding stayed `still_open` across two consecutive P4 rounds.
    for f in open_f:
        sor = sorted({int(x) for x in (f.get("still_open_rounds") or [])})
        if any(b - a == 1 for a, b in zip(sor, sor[1:])):
            return False, "finding_still_open_consecutive"

    # Spin Guard 2: require at least one explicit non-recheck P4 closure in `rnd` and strict open-count reduction.
    def _closed_by_p4_round(f: dict[str, Any]) -> bool:
        if f.get("status") not in ("closed", "withdrawn"):
            return False
        if f.get("mode") == "code" and int(f.get("round") or 0) >= rnd:
            return False
        if f.get("closed_in_code_round") != rnd:
            return False
        if candidate_tree and f.get("closed_on_tree") != candidate_tree:
            return False
        return True

    closed_prior = [f for f in findings if _closed_by_p4_round(f)]
    if not closed_prior:
        return False, "no_p4_reviewer_closure"
    waived_in_rnd = sum(
        1 for f in findings
        if f.get("status") == "accepted_dispute" and f.get("waived_in_code_round") == rnd
    )
    eff_open_now = len(open_f) + waived_in_rnd
    if round_open_counts and str(rnd - 1) in round_open_counts:
        prev_cnt = int(round_open_counts[str(rnd - 1)])
    else:
        open_prior = sum(1 for f in open_f if f.get("mode") != "code" or int(f.get("round") or 0) < rnd)
        waived_prior = sum(
            1 for f in findings
            if f.get("status") == "accepted_dispute"
            and f.get("waived_in_code_round") == rnd
            and (f.get("mode") != "code" or int(f.get("round") or 0) < rnd)
        )
        prev_cnt = len(closed_prior) + open_prior + waived_prior
    if eff_open_now >= prev_cnt:
        return False, "non_decreasing_open_count"

    # Spin Guard 3: reject 3-round whack-a-mole churn on the same `(file, class)` pair.
    if rnd >= 3:
        by_fc: dict[tuple[str, str | None], set[int]] = {}
        for f in findings:
            if f.get("mode") == "code":
                fp = norm_path(f.get("file"))
                if fp:
                    by_fc.setdefault((fp, f.get("class")), set()).add(int(f.get("round") or 0))
        target_seq = {rnd - 2, rnd - 1, rnd}
        if any(target_seq <= rnds for rnds in by_fc.values()):
            return False, "hotspot_churn"

    return True, "monotonic_progress"


def p4_hotspots(findings: list[dict[str, Any]], rnd: int) -> list[dict[str, Any]]:
    """Flag recurring `(file, class)` or multi-round file hotspots that still have an `open` finding."""
    by_fc: dict[tuple[str, str | None], list[dict[str, Any]]] = {}
    by_file: dict[str, list[dict[str, Any]]] = {}
    for f in findings:
        if f.get("mode") != "code":
            continue
        fr = int(f.get("round") or 0)
        if fr <= 0 or fr > rnd:
            continue
        fp = norm_path(f.get("file"))
        if not fp:
            continue
        by_fc.setdefault((fp, f.get("class")), []).append(f)
        by_file.setdefault(fp, []).append(f)
    out: list[dict[str, Any]] = []
    seen_files: set[str] = set()
    for (fp, cls), fs in sorted(by_fc.items(), key=lambda x: (x[0][0], str(x[0][1] or ""))):
        rnds = sorted({int(x.get("round") or 0) for x in fs})
        open_ids = [x["id"] for x in fs if x.get("status") == "open" and x.get("id")]
        if len(rnds) >= 2 and open_ids:
            out.append({
                "file": fp, "class": cls, "rounds": rnds,
                "total_findings": len(fs), "open_ids": open_ids,
            })
            seen_files.add(fp)
    for fp, fs in sorted(by_file.items()):
        if fp in seen_files:
            continue
        rnds = sorted({int(x.get("round") or 0) for x in fs})
        open_ids = [x["id"] for x in fs if x.get("status") == "open" and x.get("id")]
        if len(fs) >= 3 and len(rnds) >= 2 and open_ids:
            out.append({
                "file": fp, "class": None, "rounds": rnds,
                "total_findings": len(fs), "open_ids": open_ids,
            })
    return out


# ---------------------------------------------------------------------------
# Plan-time pre-authorized sensitive scope
# ---------------------------------------------------------------------------

def validate_scope_glob(g: str) -> str | None:
    s = g.strip()
    if not s:
        return "empty glob"
    if s.startswith("/") or ".." in s.split("/"):
        return f"{s!r}: must be a repo-relative path"
    if any(c in s.split("/", 1)[0] for c in "*?["):  # `**`, `*/x/**`, `?*/**`, `*.py`: no anchor directory
        return f"{s!r}: unanchored wildcard is too broad to pre-authorize"
    if "[" in s or "]" in s:
        return f"{s!r}: character classes [...] are not supported in globs"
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


# ---------------------------------------------------------------------------
# Acceptance (red-at-base) and the pytest probe verdict
# ---------------------------------------------------------------------------

def fenced_blocks(text: str, name: str) -> list[str]:
    return [m.group(1) for m in re.finditer(r"(?ms)^```" + re.escape(name) + r"[ \t]*\n(.*?)^```", text or "")]


def block_digest(text: str, name: str = "acceptance") -> str:
    """sha256 of the normalized fenced block text (stripped non-empty lines): the non-approvable freeze."""
    norm = "\n".join(ln.strip() for b in fenced_blocks(text, name) for ln in b.splitlines() if ln.strip())
    return hashlib.sha256(norm.encode()).hexdigest()


def parse_acceptance(text: str) -> tuple[list[dict[str, Any]], list[str]]:
    """```acceptance lines: `red: <pytest nodeid>...` (each `file::node`, no shell) | `pass: <sh cmd>` | `# comment`."""
    items: list[dict[str, Any]] = []
    errors: list[str] = []
    for block in fenced_blocks(text, "acceptance"):
        for raw in block.splitlines():
            ln = raw.strip()
            if not ln or ln.startswith("#"):
                continue
            key, sep, rest = ln.partition(":")
            rest = rest.strip()
            if key.strip() == "red" and sep:
                nodeids = []
                for x in rest.split():
                    while x.startswith("./"):
                        x = x[2:]
                    nodeids.append(x)
                file_ok = all("::" in x and x.split("::", 1)[0] and not x.startswith("/") and ".." not in x.split("::", 1)[0].split("/") for x in nodeids)
                if nodeids and file_ok:
                    items.append({"kind": "red", "nodeids": nodeids})
                else:
                    errors.append(f"acceptance: `{ln}` needs one or more repo-relative pytest nodeids `path::test`")
            elif key.strip() == "pass" and sep and rest:
                items.append({"kind": "pass", "cmd": rest})
            else:
                errors.append(f"acceptance: `{ln}` is neither `red: <nodeids>` nor `pass: <cmd>`")
    for i, it in enumerate(items, 1):
        it["i"] = i
    return items, errors


def classify_probe(records: list[dict[str, Any]], nodeids: list[str], rc: int) -> tuple[str, dict[str, str]]:
    """(red|green|exec_error, per-node verdict). Call-phase assertion failures and missing repo symbols
    (AttributeError, NotImplementedError, or ImportError from an existing repo module/package) count as red;
    broken environments, missing third-party packages, syntax/setup/teardown errors, skips, or xfails are exec_error."""
    per = {n: "exec_error" for n in nodeids}
    if rc not in (0, 1, 2, 4) or not records:
        return "exec_error", per
    collect_errs = {r.get("nodeid"): r for r in records if r.get("kind") == "collect_error"}
    collect_excs = {r.get("nodeid"): r for r in records if r.get("kind") == "exc" and r.get("when") == "collect"}
    if any(not (collect_excs.get(cid) or {}).get("missing_symbol") for cid in collect_errs):
        return "exec_error", per
    for n in nodeids:
        ph = {r.get("when"): r for r in records if r.get("kind") == "phase" and r.get("nodeid") == n}
        exc = {r.get("when"): r for r in records if r.get("kind") == "exc" and r.get("nodeid") == n}
        setup, call, td = ph.get("setup"), ph.get("call"), ph.get("teardown")
        if setup and call and td and not any(p.get("wasxfail") for p in ph.values()):
            if setup.get("outcome") != "passed" or td.get("outcome") != "passed":
                continue
            if call.get("outcome") == "passed":
                per[n] = "green"
            elif call.get("outcome") == "failed":
                ce = exc.get("call") or {}
                if ce.get("assertion") is True or ce.get("missing_symbol") is True:
                    per[n] = "red"
            continue
        f = n.split("::", 1)[0]
        cexc = collect_excs.get(f) or {}
        if f in collect_errs and cexc.get("missing_symbol") is True and n.split("[", 1)[0] in (cexc.get("defined_nodes") or []):
            per[n] = "red"
    vals = set(per.values())
    overall = vals.pop() if len(vals) == 1 else "exec_error"
    if overall == "green" and (rc != 0 or collect_errs):
        overall = "exec_error"
    elif overall == "red" and (rc not in (1, 2, 4) if collect_errs else rc != 1):
        overall = "exec_error"  # the exit code must agree with the per-phase record
    return overall, per


# ---------------------------------------------------------------------------
# Base manifest (.devloop/manifest.json, read only from base_sha)
# ---------------------------------------------------------------------------

DEFAULT_PYTEST = ["python3", "-m", "pytest"]
MANIFEST_KEYS = {"schema", "gate", "protect", "pytest", "suppressions", "verify", "repro"}
TOKEN_KINDS = {
    "noqa", "file-noqa", "type-ignore", "pyright-ignore", "pylint-disable", "nosec", "no-cover", "ts-ignore", "ts-nocheck",
    "ts-expect-error", "eslint-disable-next-line", "eslint-disable-line", "eslint-disable-block", "biome-ignore",
    "cov-ignore", "test-skip", "excuse-comment", "silent-except",
}


def is_blanket(token: str) -> bool:
    """Whole-scope, excuse, bare-except, or test-weakening tokens can never be allow-listed (`@ts-expect-error` errors when unused)."""
    return (token.endswith(":*") or token.startswith("test-skip:") or token == "silent-except:bare") and token != "ts-expect-error:*"


def validate_manifest(obj: Any) -> tuple[dict[str, Any] | None, list[str]]:
    if obj is None:
        return {"schema": 1, "gate": [], "protect": [], "pytest": list(DEFAULT_PYTEST), "suppressions": {"allow": []}, "verify": [], "repro": {}}, []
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
        errs.append("suppressions must be {\"allow\": [...]}")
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
                cg = c.strip().replace("\\", "/")
                while cg.startswith("./"):
                    cg = cg[2:]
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
                if (not ca or "\\" in ca or ca.startswith("/")
                        or any(seg in ("", ".", "..") for seg in ca.split("/"))
                        or any(ch in ca for ch in "*?[")):
                    errs.append(f"verify artifact {a!r} must be a normalized relative file path inside DEVLOOP_ARTIFACT_DIR")
                elif ca not in varts:
                    varts.append(ca)
        if vname and vcmd and vcovers:
            verify_out.append({"name": vname, "cmd": vcmd, "covers": vcovers, "artifacts": varts})
    if errs:
        return None, errs
    return {"schema": 1, "gate": [{"name": g["name"], "cmd": g["cmd"]} for g in gate], "protect": list(protect),
            "pytest": list(runner), "suppressions": {"allow": allow}, "verify": verify_out, "repro": obj.get("repro", {})}, []


def select_verify_rules(verify_rules: Iterable[dict[str, Any]], changed_files: Iterable[str]) -> list[dict[str, Any]]:
    """Return activated `manifest.verify` entries whose `covers` globs match `changed_files`."""
    files = list(changed_files)
    out: list[dict[str, Any]] = []
    for v in verify_rules:
        norm_covers: list[str] = []
        for raw_g in v.get("covers") or []:
            cg = str(raw_g).strip().replace("\\", "/")
            while cg.startswith("./"):
                cg = cg[2:]
            if cg and cg not in norm_covers:
                norm_covers.append(cg)
        if matched := match_globs(files, norm_covers):
            out.append({
                "name": v["name"], "cmd": v["cmd"],
                "covers": norm_covers,
                "artifacts": list(v.get("artifacts") or []),
                "matched": matched,
            })
    return out


# ---------------------------------------------------------------------------
# Suppression markers (exact tokens, per (file, token) net count) and `shortcut:` notes
# ---------------------------------------------------------------------------

PY_EXT = {".py", ".pyi"}
JS_EXT = {".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts"}
AUDIT_EXT = {".go", ".rs", ".swift", ".kt", ".java", ".rb", ".php", ".c", ".cc", ".cpp", ".h", ".m", ".mm", ".cs", ".scala", ".sh"}
TEST_SKIP_NAMES = {
    "pytest.mark.skip", "pytest.mark.skipif", "pytest.mark.xfail", "pytest.skip", "pytest.xfail", "pytest.importorskip",
    "unittest.skip", "unittest.skipIf", "unittest.skipUnless", "unittest.expectedFailure", "self.skipTest",
}
_AUDIT_RX = re.compile(r"nolint|NOLINT|#\[allow\(|#\[ignore\]|swiftlint:disable|@SuppressWarnings\(|t\.Skip\(|@Ignore\b|@Disabled\b|shellcheck disable")
_SHORTCUT_RX = re.compile(r"^(?:#|//)\s*(shortcut|ponytail):\s*(.+)$")
_EXCUSE_COMMENT_RX = re.compile(
    r"\b(?:FIXME|HACK|XXX)\b"
    r"|(?i:\b(?:workaround|quick[\s-]*fix|temp(?:orary)?\s+(?:fix|hack|workaround|bypass)|for\s+now\s*,?\s+(?:just|we|use|skip|bypass))\b)"
    r"|(?:临时(?:特判|绕过|修复|方案|处理|兜底|hack)|权宜之计|先(?:特判|绕过|硬编码|糊弄)|后续再(?:统一)?(?:修|改|重构))"
)
_JS_SKIP_RX = re.compile(r"^(?:(?:it|test|describe|context)\.(?:skip|only|todo)|x(?:it|describe|test)|f(?:it|describe))\s*\(")


_GIT_C_ESC = {"a": 7, "b": 8, "f": 12, "n": 10, "r": 13, "t": 9, "v": 11, "\\": 92, '"': 34}


def _parse_diff_path(raw: str) -> str:
    """Decode one `--- ` or `+++ ` patch path (strips trailing `\\t...`, decodes Git C-quotes, strips `a/`/`b/`)."""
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
    """`git diff -U0` -> {path: (removed base line numbers, added candidate line numbers)}.

    Splits strictly on LF (not `splitlines()`) so legal Unicode filename chars like U+0085 never split headers.
    """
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
            # File-level (`ruff: noqa` / `flake8: noqa`) has broader scope than line-level `noqa` and never cancels with it.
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
    """Extract all effective Python suppressions/excuses/silent-excepts across the whole file plus shortcut comments on `shortcut_lines`."""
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
        dotted = ".".join(parts)  # dotted names compare exactly: `skipUnless` is never a prefix match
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
    rest = re.split(r"\s--|:", rest.replace("*/", ""), maxsplit=1)[0]  # drop `-- reason` / `: reason` tails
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
    """Whole-file stateful JS/TS lexer: tracks strings (with escapes), template literals (with `${...}`),
    block-vs-object braces and control parens for regex-vs-division (`if (true) /[/*]/` vs `{...} / 2`),
    and multi-line comments."""
    toks: dict[str, list[int]] = {}
    line_comments: list[tuple[int, str]] = []
    state = "code"
    brace_stack: list[str] = []   # "stmt" | "expr" | "tmpl"
    catch_body_stack: list[int | None] = []
    catch_stage: tuple[Any, ...] | None = None
    paren_stack: list[str] = []   # "ctrl" | "stmt_fn" | "expr_fn" | "expr"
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
            elif ch in ("\r", "\u2028", "\u2029"):
                seen_nl = True
                if ch != "\r" or i + 1 >= n or text[i + 1] != "\n":
                    line_has_code = False
                i += 1
                continue
            elif ch in " \t":
                i += 1
                continue
            elif ch == "/" and i + 1 < n and text[i + 1] == "/":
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
            elif ch == "/" and i + 1 < n and text[i + 1] == "*":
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
                line_has_code, seen_nl = True, False
                pending_fn = None
                last_tok = ch
                i += 1
            elif ch == "`":
                state = "tmpl"
                line_has_code, seen_nl = True, False
                pending_fn = None
                last_tok = "`"
                i += 1
            elif ch == "=" and i + 1 < n and text[i + 1] == ">":
                line_has_code, seen_nl = True, False
                pending_fn = None
                last_tok = "=>"
                i += 2
            elif ch in ("+", "-") and i + 1 < n and text[i + 1] == ch:
                line_has_code, seen_nl = True, False
                pending_fn = None
                last_tok = ch * 2
                i += 2
            elif ch == "?" and i + 1 < n and text[i + 1] == "." and not (i + 2 < n and text[i + 2].isdigit()):
                line_has_code, seen_nl = True, False
                pending_fn = None
                last_tok = "."
                i += 2
            elif ch == "?" and i + 1 < n and text[i + 1] == "?":
                line_has_code, seen_nl = True, False
                pending_fn = None
                last_tok = "??"
                i += 2
            elif ch == "?":
                line_has_code, seen_nl = True, False
                pending_fn = None
                k = i + 1
                while k < n and text[k] in " \t\r\n":
                    k += 1
                if k < n and text[k] not in (")", ",", ";", "}", "]"):
                    ternary_stack[-1] += 1
                last_tok = "?"
                i += 1
            elif ch == ":":
                line_has_code, seen_nl = True, False
                pending_fn = None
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
                line_has_code, seen_nl = True, False
                last_tok = "("
                i += 1
            elif ch == ")":
                pk = paren_stack.pop() if paren_stack else "expr"
                if catch_stage is not None and catch_stage[0] == "param" and len(paren_stack) == catch_stage[2]:
                    catch_stage = ("ready", catch_stage[1])
                if len(ternary_stack) > 1:
                    ternary_stack.pop()
                if len(class_stack) > 1:
                    class_stack.pop()
                line_has_code, seen_nl = True, False
                pending_fn = None
                last_tok = ")stmt" if pk == "ctrl" else ")fnexpr" if pk == "expr_fn" else ")fndecl" if pk == "stmt_fn" else ")"
                i += 1
            elif ch == "[":
                bracket_depth += 1
                ternary_stack.append(0)
                class_stack.append([])
                line_has_code, seen_nl = True, False
                pending_fn = None
                last_tok = "["
                i += 1
            elif ch == "]":
                bracket_depth = max(0, bracket_depth - 1)
                if len(ternary_stack) > 1:
                    ternary_stack.pop()
                if len(class_stack) > 1:
                    class_stack.pop()
                line_has_code, seen_nl = True, False
                pending_fn = None
                last_tok = "]"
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
                pending_fn = None
                line_has_code, seen_nl = True, False
                last_tok = "{"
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
                pending_fn = None
                line_has_code, seen_nl = True, False
                if bkind == "tmpl":
                    state = "tmpl"
                    last_tok = "`"
                else:
                    last_tok = "}stmt" if bkind == "stmt" else "}expr"
                i += 1
            elif ch == "/":
                line_has_code, seen_nl = True, False
                pending_fn = None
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
                    last_tok = "prop"
                    pending_fn = None
                else:
                    if word == "catch":
                        catch_stage = ("kw", ln)
                    if word == "async":
                        async_expr = _in_expr()
                        pending_fn = None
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
                line_has_code, seen_nl = True, False
                last_tok = ch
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
                state = "code"
                line_has_code = False
                seen_nl = True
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
                state = "code"
                seen_nl = False
                last_tok = "${"
                i += 2
            elif ch == "`":
                state = "code"
                last_tok = "`"
                i += 1
            else:
                i += 1
        elif state == "regex":
            if ch == "\\" and i + 1 < n and text[i + 1] != "\n":
                i += 2
            elif ch == "\n":
                ln += 1
                state = "code"
                line_has_code = False
                seen_nl = True
                line_start_state[ln] = "code"
                i += 1
            elif ch == "[":
                in_regex_cls = True
                i += 1
            elif ch == "]":
                in_regex_cls = False
                i += 1
            elif ch == "/" and not in_regex_cls:
                state = "code"
                last_tok = "regex"
                i += 1
            else:
                i += 1
    for n_ln, raw_ln in enumerate(text.split("\n"), 1):
        if line_start_state.get(n_ln) == "code":
            if _JS_SKIP_RX.match(raw_ln.lstrip()):
                toks.setdefault("test-skip:*", []).append(n_ln)
    return toks, line_comments


def scan_markers(path: str, base_text: str, cand_text: str, removed: set[int], added: set[int]) -> tuple[dict[str, dict[str, list[int]]], list[dict[str, Any]], list[dict[str, Any]]]:
    """({"removed": {token: lines}, "added": {token: lines}}, shortcuts, audit) for one changed file.

    Python and JS/TS compute whole-file effective suppressions on base vs candidate so lexical boundary changes
    outside the Git hunk (e.g. closing a template literal or triple-quoted string) cannot smuggle suppressions in.
    """
    ext = "." + path.rsplit(".", 1)[-1].lower() if "." in path.rsplit("/", 1)[-1] else ""
    sides: dict[str, dict[str, list[int]]] = {"removed": {}, "added": {}}
    shortcuts: list[dict[str, Any]] = []
    audit: list[dict[str, Any]] = []
    cand_lines = cand_text.splitlines()
    if ext in PY_EXT:
        try:
            sides["removed"] = _py_markers(base_text, set())[0] if base_text else {}
            sides["added"], comments = _py_markers(cand_text, added) if cand_text else ({}, [])
        except (tokenize.TokenError, IndentationError, SyntaxError) as e:  # unparseable: audit only, never silent
            return {"removed": {}, "added": {}}, [], [{"file": path, "line": None, "text": f"tokenize failed: {e}"}]
        for ln, c in comments:
            if m := _SHORTCUT_RX.match(c.strip()):
                shortcuts.append({"file": path, "line": ln, "text": m.group(2).strip(), "has_trigger": "," in m.group(2)})
    elif ext in JS_EXT:
        sides["removed"] = _js_markers(base_text, set())[0] if base_text else {}
        sides["added"], jcomments = _js_markers(cand_text, added) if cand_text else ({}, [])
        for ln, c in jcomments:
            if m := _SHORTCUT_RX.match(c.strip()):
                shortcuts.append({"file": path, "line": ln, "text": m.group(2).strip(), "has_trigger": "," in m.group(2)})
    elif ext in AUDIT_EXT:
        audit += [{"file": path, "line": n, "text": cand_lines[n - 1].strip()[:160]}
                  for n in sorted(added) if 1 <= n <= len(cand_lines) and _AUDIT_RX.search(cand_lines[n - 1])]
    return sides, shortcuts, audit


def suppression_digest(hits: list[dict[str, Any]]) -> str:
    return hashlib.sha256(json.dumps(sorted([h["file"], h["token"], h["net"]] for h in hits)).encode()).hexdigest()[:12]
