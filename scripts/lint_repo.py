#!/usr/bin/env python3
"""Deterministic repository architecture, compatibility, suppression, and contract linter.

Replaces unenforceable prose rules with AST, schema, runtime-import, and contract checks.
Runs cleanly under Python 3.9+ with stdlib only.
"""

from __future__ import annotations

import argparse
import ast
import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

DEVLOOP_FORBIDDEN_IMPORTS = frozenset({
    "subprocess", "shutil", "http", "socket", "ftplib", "ssl", "multiprocessing",
    "ctypes", "pty", "pexpect", "webbrowser", "requests", "httpx",
    "anthropic", "openai", "google", "litellm",
})
DEVLOOP_FORBIDDEN_SUBMODULES = frozenset({"urllib.request", "urllib.error"})
DEVLOOP_IO_MODULES = frozenset({"ledger.py"})
PURE_FORBIDDEN_IMPORTS = frozenset({"os", "pathlib", "tempfile", "glob", "sys", "time", "random"})
PURE_FORBIDDEN_BUILTINS = frozenset({"open", "print", "input", "eval", "exec", "__import__"})
PURE_FORBIDDEN_ATTR_CALLS = frozenset({"now", "utcnow", "today", "system", "popen"})

PY310_TYPING_NAMES = frozenset({
    "Self", "TypeAlias", "Never", "LiteralString", "NotRequired", "Required",
    "TypeGuard", "ParamSpec", "Concatenate", "Unpack", "TypeVarTuple",
})
VERSIONED_MODEL_RE = re.compile(
    r"\b(?:claude-(?:opus|sonnet|haiku)-\d|gemini-\d+(?:\.\d+)?-(?:neon|carbon|pro|flash)|gpt-\d+\.\d+-[a-z0-9]+)\b",
    re.I,
)
PLACEHOLDER_RE = re.compile(r"\{\{[a-z0-9_]+\}\}")
SKILL_CLI_RE = re.compile(r"`(?:python3\s+\S+/)?loop\.py\s+([a-z][a-z0-9-]*)([^`]*)`")
CLI_FLAG_RE = re.compile(r"(?<![A-Za-z0-9_-])(--[A-Za-z0-9_-]+)")
QUOTED_STR_RE = re.compile(r'"[^"]*"|\'[^\']*\'')


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load module {name} from {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _parse_py(path: Path) -> tuple[ast.Module | None, str | None]:
    try:
        src = path.read_text(encoding="utf-8")
    except OSError as exc:
        return None, f"{path}: cannot read ({exc})"
    try:
        return ast.parse(src, filename=str(path)), None
    except SyntaxError as exc:
        return None, f"{path}:{exc.lineno}: syntax error: {exc.msg}"


def _has_future_annotations(tree: ast.Module) -> bool:
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module == "__future__":
            if any(alias.name == "annotations" for alias in node.names):
                return True
    return False


def _has_type_annotations(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.AnnAssign):
            return True
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.returns is not None:
                return True
            args = node.args.posonlyargs + node.args.args + node.args.kwonlyargs
            if any(a.annotation is not None for a in args):
                return True
            if node.args.vararg and node.args.vararg.annotation is not None:
                return True
            if node.args.kwarg and node.args.kwarg.annotation is not None:
                return True
    return False


def _iter_imported_names(tree: ast.Module) -> list[tuple[int, str, str]]:
    """Return (lineno, root_pkg, full_module) for every import statement."""
    out: list[tuple[int, str, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                out.append((node.lineno, alias.name.split(".", 1)[0], alias.name))
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            root_pkg = node.module.split(".", 1)[0]
            out.append((node.lineno, root_pkg, node.module))
            for alias in node.names:
                if alias.name != "*":
                    out.append((node.lineno, root_pkg, f"{node.module}.{alias.name}"))
    return out


def check_devloop_purity(repo_root: Path) -> list[str]:
    errs: list[str] = []
    devloop_dir = repo_root / "scripts" / "devloop"
    if not devloop_dir.is_dir():
        return [f"missing directory: {devloop_dir.relative_to(repo_root)}"]

    for path in sorted(devloop_dir.glob("*.py")):
        rel = path.relative_to(repo_root).as_posix()
        tree, perr = _parse_py(path)
        if perr or tree is None:
            errs.append(perr or f"{rel}: parse failed")
            continue
        is_pure = path.name not in DEVLOOP_IO_MODULES
        for lineno, root_pkg, full_mod in _iter_imported_names(tree):
            if root_pkg in DEVLOOP_FORBIDDEN_IMPORTS or full_mod in DEVLOOP_FORBIDDEN_SUBMODULES:
                errs.append(f"{rel}:{lineno}: forbidden impure import `{full_mod}` in scripts/devloop/")
            if is_pure and root_pkg in PURE_FORBIDDEN_IMPORTS:
                errs.append(f"{rel}:{lineno}: pure module cannot import `{full_mod}`")
        if not is_pure:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if isinstance(node.func, ast.Name) and node.func.id in PURE_FORBIDDEN_BUILTINS:
                errs.append(f"{rel}:{node.lineno}: pure module cannot call `{node.func.id}()`")
            if isinstance(node.func, ast.Attribute) and node.func.attr in PURE_FORBIDDEN_ATTR_CALLS:
                errs.append(f"{rel}:{node.lineno}: pure module cannot call `.{node.func.attr}()`")

    probe_dir = repo_root / "scripts" / "probe"
    if probe_dir.is_dir():
        for path in sorted(probe_dir.glob("*.py")):
            rel = path.relative_to(repo_root).as_posix()
            tree, perr = _parse_py(path)
            if perr or tree is None:
                errs.append(perr or f"{rel}: parse failed")
                continue
            for lineno, root_pkg, full_mod in _iter_imported_names(tree):
                parts = full_mod.split(".")
                if root_pkg in ("devloop", "loop") or any(p in ("devloop", "loop") for p in parts):
                    errs.append(f"{rel}:{lineno}: probe module must stay decoupled from `{full_mod}`")
    return errs


def check_py39_compat(repo_root: Path, *, run_py39_import: bool = True) -> list[str]:
    errs: list[str] = []
    scripts_dir = repo_root / "scripts"
    py_files = sorted(
        p for p in scripts_dir.rglob("*.py")
        if "__pycache__" not in p.parts
    )
    for path in py_files:
        rel = path.relative_to(repo_root).as_posix()
        tree, perr = _parse_py(path)
        if perr or tree is None:
            errs.append(perr or f"{rel}: parse failed")
            continue
        if _has_type_annotations(tree) and not _has_future_annotations(tree):
            errs.append(f"{rel}:1: typed module must declare `from __future__ import annotations` (Python 3.9)")
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "tomllib":
                        errs.append(f"{rel}:{node.lineno}: `tomllib` requires Python 3.11+")
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                if node.module == "tomllib":
                    errs.append(f"{rel}:{node.lineno}: `tomllib` requires Python 3.11+")
                if node.module == "itertools":
                    for alias in node.names:
                        if alias.name == "pairwise":
                            errs.append(f"{rel}:{node.lineno}: `itertools.pairwise` requires Python 3.10+")
                if node.module == "typing":
                    for alias in node.names:
                        if alias.name in PY310_TYPING_NAMES:
                            errs.append(f"{rel}:{node.lineno}: `typing.{alias.name}` requires Python 3.10+")
            elif isinstance(node, ast.Attribute) and node.attr == "UTC":
                if isinstance(node.value, ast.Name) and node.value.id in ("datetime", "dt"):
                    errs.append(f"{rel}:{node.lineno}: `{node.value.id}.UTC` requires Python 3.11+; use timezone.utc")
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                if node.func.id in ("isinstance", "issubclass") and len(node.args) >= 2:
                    if isinstance(node.args[1], ast.BinOp) and isinstance(node.args[1].op, ast.BitOr):
                        errs.append(f"{rel}:{node.lineno}: `{node.func.id}(..., A | B)` requires Python 3.10+; use a tuple")
                if node.func.id == "zip" and any(kw.arg == "strict" for kw in node.keywords):
                    errs.append(f"{rel}:{node.lineno}: `zip(..., strict=...)` requires Python 3.10+")

    if run_py39_import and Path("/usr/bin/python3").is_file():
        probe_cmd = [
            "/usr/bin/python3", "-c",
            "import ast, pathlib, sys; "
            "sdir = pathlib.Path(sys.argv[1]); "
            "[ast.parse(p.read_text(encoding='utf-8'), filename=str(p)) for p in sorted(sdir.rglob('*.py')) if '__pycache__' not in p.parts]; "
            "sys.path.insert(0, str(sdir)); "
            "sys.path.insert(0, str(sdir / 'probe')); "
            "import devloop.kernel, devloop.policy, devloop.ledger, devloop.quota, devloop_probe, loop, lint_repo",
            str(scripts_dir),
        ]
        res = subprocess.run(probe_cmd, capture_output=True, text=True)
        if res.returncode != 0:
            detail = (res.stderr or res.stdout).strip().splitlines()[-1:] or ["unknown error"]
            errs.append(f"/usr/bin/python3 syntax/import check failed: {detail[0]}")
    return errs


def check_roles_schema(repo_root: Path) -> list[str]:
    errs: list[str] = []
    roles_path = repo_root / "roles.json"
    if not roles_path.is_file():
        return ["missing roles.json"]
    try:
        data = json.loads(roles_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [f"roles.json: invalid JSON ({exc})"]
    if not isinstance(data, dict):
        return ["roles.json: root must be a JSON object"]
    if data.get("schema_version") not in (3, 4):
        errs.append(f"roles.json: unsupported schema_version={data.get('schema_version')!r}")
    fams = data.get("families")
    if not isinstance(fams, dict) or not fams:
        errs.append("roles.json: families must be a non-empty object")
        return errs
    for fname, cfg in fams.items():
        if not isinstance(cfg, dict):
            errs.append(f"roles.json: family `{fname}` must be an object")
            continue
        tgt = cfg.get("t3_target")
        if not isinstance(tgt, dict) or not str(tgt.get("model") or "").strip() or not str(tgt.get("providerInstanceId") or "").strip():
            errs.append(f"roles.json: family `{fname}` t3_target requires model and providerInstanceId")
        qsrcs = cfg.get("quota_sources")
        if not isinstance(qsrcs, list) or not qsrcs:
            errs.append(f"roles.json: family `{fname}` requires non-empty quota_sources")
            continue
        for idx, qs in enumerate(qsrcs):
            if not isinstance(qs, dict) or not str(qs.get("provider") or "").strip():
                errs.append(f"roles.json: family `{fname}` quota_sources[{idx}] missing provider")
            elif qs.get("kind", "subscription") not in ("subscription", "balance"):
                errs.append(f"roles.json: family `{fname}` quota_sources[{idx}] invalid kind={qs.get('kind')!r}")
    orders = data.get("review_order_by_author_family")
    if not isinstance(orders, dict):
        errs.append("roles.json: review_order_by_author_family must be an object")
    else:
        for author, reviewers in orders.items():
            if author not in fams:
                errs.append(f"roles.json: review_order_by_author_family has unknown author `{author}`")
            if not isinstance(reviewers, list) or not reviewers:
                errs.append(f"roles.json: review_order_by_author_family[{author!r}] must be non-empty list")
                continue
            if author in reviewers:
                errs.append(f"roles.json: self-review forbidden in review_order_by_author_family[{author!r}]")
            for rf in reviewers:
                if rf not in fams:
                    errs.append(f"roles.json: unknown reviewer family `{rf}` for author `{author}`")
    for section in ("review_policy", "budget"):
        if not isinstance(data.get(section), dict):
            errs.append(f"roles.json: missing `{section}` object")
    return errs


def check_no_hardcoded_models_or_hosts(repo_root: Path) -> list[str]:
    errs: list[str] = []
    roles_path = repo_root / "roles.json"
    forbidden_literals: set[str] = set()
    if roles_path.is_file():
        try:
            roles = json.loads(roles_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            roles = {}
        for fam in (roles.get("families") or {}).values():
            if not isinstance(fam, dict):
                continue
            for val in fam.values():
                if not isinstance(val, dict):
                    continue
                if isinstance(val.get("model"), str) and val["model"].strip():
                    forbidden_literals.add(val["model"].strip())
                pid = val.get("providerInstanceId")
                if isinstance(pid, str) and (len(pid) > 8 or "_" in pid or any(c.isupper() for c in pid)):
                    forbidden_literals.add(pid.strip())

    scan_paths: list[Path] = []
    for sub in ("scripts/loop.py", "SKILL.md", "AGENTS.md"):
        p = repo_root / sub
        if p.is_file():
            scan_paths.append(p)
    for folder, pat in (("scripts/devloop", "*.py"), ("scripts/probe", "*.py"), ("prompts", "*.md")):
        d = repo_root / folder
        if d.is_dir():
            scan_paths.extend(sorted(d.glob(pat)))

    for path in scan_paths:
        rel = path.relative_to(repo_root).as_posix()
        txt = path.read_text(encoding="utf-8")
        for lineno, line in enumerate(txt.splitlines(), 1):
            for lit in sorted(forbidden_literals):
                if lit in line:
                    errs.append(f"{rel}:{lineno}: hardcoded model/host literal `{lit}` (drive via roles.json)")
            if m := VERSIONED_MODEL_RE.search(line):
                if m.group(0) not in forbidden_literals:
                    errs.append(f"{rel}:{lineno}: hardcoded model version `{m.group(0)}` (drive via roles.json)")
    return errs


def check_manifest_schema(repo_root: Path) -> list[str]:
    errs: list[str] = []
    mpath = repo_root / ".devloop" / "manifest.json"
    if not mpath.is_file():
        return ["missing .devloop/manifest.json"]
    try:
        m = json.loads(mpath.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [f".devloop/manifest.json: invalid JSON ({exc})"]
    if not isinstance(m, dict):
        return [".devloop/manifest.json: root must be a JSON object"]
    if m.get("schema") != 1:
        errs.append(".devloop/manifest.json: schema must be 1")
    gates = m.get("gate")
    if not isinstance(gates, list) or not gates:
        errs.append(".devloop/manifest.json: gate must be a non-empty list")
    else:
        seen_gates: set[str] = set()
        for idx, g in enumerate(gates):
            if not isinstance(g, dict) or not str(g.get("name") or "").strip() or not str(g.get("cmd") or "").strip():
                errs.append(f".devloop/manifest.json: gate[{idx}] requires non-empty name and cmd")
                continue
            gname = str(g["name"]).strip()
            if gname in seen_gates:
                errs.append(f".devloop/manifest.json: duplicate gate name `{gname}`")
            seen_gates.add(gname)
    raw_verify = m.get("verify")
    if raw_verify is not None:
        if not isinstance(raw_verify, list):
            errs.append(".devloop/manifest.json: verify must be a list")
        else:
            seen_verify: set[str] = set()
            for idx, v in enumerate(raw_verify):
                if not isinstance(v, dict) or not str(v.get("name") or "").strip() or not str(v.get("cmd") or "").strip():
                    errs.append(f".devloop/manifest.json: verify[{idx}] requires non-empty name and cmd")
                    continue
                vname = str(v["name"]).strip()
                if vname in seen_verify:
                    errs.append(f".devloop/manifest.json: duplicate verify name `{vname}`")
                seen_verify.add(vname)
                covers = v.get("covers")
                if not isinstance(covers, list) or not covers or any(not isinstance(c, str) or not c.strip() for c in covers):
                    errs.append(f".devloop/manifest.json: verify[{idx}] requires non-empty string list `covers`")
    for p in m.get("protect") or []:
        if not isinstance(p, str) or not p.strip():
            errs.append(".devloop/manifest.json: protect entries must be non-empty strings")
        elif not any(c in p for c in "*?[") and not (repo_root / p).exists():
            errs.append(f".devloop/manifest.json: protected path `{p}` does not exist")
    allow = (m.get("suppressions") or {}).get("allow") or []
    for idx, entry in enumerate(allow):
        if not isinstance(entry, dict):
            errs.append(f".devloop/manifest.json: suppressions.allow[{idx}] must be an object")
            continue
        if not str(entry.get("rule") or "").strip() or not str(entry.get("reason") or "").strip():
            errs.append(f".devloop/manifest.json: suppressions.allow[{idx}] requires rule and reason")
        for p in entry.get("paths") or []:
            if not isinstance(p, str) or not (repo_root / p).is_file():
                errs.append(f".devloop/manifest.json: suppressions.allow[{idx}] missing path `{p}`")
    return errs


def check_repo_suppressions(repo_root: Path) -> list[str]:
    errs: list[str] = []
    policy_path = repo_root / "scripts" / "devloop" / "policy.py"
    if not policy_path.is_file():
        return ["missing scripts/devloop/policy.py"]
    policy = _load_module("_lint_devloop_policy", policy_path)
    mpath = repo_root / ".devloop" / "manifest.json"
    allow: list[dict[str, Any]] = []
    if mpath.is_file():
        try:
            allow = ((json.loads(mpath.read_text(encoding="utf-8")).get("suppressions") or {}).get("allow") or [])
        except (OSError, json.JSONDecodeError):
            allow = []

    prod_files = sorted(
        p for p in (repo_root / "scripts").rglob("*.py")
        if "__pycache__" not in p.parts and not p.name.startswith("test_")
    )
    for path in prod_files:
        rel = path.relative_to(repo_root).as_posix()
        src = path.read_text(encoding="utf-8")
        all_lines = set(range(1, len(src.splitlines()) + 1))
        sides, _, _ = policy.scan_markers(rel, "", src, set(), all_lines)
        for tok, lns in sorted(sides["added"].items()):
            ok = not policy.is_blanket(tok) and any(
                a.get("rule") == tok and rel in (a.get("paths") or []) for a in allow
            )
            if not ok:
                errs.append(f"{rel}:{lns[0]}: unauthorized suppression/slop marker `{tok}` (lines {lns})")
    return errs


def _load_loop_contracts(repo_root: Path) -> tuple[dict[str, set[str]], dict[str, dict[str, str]], frozenset[str], frozenset[str], list[str]]:
    scripts_dir = str((repo_root / "scripts").resolve())
    added = scripts_dir not in sys.path
    if added:
        sys.path.insert(0, scripts_dir)
    try:
        loop_mod = _load_module("_lint_loop", repo_root / "scripts" / "loop.py")
    except Exception as exc:
        return {}, {}, frozenset(), frozenset(), [f"scripts/loop.py: failed to load ({exc})"]
    finally:
        if added and scripts_dir in sys.path:
            sys.path.remove(scripts_dir)

    parser = loop_mod.build_parser()
    sub_flags: dict[str, set[str]] = {}
    sub_helps: dict[str, dict[str, str]] = {}
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for cmd_name, sub_p in action.choices.items():
                flags: set[str] = set()
                helps: dict[str, str] = {}
                for sub_act in sub_p._actions:
                    for opt in sub_act.option_strings:
                        if opt.startswith("--"):
                            flags.add(opt)
                            helps[opt] = str(sub_act.help or "")
                sub_flags[cmd_name] = flags
                sub_helps[cmd_name] = helps
    imp_ph = frozenset(getattr(loop_mod, "IMPLEMENTER_PLACEHOLDERS", ()))
    job_ph = frozenset(getattr(loop_mod, "JOB_PLACEHOLDERS", ()))
    return sub_flags, sub_helps, imp_ph, job_ph, []


def check_prompt_templates(
    repo_root: Path,
    imp_placeholders: frozenset[str],
    job_placeholders: frozenset[str],
) -> list[str]:
    errs: list[str] = []
    pdir = repo_root / "prompts"
    if not pdir.is_dir():
        return ["missing prompts/ directory"]

    required_templates = ("implement.md", "review.md", "plan-review.md", "council.md", "taste.md")
    for fname in required_templates:
        fpath = pdir / fname
        if not fpath.is_file():
            errs.append(f"missing prompts/{fname}")
            continue
        txt = fpath.read_text(encoding="utf-8")
        rel = f"prompts/{fname}"
        used = set(PLACEHOLDER_RE.findall(txt))
        if fname == "taste.md":
            if used:
                errs.append(f"{rel}: taste.md must not contain placeholders {sorted(used)}")
            continue
        allowed = imp_placeholders if fname == "implement.md" else job_placeholders
        if unknown := sorted(used - allowed):
            errs.append(f"{rel}: unknown template placeholder(s) {unknown}")

        # KV-Cache static-prefix order: static boundary -> Frozen Task -> dynamic Job/Work Items
        boundary_tok = "EXECUTION BOUNDARY" if fname == "implement.md" else "READ-ONLY BOUNDARY"
        frozen_tok = "## Frozen Task & Base Contract"
        dynamic_tok = "## Actionable Work Items" if fname == "implement.md" else "## Job &"
        for tok in (boundary_tok, frozen_tok, dynamic_tok):
            if tok not in txt:
                errs.append(f"{rel}: missing required structural marker `{tok}`")
        if boundary_tok in txt and frozen_tok in txt and dynamic_tok in txt:
            if not (txt.index(boundary_tok) < txt.index(frozen_tok) < txt.index(dynamic_tok)):
                errs.append(f"{rel}: KV-cache prefix order violated (must be `{boundary_tok}` < `{frozen_tok}` < `{dynamic_tok}`)")

        if fname == "implement.md":
            continue
        # Attention tail-focus order for reviewer/juror templates
        req_tok = "{{required_findings_block}}"
        out_tok = "## Output Format"
        skel_tok = "{{json_skeleton}}"
        for tok in (req_tok, out_tok, skel_tok):
            if tok not in txt:
                errs.append(f"{rel}: missing required tail marker `{tok}`")
        if dynamic_tok in txt and req_tok in txt and out_tok in txt and skel_tok in txt:
            if not (txt.index(dynamic_tok) < txt.index(req_tok) < txt.index(out_tok) < txt.index(skel_tok)):
                errs.append(f"{rel}: attention tail order violated (must be `{dynamic_tok}` < `{req_tok}` < `{out_tok}` < `{skel_tok}`)")
        if out_tok in txt:
            before_out = txt.split(out_tok, 1)[0]
            tail_window = before_out[-450:].lower()
            if not re.search(r"final (?:severity|judgment) check|severity follows real impact|disproportionate", tail_window):
                errs.append(f"{rel}: missing tail calibration anchor immediately before `{out_tok}`")
    return errs


def check_cli_and_skill_sync(repo_root: Path, sub_flags: dict[str, set[str]]) -> list[str]:
    errs: list[str] = []
    skill_path = repo_root / "SKILL.md"
    if not skill_path.is_file():
        return errs
    txt = skill_path.read_text(encoding="utf-8")
    for lineno, line in enumerate(txt.splitlines(), 1):
        for m in SKILL_CLI_RE.finditer(line):
            cmd, rest = m.group(1), m.group(2)
            if cmd not in sub_flags:
                errs.append(f"SKILL.md:{lineno}: unknown loop.py subcommand `{cmd}`")
                continue
            valid = sub_flags[cmd]
            unquoted = QUOTED_STR_RE.sub("", rest)
            for flag in CLI_FLAG_RE.findall(unquoted):
                if flag not in valid:
                    errs.append(f"SKILL.md:{lineno}: unknown flag `{flag}` for `loop.py {cmd}`")
    return errs


LOCAL_SCRIPT_MODULES = frozenset({"devloop", "loop", "lint_repo", "test_loop"})
REQUIRED_START_HELP_FLAGS = ("--goal", "--risk", "--ephemeral", "--accept", "--task-dir")


def check_test_standalone_import(repo_root: Path) -> list[str]:
    """Ensure every scripts/test_*.py importing local scripts/ modules bootstraps sys.path first."""
    errs: list[str] = []
    scripts_dir = repo_root / "scripts"
    for path in sorted(scripts_dir.glob("test_*.py")):
        rel = path.relative_to(repo_root).as_posix()
        tree, perr = _parse_py(path)
        if perr or tree is None:
            errs.append(perr or f"{rel}: parse failed")
            continue
        sys_path_ready = False
        for node in tree.body:
            if not sys_path_ready:
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Attribute) and sub.attr == "path" and isinstance(sub.value, ast.Name) and sub.value.id == "sys":
                        sys_path_ready = True
                        break
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root_pkg = alias.name.split(".", 1)[0]
                    if root_pkg in LOCAL_SCRIPT_MODULES and not sys_path_ready:
                        errs.append(f"{rel}:{node.lineno}: local import `{alias.name}` before bootstrapping sys.path (breaks direct unittest)")
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                root_pkg = node.module.split(".", 1)[0]
                if root_pkg in LOCAL_SCRIPT_MODULES and not sys_path_ready:
                    errs.append(f"{rel}:{node.lineno}: local import `from {node.module}` before bootstrapping sys.path (breaks direct unittest)")
    return errs


def check_cli_help_completeness(sub_helps: dict[str, dict[str, str]]) -> list[str]:
    errs: list[str] = []
    start_helps = sub_helps.get("start") or {}
    for flag in REQUIRED_START_HELP_FLAGS:
        if not start_helps.get(flag, "").strip():
            errs.append(f"scripts/loop.py: `start {flag}` must define a non-empty argparse help string")
    goal_help = start_helps.get("--goal", "")
    for tok in ("Goal:", "Req:", "Non-goal:"):
        if tok not in goal_help:
            errs.append(f"scripts/loop.py: `start --goal` help must document `{tok}` atomic clause format")
    return errs


def lint_all(repo_root: Path, *, run_py39_import: bool = True) -> list[str]:
    errs: list[str] = []
    errs.extend(check_devloop_purity(repo_root))
    errs.extend(check_py39_compat(repo_root, run_py39_import=run_py39_import))
    errs.extend(check_roles_schema(repo_root))
    errs.extend(check_no_hardcoded_models_or_hosts(repo_root))
    errs.extend(check_manifest_schema(repo_root))
    errs.extend(check_repo_suppressions(repo_root))
    errs.extend(check_test_standalone_import(repo_root))
    sub_flags, sub_helps, imp_ph, job_ph, load_errs = _load_loop_contracts(repo_root)
    errs.extend(load_errs)
    if not load_errs:
        errs.extend(check_prompt_templates(repo_root, imp_ph, job_ph))
        errs.extend(check_cli_and_skill_sync(repo_root, sub_flags))
        errs.extend(check_cli_help_completeness(sub_helps))
    return errs


def main() -> int:
    ap = argparse.ArgumentParser(description="Deterministic repository invariant linter for dev-loop")
    ap.add_argument("--root", default=str(Path(__file__).resolve().parent.parent), help="Repository root path")
    ap.add_argument("--skip-py39-import", action="store_true", help="Skip /usr/bin/python3 runtime import probe")
    args = ap.parse_args()
    errs = lint_all(Path(args.root).resolve(), run_py39_import=not args.skip_py39_import)
    if errs:
        for e in errs:
            print(f"LINT ERROR: {e}", file=sys.stderr)
        return 1
    print("OK: all repository invariants passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
