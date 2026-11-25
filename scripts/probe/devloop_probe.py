"""dev-loop pytest probe (loaded with `-p devloop_probe`): per-phase outcomes, assertion vs execution errors,
the interpreter/dependency fingerprint, and the config/conftest/ignored-module files that actually ran.

Writes JSON lines to $DEVLOOP_ARTIFACT_DIR/pytest-probe.jsonl. Must stay Python 3.9 compatible.
"""

import hashlib
import json
import os
import sys

_SKIP_DIRS = (".venv", "venv", "site-packages", "node_modules")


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


def pytest_exception_interact(node, call, report):
    import pytest
    exc = call.excinfo
    _write({"kind": "exc", "nodeid": report.nodeid, "when": getattr(report, "when", "collect"),
            "assertion": bool(exc and exc.errisinstance((AssertionError, pytest.fail.Exception)))})


def pytest_sessionfinish(session, exitstatus):
    root = _root(session.config)
    conftests, loaded = {}, {}
    for plugin in session.config.pluginmanager.get_plugins():
        f = getattr(plugin, "__file__", None)
        if f and os.path.basename(f) == "conftest.py":
            conftests[_rel(f, root)] = _sha(f)
    for mod in list(sys.modules.values()):
        f = getattr(mod, "__file__", None)
        if not f or not os.path.realpath(f).startswith(root + os.sep):
            continue
        rel = _rel(f, root)
        if not any(part in _SKIP_DIRS for part in rel.split("/")):
            loaded[rel] = _sha(f)
    _write({"kind": "harness", "conftests": conftests, "loaded": loaded, "exitstatus": int(exitstatus)})
