"""dev-loop pytest probe (loaded with `-p devloop_probe`): per-phase outcomes, assertion vs execution errors,
the interpreter/dependency fingerprint, and the config/conftest/ignored-module files that actually ran.

Writes JSON lines to $DEVLOOP_ARTIFACT_DIR/pytest-probe.jsonl. Must stay Python 3.9 compatible.
"""

import ast
import hashlib
import importlib.machinery
import json
import os
import sys

_SKIP_DIRS = (".venv", "venv", "site-packages", "node_modules")
_ALL_SUFFIXES = tuple(importlib.machinery.all_suffixes())
PROBE_SCHEMA_REV = 2


def _write(rec):
    d = os.environ.get("DEVLOOP_ARTIFACT_DIR")
    if d:
        with open(os.path.join(d, "pytest-probe.jsonl"), "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")


def _sha(path):
    try:
        with open(path, "rb") as fh:
            return hashlib.sha256(fh.read()).hexdigest()
    except OSError:
        return None


def _rel(path, root):
    return os.path.relpath(os.path.realpath(path), root).replace(os.sep, "/")


def _root(config):
    return os.path.realpath(str(getattr(config, "rootpath", None) or config.rootdir))


def pytest_configure(config):
    ini = getattr(config, "inipath", None) or getattr(config, "inifile", None)
    root = _root(config)
    _write({"kind": "config", "rootpath": root, "inipath": _rel(str(ini), root) if ini else None,
            "inipath_sha": _sha(str(ini)) if ini else None})


def pytest_sessionstart(session):
    import pytest
    try:
        from importlib import metadata
        dists = sorted("%s==%s" % (d.metadata["Name"], d.version) for d in metadata.distributions())
    except Exception:  # a broken dist must not hide the run; the empty digest still compares
        dists = []
    _write({"kind": "env", "executable": sys.executable, "version": sys.version, "pytest": pytest.__version__,
            "deps": hashlib.sha256("\n".join(dists).encode()).hexdigest()})


def pytest_collectreport(report):
    if report.failed:
        _write({"kind": "collect_error", "nodeid": report.nodeid})


def pytest_runtest_logreport(report):
    _write({"kind": "phase", "nodeid": report.nodeid, "when": report.when, "outcome": report.outcome,
            "wasxfail": hasattr(report, "wasxfail")})


def _in_dir(path, d):
    return path == d or path.startswith(d + os.sep)


def _in_skip_dir(path, root):
    if not _in_dir(path, root):
        return False
    rel = "" if path == root else _rel(path, root)
    return any(part in _SKIP_DIRS for part in rel.split("/") if part)


def _unwrap_import_error(val):
    if isinstance(val, ImportError):
        return val
    if val is not None and type(val).__name__ == "CollectError":
        inner = getattr(val, "__cause__", None) or getattr(val, "__context__", None)
        if isinstance(inner, ImportError):
            return inner
    return None


def _is_repo_import_error(val, root, test_fspath=None):
    err = _unwrap_import_error(val)
    if err is None:
        return False
    test_real = os.path.realpath(test_fspath) if test_fspath else None
    if not isinstance(err, ModuleNotFoundError):
        p = getattr(err, "path", None)
        if not p:
            return False
        rp = os.path.realpath(str(p))
        if test_real and rp == test_real:
            return False
        return _in_dir(rp, root) and not _in_skip_dir(rp, root)
    mod_name = getattr(err, "name", None) or ""
    if "." not in mod_name:
        return False  # bare `import missing_pkg` is an uninstalled dependency or typo, never TDD red
    if test_real and _in_dir(test_real, root):
        rel_test = _rel(test_real, root)
        if rel_test.endswith(".py") and mod_name.replace(".", "/") == rel_test[:-3]:
            return False
    top = mod_name.split(".", 1)[0]
    if not top or top in _SKIP_DIRS:
        return False
    for base in (root, os.path.join(root, "src")):
        if os.path.isdir(os.path.join(base, top)) or os.path.isfile(os.path.join(base, top + ".py")):
            return True
    return False


def _ast_defined_nodes(fspath, rel_nodeid):
    try:
        with open(fspath, "r", encoding="utf-8", errors="replace") as fh:
            tree = ast.parse(fh.read(), filename=fspath)
    except (OSError, SyntaxError):
        return []
    out = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            out.append("%s::%s" % (rel_nodeid, node.name))
        elif isinstance(node, ast.ClassDef):
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    out.append("%s::%s::%s" % (rel_nodeid, node.name, item.name))
    return sorted(set(out))


def pytest_exception_interact(node, call, report):
    import pytest
    exc = call.excinfo
    val = exc.value if exc else None
    when = getattr(report, "when", "collect")
    root = _root(node.config)
    rec = {
        "kind": "exc",
        "nodeid": report.nodeid,
        "when": when,
        "assertion": bool(exc and exc.errisinstance((AssertionError, pytest.fail.Exception))),
    }
    if when == "call":
        if val is not None and (isinstance(val, (AttributeError, NotImplementedError)) or _is_repo_import_error(val, root)):
            rec["missing_symbol"] = True
    elif when == "collect":
        fspath = str(getattr(node, "path", None) or getattr(node, "fspath", "") or os.path.join(root, report.nodeid))
        if val is not None and _is_repo_import_error(val, root, test_fspath=fspath):
            rec["missing_symbol"] = True
            rec["defined_nodes"] = _ast_defined_nodes(fspath, report.nodeid)
    _write(rec)


def _owns_mod(sp, mod_name, rf):
    parts = mod_name.split(".")
    base = os.path.join(sp, *parts)
    if any(os.path.realpath(base + suf) == rf or os.path.realpath(os.path.join(base, "__init__" + suf)) == rf for suf in _ALL_SUFFIXES):
        return True
    parent = os.path.realpath(os.path.join(sp, *parts[:-1])) if len(parts) > 1 else sp
    return os.path.dirname(rf) == parent and os.path.basename(rf).split(".", 1)[0] == parts[-1]


def pytest_sessionfinish(session, exitstatus):
    root = _root(session.config)
    probe_dir = os.path.realpath(os.path.dirname(__file__))
    pypath_dirs = []
    for p in os.environ.get("PYTHONPATH", "").split(os.pathsep):
        if not p:
            continue
        rp = os.path.realpath(p if os.path.isabs(p) else os.path.join(root, p))
        if rp != probe_dir and not _in_dir(rp, root) and not os.path.isfile(rp) and rp not in pypath_dirs:
            pypath_dirs.append(rp)
    sys_path_real = [os.path.realpath(p or root) for p in sys.path]
    repo_sys_dirs = []
    for rp in sys_path_real:
        if _in_dir(rp, root) and rp not in repo_sys_dirs:
            rel_d = "" if rp == root else _rel(rp, root)
            if not any(part in _SKIP_DIRS for part in rel_d.split("/") if part):
                repo_sys_dirs.append(rp)
    conftests, loaded, external, shadow, ext_shadow = {}, {}, {}, {}, {}
    for plugin in session.config.pluginmanager.get_plugins():
        f = getattr(plugin, "__file__", None)
        if f and os.path.basename(f) == "conftest.py":
            rf = os.path.realpath(f)
            if _in_dir(rf, root):
                conftests[_rel(rf, root)] = _sha(rf)
            else:
                external[rf] = _sha(rf)
    for mod_name, mod in list(sys.modules.items()):
        f = getattr(mod, "__file__", None)
        if not f:
            continue
        rf = os.path.realpath(f)
        if _in_dir(rf, probe_dir):
            continue
        in_root = _in_dir(rf, root)
        in_pypath = (not in_root) and any(_in_dir(rf, d) for d in pypath_dirs)
        if in_root:
            rel = _rel(rf, root)
            if any(part in _SKIP_DIRS for part in rel.split("/")):
                continue
            loaded[rel] = _sha(rf)
        elif in_pypath:
            external[rf] = _sha(rf)
        else:
            continue
        if not mod_name or mod_name.startswith("_"):
            continue
        top = mod_name.split(".", 1)[0]
        mod_rel = mod_name.replace(".", os.sep)
        src_idx = next((idx for idx, sp in enumerate(sys_path_real) if _owns_mod(sp, mod_name, rf)), len(sys_path_real))
        for sp in sys_path_real[:src_idx]:
            in_repo_sp = sp in repo_sys_dirs
            in_ext_sp = (not in_repo_sp) and sp in pypath_dirs
            if not (in_repo_sp or in_ext_sp):
                continue
            if in_ext_sp and not os.path.exists(sp):
                ext_shadow[sp] = None
            for stem in dict.fromkeys((top, mod_rel)):
                for suf in _ALL_SUFFIXES:
                    for cand_f in (os.path.join(sp, stem + suf), os.path.join(sp, stem, "__init__" + suf)):
                        if not os.path.exists(cand_f):
                            if in_repo_sp:
                                crel = _rel(cand_f, root)
                                if not any(part in _SKIP_DIRS for part in crel.split("/")):
                                    shadow[crel] = None
                            else:
                                ext_shadow[os.path.realpath(cand_f)] = None
    _write({"kind": "harness", "probe_rev": PROBE_SCHEMA_REV, "conftests": conftests, "loaded": loaded,
            "external": external, "shadow": shadow, "ext_shadow": ext_shadow, "exitstatus": int(exitstatus)})
