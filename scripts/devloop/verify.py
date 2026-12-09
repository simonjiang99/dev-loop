"""IO layer for v6 deterministic verification ("thermometer"):
- Stage A ~50ms static pre-check (`run_static_precheck`, monotonic manifest auto-approval)
- Stage B concurrent topological DAG execution (`depends_on`, `reads_only`, `ThreadPoolExecutor`)
- Command canonicalization & deduplication
- Merkle subtree incremental check cache (`covers` + lockfile blob hashing)
- Tier 3 `boundaries` execution with `EX_TEMPFAIL` (75) graceful degradation
- Language-agnostic red/pass/show acceptance & post-verify tree mutation guard
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Iterable

from . import policy, review, state as st, store

DEFAULT_CMD_TIMEOUT_S = 600
EX_TEMPFAIL = 75
_VERIFY_MAX_WORKERS_CAP = 4
_DEP_SYMLINK_DIRS = ("node_modules", ".venv", "venv")
_SCAN_EXTS = policy.PY_EXT | policy.JS_EXT | policy.AUDIT_EXT
_SPIKE_DOC_EXTS = frozenset({".md", ".markdown", ".txt", ".rst", ".adoc"})
_CLEAN_PREFIX_RX = re.compile(
    r"(?:^|(?<=&&\s))rm\s+-[rRfF]+\s+"
    r"(?:dist|build|out|\.next|\.nuxt|coverage|\.cache|\.vite|target)"
    r"(?:\s+(?:dist|build|out|\.next|\.nuxt|coverage|\.cache|\.vite|target))*\s*&&\s*"
)


def _max_verify_workers() -> int:
    return min(_VERIFY_MAX_WORKERS_CAP, max(1, (os.cpu_count() or 2) // 2))


def _is_serial_mode() -> bool:
    return os.environ.get("DEV_LOOP_VERIFY_SERIAL", "").strip() == "1"


# ---------------------------------------------------------------------------
# Cross-module pure helper adapters (use policy.py v6 helpers when present,
# clean stdlib fallbacks when running standalone before branch merge).
# ---------------------------------------------------------------------------

def _norm_globs(items: Iterable[str] | None) -> set[str]:
    return {policy.norm_path(x) for x in (items or ()) if str(x).strip()}


def _is_monotonic_manifest_change(
    base_manifest: dict[str, Any],
    cand_manifest: dict[str, Any],
) -> tuple[bool, list[str]]:
    fn = getattr(policy, "is_monotonic_manifest_change", None)
    if callable(fn):
        return fn(base_manifest, cand_manifest)

    reasons: list[str] = []
    cand_gates = {str(g.get("name") or "").strip(): g for g in (cand_manifest.get("gate") or []) if isinstance(g, dict)}
    for bg in base_manifest.get("gate") or []:
        name = str(bg.get("name") or "").strip()
        cg = cand_gates.get(name)
        if cg is None or str(cg.get("cmd") or "").strip() != str(bg.get("cmd") or "").strip():
            reasons.append(f"gate_removed_or_changed:{name}")
            continue
        b_cov = _norm_globs(bg.get("covers"))
        c_cov = _norm_globs(cg.get("covers"))
        if not b_cov and c_cov:
            reasons.append(f"gate_covers_narrowed:{name}")
        elif b_cov and c_cov and not (b_cov <= c_cov):
            reasons.append(f"gate_covers_narrowed:{name}")

    cand_verify = {str(v.get("name") or "").strip(): v for v in (cand_manifest.get("verify") or []) if isinstance(v, dict)}
    for bv in base_manifest.get("verify") or []:
        name = str(bv.get("name") or "").strip()
        cv = cand_verify.get(name)
        if cv is None or str(cv.get("cmd") or "").strip() != str(bv.get("cmd") or "").strip():
            reasons.append(f"verify_removed_or_changed:{name}")
            continue
        if not (_norm_globs(bv.get("covers")) <= _norm_globs(cv.get("covers"))):
            reasons.append(f"verify_covers_narrowed:{name}")
        if not (set(bv.get("artifacts") or []) <= set(cv.get("artifacts") or [])):
            reasons.append(f"verify_artifacts_removed:{name}")

    base_protect = _norm_globs(base_manifest.get("protect"))
    cand_protect = _norm_globs(cand_manifest.get("protect"))
    if missing_prot := sorted(base_protect - cand_protect):
        reasons.append(f"protect_removed:{','.join(missing_prot)}")

    cand_bounds = {str(b.get("name") or "").strip(): b for b in (cand_manifest.get("boundaries") or []) if isinstance(b, dict)}
    for bb in base_manifest.get("boundaries") or []:
        name = str(bb.get("name") or "").strip()
        cb = cand_bounds.get(name)
        if cb is None or str(cb.get("cmd") or "").strip() != str(bb.get("cmd") or "").strip():
            reasons.append(f"boundary_removed_or_changed:{name}")
            continue
        if not (_norm_globs(bb.get("covers")) <= _norm_globs(cb.get("covers"))):
            reasons.append(f"boundary_covers_narrowed:{name}")
        if bb.get("on_env_unavailable") == "fail" and cb.get("on_env_unavailable", "warn_unverified") != "fail":
            reasons.append(f"boundary_weakened:{name}")

    base_allow_pairs = {
        (str(a.get("rule") or ""), policy.norm_path(p))
        for a in ((base_manifest.get("suppressions") or {}).get("allow") or [])
        if isinstance(a, dict)
        for p in (a.get("paths") or [])
    }
    for a in ((cand_manifest.get("suppressions") or {}).get("allow") or []):
        if not isinstance(a, dict):
            continue
        rule = str(a.get("rule") or "")
        for p in (a.get("paths") or []):
            pair = (rule, policy.norm_path(p))
            if pair not in base_allow_pairs:
                reasons.append(f"suppression_allow_expanded:{pair[0]}:{pair[1]}")

    if cand_manifest.get("pytest") != base_manifest.get("pytest"):
        reasons.append("pytest_runner_changed")

    base_ex = _norm_globs(base_manifest.get("examiner_configs"))
    cand_ex = _norm_globs(cand_manifest.get("examiner_configs"))
    if missing_ex := sorted(base_ex - cand_ex):
        reasons.append(f"examiner_configs_removed:{','.join(missing_ex)}")

    return len(reasons) == 0, reasons


def _canonicalize_cmd(cmd: str) -> str:
    fn = getattr(policy, "canonicalize_cmd", None)
    if callable(fn):
        return str(fn(cmd))
    s = re.sub(r"\s+", " ", str(cmd or "").strip())
    while True:
        nxt = _CLEAN_PREFIX_RX.sub("", s)
        if nxt == s:
            break
        s = nxt.strip()
    return s


def _plan_verify_waves(items: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    fn = getattr(policy, "plan_verify_waves", None)
    if callable(fn):
        return list(fn(items))
    if not items:
        return []
    by_name: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for item in items:
        name = str(item.get("name") or "").strip()
        if not name:
            raise ValueError("verify DAG item missing name")
        if name in by_name:
            raise ValueError(f"duplicate verify DAG item name {name!r}")
        by_name[name] = item
        order.append(name)

    in_deg: dict[str, int] = {n: 0 for n in order}
    dependents: dict[str, list[str]] = {n: [] for n in order}
    for name in order:
        deps = list(dict.fromkeys(str(d).strip() for d in (by_name[name].get("depends_on") or []) if str(d).strip()))
        for dep in deps:
            if dep not in by_name:
                raise ValueError(f"verify DAG item {name!r} depends on unknown rule {dep!r}")
            if dep == name:
                raise ValueError(f"verify DAG cycle detected on {name!r}")
            in_deg[name] += 1
            dependents[dep].append(name)

    remaining = list(order)
    waves: list[list[dict[str, Any]]] = []
    while remaining:
        ready = [n for n in remaining if in_deg[n] == 0]
        if not ready:
            raise ValueError(f"cyclic depends_on in verify DAG: {', '.join(remaining)}")
        waves.append([by_name[n] for n in ready])
        ready_set = set(ready)
        for n in ready:
            for nxt in dependents[n]:
                in_deg[nxt] -= 1
        remaining = [n for n in remaining if n not in ready_set]
    return waves


def _select_boundary_rules(
    boundary_rules: Iterable[dict[str, Any]],
    changed_files: Iterable[str],
) -> list[dict[str, Any]]:
    raw_list = list(boundary_rules)
    by_name = {str(b.get("name") or "").strip(): b for b in raw_list if isinstance(b, dict)}
    fn = getattr(policy, "select_boundary_rules", None)
    if callable(fn):
        selected = list(fn(raw_list, changed_files))
        merged: list[dict[str, Any]] = []
        for item in selected:
            row = dict(by_name.get(str(item.get("name") or "").strip()) or {})
            row.update(item)
            merged.append(row)
        return merged
    files = list(changed_files)
    out: list[dict[str, Any]] = []
    for b in raw_list:
        norm_covers = list(dict.fromkeys(policy.norm_path(c) for c in (b.get("covers") or []) if str(c).strip()))
        if matched := policy.match_globs(files, norm_covers):
            row = dict(b)
            row["covers"] = norm_covers
            row["matched"] = matched
            out.append(row)
    return out


def _compute_effective_profile_compat(
    requested: str,
    *,
    user_requested_strict: bool,
    status_entries: Iterable[tuple[str, str]],
    manifest_protect: Iterable[str],
    sensitive_globs: Iterable[str],
    extra_config_globs: Iterable[str] = (),
) -> tuple[str, list[str]]:
    req_low = str(requested or "standard").strip().lower()
    if "spike" in getattr(st, "PROFILE_ALIASES", {}) or req_low not in ("spike", "plan"):
        return st.compute_effective_profile(
            requested,
            user_requested_strict=user_requested_strict,
            status_entries=status_entries,
            manifest_protect=manifest_protect,
            sensitive_globs=sensitive_globs,
            extra_config_globs=extra_config_globs,
        )
    entries = [(code.strip().upper()[:1], policy.norm_path(p)) for code, p in status_entries if p]
    changed_files = [p for _, p in entries]
    reasons: list[str] = []
    if user_requested_strict:
        reasons.append("user_requested_strict")
        return "strict", reasons
    protect_hits = policy.check_protect_hits(changed_files, manifest_protect)
    if protect_hits:
        reasons.append(f"protect_floor:{','.join(protect_hits[:3])}")
        return "strict", reasons
    sens_hits = policy.match_globs(changed_files, sensitive_globs)
    if sens_hits:
        reasons.append(f"sensitive_floor:{','.join(sens_hits[:3])}")
        return "strict", reasons
    config_globs = list(policy.HARNESS_CONFIG_GLOBS) + list(extra_config_globs) + [".devloop/manifest.json"]
    for _, path in entries:
        if policy.match_globs([path], config_globs):
            reasons.append(f"spike_ineligible_config:{path}")
            return "standard", reasons
        name = path.rsplit("/", 1)[-1]
        ext = "." + name.rsplit(".", 1)[-1].lower() if "." in name else ""
        if ext not in _SPIKE_DOC_EXTS:
            reasons.append(f"spike_ineligible_code:{path}")
            return "standard", reasons
    return "spike", reasons


def _check_acceptance_floor_compat(slice_state: dict[str, Any], *, has_base_gates: bool) -> str | None:
    if slice_state.get("effective_profile") == "spike" and "spike" not in getattr(st, "PROFILE_ALIASES", {}):
        return None
    return st.check_acceptance_floor(slice_state, has_base_gates=has_base_gates)


# ---------------------------------------------------------------------------
# Subprocess execution & red-at-base overlay
# ---------------------------------------------------------------------------

def _run_shell(
    cmd: str,
    cwd: Path,
    *,
    timeout_s: int = DEFAULT_CMD_TIMEOUT_S,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Execute a shell command redirecting stdout/stderr to temp files (prevents grandchild pipe hangs)."""
    merged_env = {**os.environ, **env} if env else None
    t0 = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="devloop5-cmd-") as tmp:
        out_path = Path(tmp) / "stdout.txt"
        err_path = Path(tmp) / "stderr.txt"
        with out_path.open("wb") as fo, err_path.open("wb") as fe:
            proc = subprocess.Popen(
                cmd,
                shell=True,
                cwd=str(cwd),
                env=merged_env,
                stdin=subprocess.DEVNULL,
                stdout=fo,
                stderr=fe,
                start_new_session=True,
            )
        timed_out = False
        try:
            rc = proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                pgid = os.getpgid(proc.pid)
                os.killpg(pgid, signal.SIGTERM)
            except OSError:
                pgid = None
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    break
                time.sleep(0.1)
            if proc.poll() is None and pgid is not None:
                try:
                    os.killpg(pgid, signal.SIGKILL)
                except OSError:
                    pass
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
            rc = -9
        stdout = out_path.read_text(encoding="utf-8", errors="replace") if out_path.is_file() else ""
        stderr = err_path.read_text(encoding="utf-8", errors="replace") if err_path.is_file() else ""
    elapsed = round(time.monotonic() - t0, 3)
    return {
        "rc": rc,
        "timed_out": timed_out,
        "elapsed_s": elapsed,
        "stdout": stdout,
        "stderr": stderr,
    }


def compute_red_test_overlay(
    repo: Path,
    candidate_tree: str,
    entries: list[tuple[str, str]],
) -> tuple[list[str], str]:
    """Select ONLY newly added or modified test files for `red:` baseline overlay + content fingerprint."""
    test_files = sorted({
        policy.norm_path(p)
        for code, p in entries
        if code in ("A", "M") and policy._TEST_PATH_RX.search(policy.norm_path(p))
    })
    h = hashlib.sha256()
    for rel in test_files:
        blob = store.read_git_blob(repo, candidate_tree, rel) or ""
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        h.update(blob.encode("utf-8", errors="replace"))
        h.update(b"\0")
    return test_files, h.hexdigest()[:16]


def run_red_baseline_check(
    repo: Path,
    base_sha: str,
    red_items: list[dict[str, Any]],
    candidate_tree: str,
) -> tuple[bool, list[dict[str, Any]], str]:
    """Verify each `red:` command exits non-zero (excluding 126/127) on `base_sha` overlaid with changed tests ONLY."""
    if not red_items:
        return True, [], ""
    entries = store.diff_name_status(repo, base_sha, candidate_tree)
    test_files, test_fp = compute_red_test_overlay(repo, candidate_tree, entries)
    base_tree = store.git_out(repo, "rev-parse", f"{base_sha}^{{tree}}")
    tmp_dir = Path(tempfile.mkdtemp(prefix="devloop5-red-"))
    wt_dir = tmp_dir / "base"
    results: list[dict[str, Any]] = []
    all_red = True
    try:
        store.create_snapshot_worktree(repo, base_tree, wt_dir, label="devloop5-red-base")
        for dep in _DEP_SYMLINK_DIRS:
            src_dep = repo / dep
            dst_dep = wt_dir / dep
            if src_dep.is_dir() and not dst_dep.exists():
                try:
                    dst_dep.symlink_to(src_dep)
                except OSError:
                    pass
        for rel in test_files:
            src = repo / rel
            if src.is_file():
                dst = wt_dir / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
        for item in red_items:
            res = _run_shell(item["cmd"], wt_dir)
            is_red = (not res["timed_out"]) and res["rc"] != 0 and res["rc"] not in (126, 127)
            if not is_red:
                all_red = False
            results.append({
                "id": item["id"],
                "cmd": item["cmd"],
                "rc": res["rc"],
                "timed_out": res["timed_out"],
                "elapsed_s": res["elapsed_s"],
                "red_ok": is_red,
                "overlaid_tests": test_files,
                "output_tail": (res["stderr"] or res["stdout"])[-600:],
            })
    finally:
        store.remove_snapshot_worktree(repo, wt_dir)
        shutil.rmtree(tmp_dir, ignore_errors=True)
    return all_red, results, test_fp


def _collect_suppression_inputs(
    repo: Path,
    base_sha: str,
    candidate_tree: str,
    entries: list[tuple[str, str]],
    rename_map: dict[str, str],
) -> dict[str, tuple[str, str, set[int], set[int]]]:
    hunks = store.diff_hunks(repo, base_sha, candidate_tree)
    out: dict[str, tuple[str, str, set[int], set[int]]] = {}
    seen: set[str] = set()
    for code, rel in entries:
        if code in ("D", "R") or rel in seen:
            continue
        seen.add(rel)
        name = rel.rsplit("/", 1)[-1]
        ext = "." + name.rsplit(".", 1)[-1].lower() if "." in name else ""
        if ext not in _SCAN_EXTS:
            continue
        base_rel = rename_map.get(rel, rel)
        base_txt = store.read_git_blob(repo, base_sha, base_rel) or ""
        cand_txt = store.read_git_blob(repo, candidate_tree, rel) or ""
        rem_lns, add_lns = hunks.get(rel, (set(), set()))
        out[rel] = (base_txt, cand_txt, rem_lns, add_lns)
    return out


def _safe_rule_dir_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("_")[:60] or "rule"


# ---------------------------------------------------------------------------
# Stage A: 50ms Static Pre-check (reusable by both `run_verify` and `loop.py ship`)
# ---------------------------------------------------------------------------

def run_static_precheck(
    repo: Path,
    slice_state: dict[str, Any],
    *,
    sensitive_globs: Iterable[str] = (),
    candidate_tree: str | None = None,
    head_sha: str | None = None,
    base_manifest: dict[str, Any] | None = None,
    manifest_hash: str | None = None,
) -> dict[str, Any]:
    """Run Stage A (~50ms) static checks before launching slow Stage B commands or speculative review.

    Checks: profile escalation, `protect` (with monotonic `.devloop/manifest.json` auto-approval),
    examiner changes disclosure, unauthorized suppressions, and profile acceptance floor.
    """
    base_sha = str(slice_state["base_sha"])
    if candidate_tree is None or head_sha is None:
        head_sha, candidate_tree = store.compute_candidate_tree(repo)
    if base_manifest is None or manifest_hash is None:
        base_manifest, manifest_hash = store.read_base_manifest(repo, base_sha)

    entries, rename_map = store.diff_name_status_with_renames(repo, base_sha, candidate_tree)
    changed_files = sorted({p for _, p in entries})
    contract = slice_state.get("contract") or {}
    eff_profile, prof_reasons = _compute_effective_profile_compat(
        contract.get("requested_profile", "standard"),
        user_requested_strict=bool(contract.get("user_requested_strict")),
        status_entries=entries,
        manifest_protect=base_manifest.get("protect") or [],
        sensitive_globs=sensitive_globs,
        extra_config_globs=base_manifest.get("examiner_configs") or [],
    )
    slice_state["effective_profile"] = eff_profile
    if prof_reasons:
        slice_state["profile_reasons"] = prof_reasons

    protect_hits = policy.check_protect_hits(changed_files, base_manifest.get("protect") or [])
    monotonic_manifest_auto_approved = False
    monotonic_manifest_reasons: list[str] = []
    if ".devloop/manifest.json" in protect_hits and not st.has_approval(slice_state, "protect", ".devloop/manifest.json"):
        cand_raw = store.read_git_blob(repo, candidate_tree, ".devloop/manifest.json")
        if cand_raw is None:
            monotonic_manifest_reasons = ["manifest_deleted"]
        else:
            cand_manifest, cand_errs = store.parse_manifest_text(cand_raw)
            if cand_manifest is None or cand_errs:
                monotonic_manifest_reasons = cand_errs or ["invalid_candidate_manifest"]
            else:
                is_mono, mono_reasons = _is_monotonic_manifest_change(base_manifest, cand_manifest)
                if is_mono:
                    monotonic_manifest_auto_approved = True
                    protect_hits = [p for p in protect_hits if p != ".devloop/manifest.json"]
                else:
                    monotonic_manifest_reasons = mono_reasons

    unapproved_protect = [p for p in protect_hits if not st.has_approval(slice_state, "protect", p)]

    gate_cmds = [g["cmd"] for g in (base_manifest.get("gate") or [])]
    repo_files = store.list_tree_files(repo, base_sha)
    examiner_changes = policy.classify_examiner_changes(
        entries,
        gate_cmds,
        repo_files,
        extra_config_globs=base_manifest.get("examiner_configs") or [],
    )

    supp_inputs = _collect_suppression_inputs(repo, base_sha, candidate_tree, entries, rename_map)
    raw_supp_hits, supp_audits = policy.net_unauthorized_suppressions(
        supp_inputs,
        list((base_manifest.get("suppressions") or {}).get("allow") or []),
    )
    supp_hits = [
        h for h in raw_supp_hits
        if not st.has_approval(slice_state, "suppression", f"{h['file']}:{h['token']}")
    ]

    if unapproved_protect:
        record = {
            "tree_sha": candidate_tree,
            "head_sha": head_sha,
            "manifest_hash": manifest_hash,
            "passed": False,
            "failed_stage": "static_protect",
            "changed_files": changed_files,
            "protect_hits": protect_hits,
            "monotonic_manifest_auto_approved": monotonic_manifest_auto_approved,
            "suppressions": supp_hits,
            "suppression_audits": supp_audits,
            "examiner_changes": examiner_changes,
            "results": [],
            "specimens": [],
            "boundary_warnings": [],
        }
        slice_state["verify"] = record
        slice_state["phase"] = "PAUSED_FOR_DECISION"
        slice_state["pause_reason"] = "PROTECT_APPROVAL_REQUIRED"
        pause_detail: dict[str, Any] = {"paths": unapproved_protect}
        if monotonic_manifest_reasons:
            pause_detail["monotonic_manifest_reasons"] = monotonic_manifest_reasons
        slice_state["pause_detail"] = pause_detail
        halt_out: dict[str, Any] = {
            "ok": False,
            "status": "PAUSED_FOR_DECISION",
            "reason": "PROTECT_APPROVAL_REQUIRED",
            "paths": unapproved_protect,
            "cached": False,
            "tree_sha": candidate_tree,
            "head_sha": head_sha,
            "manifest_hash": manifest_hash,
            "effective_profile": eff_profile,
            "changed_files": changed_files,
            "verify": record,
        }
        if monotonic_manifest_reasons:
            halt_out["monotonic_manifest_reasons"] = monotonic_manifest_reasons
        return halt_out

    if supp_hits:
        record = {
            "tree_sha": candidate_tree,
            "head_sha": head_sha,
            "manifest_hash": manifest_hash,
            "passed": False,
            "failed_stage": "static_suppressions",
            "changed_files": changed_files,
            "protect_hits": protect_hits,
            "monotonic_manifest_auto_approved": monotonic_manifest_auto_approved,
            "suppressions": supp_hits,
            "suppression_audits": supp_audits,
            "examiner_changes": examiner_changes,
            "results": [],
            "specimens": [],
            "boundary_warnings": [],
        }
        slice_state["verify"] = record
        slice_state["phase"] = "INIT"
        first = supp_hits[0]
        return {
            "ok": False,
            "status": "FAIL",
            "reason": "UNAUTHORIZED_SUPPRESSIONS",
            "suppressions": supp_hits,
            "waiver_hint": f"Remove the marker, or if strictly legitimate (e.g. platform skipif), obtain human approval via `approve --kind suppression --target \"{first['file']}:{first['token']}\" --user-said \"...\"`.",
            "cached": False,
            "tree_sha": candidate_tree,
            "head_sha": head_sha,
            "manifest_hash": manifest_hash,
            "effective_profile": eff_profile,
            "changed_files": changed_files,
            "verify": record,
        }

    if acc_err := _check_acceptance_floor_compat(slice_state, has_base_gates=bool(base_manifest.get("gate"))):
        record = {
            "tree_sha": candidate_tree,
            "head_sha": head_sha,
            "manifest_hash": manifest_hash,
            "passed": False,
            "failed_stage": "acceptance_floor",
            "changed_files": changed_files,
            "protect_hits": protect_hits,
            "monotonic_manifest_auto_approved": monotonic_manifest_auto_approved,
            "suppressions": [],
            "suppression_audits": supp_audits,
            "examiner_changes": examiner_changes,
            "results": [],
            "specimens": [],
            "boundary_warnings": [],
        }
        slice_state["verify"] = record
        return {
            "ok": False,
            "status": "FAIL",
            "reason": "ACCEPTANCE_REQUIRED_FOR_PROFILE",
            "error": acc_err,
            "cached": False,
            "tree_sha": candidate_tree,
            "head_sha": head_sha,
            "manifest_hash": manifest_hash,
            "effective_profile": eff_profile,
            "changed_files": changed_files,
            "verify": record,
        }

    return {
        "ok": True,
        "status": "OK",
        "reason": None,
        "tree_sha": candidate_tree,
        "head_sha": head_sha,
        "manifest_hash": manifest_hash,
        "effective_profile": eff_profile,
        "changed_files": changed_files,
        "entries": entries,
        "rename_map": rename_map,
        "base_manifest": base_manifest,
        "protect_hits": protect_hits,
        "monotonic_manifest_auto_approved": monotonic_manifest_auto_approved,
        "suppression_audits": supp_audits,
        "examiner_changes": examiner_changes,
    }


# ---------------------------------------------------------------------------
# Stage B helpers: Merkle check cache, artifact restore/persist, dedupe & eval
# ---------------------------------------------------------------------------

def _compute_check_cache_key(
    cmd: str,
    covers_hash: str,
    manifest_hash: str,
    expected_artifacts: list[str],
) -> str:
    payload = json.dumps(
        {
            "v": 1,
            "cmd": str(cmd).strip(),
            "covers_hash": covers_hash,
            "manifest_hash": manifest_hash,
            "artifacts": sorted(expected_artifacts),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _has_exclusive_io_context(task: dict[str, Any]) -> bool:
    if task.get("expected_artifacts"):
        return True
    if "DEVLOOP_ARTIFACT_DIR" in str(task.get("cmd") or ""):
        return True
    if task.get("vcr_fixture"):
        return True
    return False


def _restore_cached_artifacts(
    repo: Path,
    cache_key: str,
    artifact_dir: Path | None,
    expected_artifacts: list[str],
) -> bool:
    if not expected_artifacts:
        return True
    if artifact_dir is None:
        return False
    cache_art_dir = store.check_cache_artifacts_dir(repo, cache_key)
    for rel in expected_artifacts:
        src = cache_art_dir / rel
        dst = artifact_dir / rel
        if src.is_file() and src.stat().st_size > 0:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        if not dst.is_file() or dst.stat().st_size == 0:
            return False
    return True


def _persist_cached_artifacts(
    repo: Path,
    cache_key: str,
    artifact_dir: Path | None,
    expected_artifacts: list[str],
) -> None:
    if not expected_artifacts or artifact_dir is None:
        return
    cache_art_dir = store.check_cache_artifacts_dir(repo, cache_key)
    for rel in expected_artifacts:
        src = artifact_dir / rel
        if not src.is_file() or src.stat().st_size == 0:
            continue
        dst = cache_art_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)


def _evaluate_task_result(
    task: dict[str, Any],
    res: dict[str, Any],
    *,
    deduped_from: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    kind = str(task["kind"])
    name = str(task["name"])
    cmd = str(task["cmd"])
    rc = int(res["rc"])
    timed_out = bool(res["timed_out"])
    elapsed_s = 0.0 if deduped_from is not None else float(res["elapsed_s"])
    stdout = str(res.get("stdout") or "")
    stderr = str(res.get("stderr") or "")
    tail = (stderr or stdout)[-800:]

    warning: dict[str, Any] | None = None
    status: str | None = None
    art_err = ""

    if kind == "boundary":
        on_unavail = str(task.get("on_env_unavailable") or "warn_unverified")
        if (not timed_out) and rc == 0:
            ok = True
            status = "passed"
        elif (not timed_out) and rc == EX_TEMPFAIL and on_unavail == "warn_unverified":
            ok = True
            status = "env_unavailable"
            warning = {
                "name": name,
                "cmd": cmd,
                "mode": str(task.get("boundary_mode") or "read_only_live"),
                "rc": EX_TEMPFAIL,
                "status": "env_unavailable",
                "detail": tail.strip() or "boundary environment unavailable (EX_TEMPFAIL / exit 75)",
            }
        else:
            ok = False
            status = "failed"
    else:
        ok = (not timed_out) and rc == 0
        artifact_dir: Path | None = task.get("artifact_dir")
        expected_artifacts: list[str] = list(task.get("expected_artifacts") or [])
        if ok and artifact_dir is not None and expected_artifacts:
            missing = [
                rel for rel in expected_artifacts
                if not (artifact_dir / rel).is_file() or (artifact_dir / rel).stat().st_size == 0
            ]
            if missing:
                ok = False
                art_err = f"missing or empty verify artifact(s): {', '.join(missing)}"

    entry: dict[str, Any] = {
        "kind": kind,
        "name": name,
        "cmd": cmd,
        "rc": rc,
        "timed_out": timed_out,
        "elapsed_s": elapsed_s,
        "ok": ok,
        "output_tail": (art_err or tail)[-800:] if (not ok or status == "env_unavailable") else "",
    }
    if status is not None:
        entry["status"] = status
    if deduped_from is not None:
        entry["deduped_from"] = deduped_from
    return entry, warning


def _run_specimen(repo: Path, spec: dict[str, Any]) -> dict[str, Any]:
    res = _run_shell(str(spec["cmd"]), repo)
    combined = (res["stdout"] + ("\n" + res["stderr"] if res["stderr"].strip() else "")).strip()
    clipped, was_clipped = review.clip_specimen(combined)
    return {
        "id": spec["id"],
        "cmd": spec["cmd"],
        "rc": res["rc"],
        "timed_out": res["timed_out"],
        "elapsed_s": res["elapsed_s"],
        "truncated": was_clipped,
        "output": clipped,
    }


def _build_stage_b_tasks(
    repo: Path,
    slice_state: dict[str, Any],
    base_manifest: dict[str, Any],
    changed_files: list[str],
    eff_profile: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], set[str]]:
    """Build deterministic Stage B check tasks, specimen tasks, and all known manifest rule names."""
    all_manifest_names: set[str] = set()
    for section in ("gate", "verify", "boundaries"):
        for item in base_manifest.get(section) or []:
            if isinstance(item, dict) and item.get("name"):
                all_manifest_names.add(str(item["name"]).strip())

    check_tasks: list[dict[str, Any]] = []
    specimen_tasks: list[dict[str, Any]] = []
    used_dag_names: set[str] = set()

    # 1. Base manifest gates (skipped on `spike` doc/plan slices; explicit --accept still runs).
    if eff_profile != "spike":
        for g in base_manifest.get("gate") or []:
            gname = str(g["name"]).strip()
            used_dag_names.add(gname)
            check_tasks.append({
                "order_idx": len(check_tasks),
                "dag_name": gname,
                "kind": "gate",
                "name": gname,
                "cmd": str(g["cmd"]),
                "canon_cmd": _canonicalize_cmd(str(g["cmd"])),
                "covers": list(g.get("covers") or []),
                "depends_on": list(g.get("depends_on") or []),
                "reads_only": bool(g.get("reads_only", True)),
                "timeout_s": int(g.get("timeout_s") or DEFAULT_CMD_TIMEOUT_S),
                "extra_env": None,
                "artifact_dir": None,
                "expected_artifacts": [],
                "vcr_fixture": "",
            })

    # 2. Activated verify rules (preserve v6 fields even if v5 select_verify_rules omits them).
    raw_verify_by_name = {
        str(v["name"]).strip(): v
        for v in (base_manifest.get("verify") or [])
        if isinstance(v, dict) and v.get("name")
    }
    activated = policy.select_verify_rules(base_manifest.get("verify") or [], changed_files)
    art_root = store.slice_artifacts_dir(repo, str(slice_state["slice_id"])) / "verify_artifacts"
    for v in activated:
        vname = str(v["name"]).strip()
        raw_v = raw_verify_by_name.get(vname, {})
        rule_art_dir = art_root / _safe_rule_dir_name(vname)
        rule_art_dir.mkdir(parents=True, exist_ok=True)
        used_dag_names.add(vname)
        check_tasks.append({
            "order_idx": len(check_tasks),
            "dag_name": vname,
            "kind": "verify",
            "name": vname,
            "cmd": str(v["cmd"]),
            "canon_cmd": _canonicalize_cmd(str(v["cmd"])),
            "covers": list(v.get("covers") or []),
            "depends_on": list(v.get("depends_on", raw_v.get("depends_on") or [])),
            "reads_only": bool(v.get("reads_only", raw_v.get("reads_only", True))),
            "timeout_s": int(v.get("timeout_s") or raw_v.get("timeout_s") or DEFAULT_CMD_TIMEOUT_S),
            "extra_env": {"DEVLOOP_ARTIFACT_DIR": str(rule_art_dir)},
            "artifact_dir": rule_art_dir,
            "expected_artifacts": list(v.get("artifacts") or []),
            "vcr_fixture": "",
        })

    # 3. Activated Tier 3 boundary rules.
    activated_bounds = _select_boundary_rules(base_manifest.get("boundaries") or [], changed_files)
    for b in activated_bounds:
        bname = str(b["name"]).strip()
        vcr_fixture = str(b.get("vcr_fixture") or "").strip()
        b_env = {"DEVLOOP_VCR_FIXTURE": str(repo / vcr_fixture)} if vcr_fixture else None
        used_dag_names.add(bname)
        check_tasks.append({
            "order_idx": len(check_tasks),
            "dag_name": bname,
            "kind": "boundary",
            "name": bname,
            "cmd": str(b["cmd"]),
            "canon_cmd": _canonicalize_cmd(str(b["cmd"])),
            "covers": list(b.get("covers") or []),
            "depends_on": list(b.get("depends_on") or []),
            "reads_only": bool(b.get("reads_only", True)),
            "timeout_s": int(b.get("timeout_s") or DEFAULT_CMD_TIMEOUT_S),
            "extra_env": b_env,
            "artifact_dir": None,
            "expected_artifacts": [],
            "on_env_unavailable": str(b.get("on_env_unavailable") or "warn_unverified"),
            "boundary_mode": str(b.get("mode") or "read_only_live"),
            "vcr_fixture": vcr_fixture,
        })

    # 4. Slice acceptance items (`show:` -> specimens, `pass:`/`red:` -> checks).
    contract = slice_state.get("contract") or {}
    for acc in list(contract.get("acceptance") or []):
        kind = str(acc["kind"])
        if kind == "show":
            specimen_tasks.append({
                "order_idx": len(specimen_tasks),
                "id": acc["id"],
                "cmd": acc["cmd"],
            })
        else:
            aid = str(acc["id"])
            dag_name = aid if aid not in used_dag_names else f"accept:{aid}"
            used_dag_names.add(dag_name)
            check_tasks.append({
                "order_idx": len(check_tasks),
                "dag_name": dag_name,
                "kind": kind,
                "name": aid,
                "cmd": str(acc["cmd"]),
                "canon_cmd": _canonicalize_cmd(str(acc["cmd"])),
                "covers": [],
                "depends_on": [],
                "reads_only": True,
                "timeout_s": DEFAULT_CMD_TIMEOUT_S,
                "extra_env": None,
                "artifact_dir": None,
                "expected_artifacts": [],
                "vcr_fixture": "",
            })

    return check_tasks, specimen_tasks, all_manifest_names


def _plan_task_waves(
    check_tasks: list[dict[str, Any]],
    all_manifest_names: set[str],
) -> list[list[dict[str, Any]]]:
    if not check_tasks:
        return []
    task_by_dag_name = {t["dag_name"]: t for t in check_tasks}
    scheduled_names = set(task_by_dag_name)
    dag_nodes: list[dict[str, Any]] = []
    for t in check_tasks:
        eff_deps = [
            d for d in (t.get("depends_on") or [])
            if d in scheduled_names or d not in all_manifest_names
        ]
        dag_nodes.append({"name": t["dag_name"], "depends_on": eff_deps, "reads_only": t["reads_only"]})
    raw_waves = _plan_verify_waves(dag_nodes)
    return [[task_by_dag_name[str(node["name"])] for node in wave] for wave in raw_waves]


# ---------------------------------------------------------------------------
# Main verify entrypoint
# ---------------------------------------------------------------------------

def run_verify(
    repo: Path,
    slice_state: dict[str, Any],
    *,
    sensitive_globs: Iterable[str] = (),
    force: bool = False,
) -> dict[str, Any]:
    """Run 50ms static pre-check -> cache check -> concurrent Stage B DAG + Merkle cache + boundaries."""
    base_sha = str(slice_state["base_sha"])
    head_sha, candidate_tree = store.compute_candidate_tree(repo)
    base_manifest, manifest_hash = store.read_base_manifest(repo, base_sha)

    prev = slice_state.get("verify")
    if (
        not force
        and isinstance(prev, dict)
        and prev.get("passed") is True
        and prev.get("tree_sha") == candidate_tree
        and prev.get("manifest_hash") == manifest_hash
    ):
        return {
            "status": "OK",
            "cached": True,
            "tree_sha": candidate_tree,
            "manifest_hash": manifest_hash,
            "effective_profile": slice_state["effective_profile"],
            "verify": prev,
        }

    # Stage A: ~50ms static pre-check BEFORE any slow commands.
    pre = run_static_precheck(
        repo,
        slice_state,
        sensitive_globs=sensitive_globs,
        candidate_tree=candidate_tree,
        head_sha=head_sha,
        base_manifest=base_manifest,
        manifest_hash=manifest_hash,
    )
    if pre["status"] != "OK":
        return {k: v for k, v in pre.items() if k != "ok"}

    entries = pre["entries"]
    changed_files = pre["changed_files"]
    eff_profile = pre["effective_profile"]
    protect_hits = pre["protect_hits"]
    supp_audits = pre["suppression_audits"]
    examiner_changes = pre["examiner_changes"]
    monotonic_auto = bool(pre["monotonic_manifest_auto_approved"])
    contract = slice_state.get("contract") or {}

    # Check red-at-base for any `red:` acceptance items, re-verifying whenever test overlay changes.
    acc_items = list(contract.get("acceptance") or [])
    red_items = [a for a in acc_items if a.get("kind") == "red"]
    if red_items:
        _, cur_test_fp = compute_red_test_overlay(repo, candidate_tree, entries)
        if not slice_state.get("red_baseline") or slice_state.get("red_baseline_fingerprint") != cur_test_fp:
            red_ok, red_results, test_fp = run_red_baseline_check(repo, base_sha, red_items, candidate_tree)
            if not red_ok:
                record = {
                    "tree_sha": candidate_tree,
                    "head_sha": head_sha,
                    "manifest_hash": manifest_hash,
                    "passed": False,
                    "failed_stage": "red_baseline",
                    "changed_files": changed_files,
                    "protect_hits": protect_hits,
                    "monotonic_manifest_auto_approved": monotonic_auto,
                    "suppressions": [],
                    "suppression_audits": supp_audits,
                    "examiner_changes": examiner_changes,
                    "results": [],
                    "specimens": [],
                    "boundary_warnings": [],
                }
                slice_state["verify"] = record
                return {
                    "status": "FAIL",
                    "reason": "ACCEPTANCE_NOT_RED_AT_BASE",
                    "red_baseline": red_results,
                    "cached": False,
                    "effective_profile": eff_profile,
                    "verify": record,
                }
            slice_state["red_baseline"] = red_results
            slice_state["red_baseline_fingerprint"] = test_fp

    # Stage B: Plan topological waves and execute with Merkle cache, command dedupe, and concurrency.
    check_tasks, specimen_tasks, all_manifest_names = _build_stage_b_tasks(
        repo, slice_state, base_manifest, changed_files, eff_profile
    )
    try:
        waves = _plan_task_waves(check_tasks, all_manifest_names)
    except ValueError as exc:
        record = {
            "tree_sha": candidate_tree,
            "head_sha": head_sha,
            "manifest_hash": manifest_hash,
            "passed": False,
            "failed_stage": "dag_plan",
            "changed_files": changed_files,
            "protect_hits": protect_hits,
            "monotonic_manifest_auto_approved": monotonic_auto,
            "suppressions": [],
            "suppression_audits": supp_audits,
            "examiner_changes": examiner_changes,
            "results": [],
            "specimens": [],
            "boundary_warnings": [],
        }
        slice_state["verify"] = record
        return {
            "status": "FAIL",
            "reason": "INVALID_VERIFY_DAG",
            "failed_stage": "dag_plan",
            "error": str(exc),
            "cached": False,
            "tree_sha": candidate_tree,
            "manifest_hash": manifest_hash,
            "effective_profile": eff_profile,
            "verify": record,
        }

    needs_blobs = any(t["kind"] in ("gate", "verify") and t["covers"] for t in check_tasks)
    tree_blobs = store.list_tree_blobs(repo, candidate_tree) if needs_blobs else None

    results_by_idx: dict[int, dict[str, Any]] = {}
    specimens_by_idx: dict[int, dict[str, Any]] = {}
    boundary_warnings_by_idx: dict[int, dict[str, Any]] = {}
    executed_by_canon: dict[str, tuple[str, dict[str, Any]]] = {}
    pending_cache_saves: list[tuple[str, dict[str, Any], Path | None, list[str]]] = []

    serial_mode = _is_serial_mode()
    max_workers = 1 if serial_mode else _max_verify_workers()

    def _queue_cache_save(task: dict[str, Any], result_entry: dict[str, Any]) -> None:
        if not result_entry.get("ok"):
            return
        cache_key = task.get("_cache_key")
        if not cache_key:
            return
        pending_cache_saves.append((
            str(cache_key),
            {
                "cache_key": str(cache_key),
                "kind": task["kind"],
                "name": task["name"],
                "cmd": task["cmd"],
                "covers": list(task["covers"]),
                "covers_hash": str(task.get("_covers_hash") or ""),
                "manifest_hash": manifest_hash,
                "expected_artifacts": list(task["expected_artifacts"]),
                "rc": 0,
                "ok": True,
            },
            task.get("artifact_dir"),
            list(task["expected_artifacts"]),
        ))

    specimens_dispatched = False
    for wave in waves:
        concurrent_tasks: list[dict[str, Any]] = []
        serial_tasks: list[dict[str, Any]] = []
        wave_dupes: list[tuple[dict[str, Any], str, str]] = []
        wave_canon_owner: dict[str, str] = {}

        for task in wave:
            # 1) Merkle Subtree Incremental Cache lookup (for gate/verify rules declaring `covers`).
            if task["kind"] in ("gate", "verify") and task["covers"]:
                covers_hash = store.compute_covers_hash(
                    repo, candidate_tree, task["covers"], tree_blobs=tree_blobs
                )
                cache_key = _compute_check_cache_key(
                    task["cmd"], covers_hash, manifest_hash, task["expected_artifacts"]
                )
                task["_covers_hash"] = covers_hash
                task["_cache_key"] = cache_key
                if not force:
                    cached_rec = store.load_check_cache(repo, cache_key)
                    if (
                        cached_rec is not None
                        and cached_rec.get("ok") is True
                        and cached_rec.get("cache_key") == cache_key
                        and _restore_cached_artifacts(repo, cache_key, task.get("artifact_dir"), task["expected_artifacts"])
                    ):
                        results_by_idx[task["order_idx"]] = {
                            "kind": task["kind"],
                            "name": task["name"],
                            "cmd": task["cmd"],
                            "rc": 0,
                            "timed_out": False,
                            "elapsed_s": 0.0,
                            "ok": True,
                            "cached_subtree": True,
                            "covers_hash": covers_hash,
                            "cache_key": cache_key,
                            "output_tail": "",
                        }
                        continue

            # 2) Command Canonicalization & Deduplication (only against commands that ACTUALLY run).
            exclusive_io = _has_exclusive_io_context(task)
            canon = task["canon_cmd"]
            if not exclusive_io:
                if canon in executed_by_canon:
                    owner_ref, raw_res = executed_by_canon[canon]
                    entry, warn = _evaluate_task_result(task, raw_res, deduped_from=owner_ref)
                    results_by_idx[task["order_idx"]] = entry
                    if warn is not None:
                        boundary_warnings_by_idx[task["order_idx"]] = warn
                    _queue_cache_save(task, entry)
                    continue
                if canon in wave_canon_owner:
                    wave_dupes.append((task, canon, wave_canon_owner[canon]))
                    continue
                wave_canon_owner[canon] = f"{task['kind']}:{task['name']}"

            if task["reads_only"]:
                concurrent_tasks.append(task)
            else:
                serial_tasks.append(task)

        wave_specimens: list[dict[str, Any]] = []
        if not specimens_dispatched and specimen_tasks:
            wave_specimens = specimen_tasks
            specimens_dispatched = True

        # 3) Run `reads_only` checks + specimens concurrently (unless serial mode or <= 1 task).
        raw_results_by_order: dict[int, dict[str, Any]] = {}
        total_concurrent = len(concurrent_tasks) + len(wave_specimens)
        if max_workers > 1 and total_concurrent > 1:
            with ThreadPoolExecutor(max_workers=min(max_workers, total_concurrent)) as pool:
                check_futs = {
                    pool.submit(
                        _run_shell,
                        t["cmd"],
                        repo,
                        timeout_s=t["timeout_s"],
                        env=t["extra_env"],
                    ): t
                    for t in concurrent_tasks
                }
                spec_futs = {
                    pool.submit(_run_specimen, repo, sp): sp
                    for sp in wave_specimens
                }
                for fut in as_completed(check_futs):
                    t = check_futs[fut]
                    raw_results_by_order[t["order_idx"]] = fut.result()
                for fut in as_completed(spec_futs):
                    sp = spec_futs[fut]
                    specimens_by_idx[sp["order_idx"]] = fut.result()
        else:
            for t in concurrent_tasks:
                raw_results_by_order[t["order_idx"]] = _run_shell(
                    t["cmd"], repo, timeout_s=t["timeout_s"], env=t["extra_env"]
                )
            for sp in wave_specimens:
                specimens_by_idx[sp["order_idx"]] = _run_specimen(repo, sp)

        # 4) Run `reads_only=False` tasks sequentially in deterministic order.
        for t in serial_tasks:
            raw_results_by_order[t["order_idx"]] = _run_shell(
                t["cmd"], repo, timeout_s=t["timeout_s"], env=t["extra_env"]
            )

        # 5) Finalize executed tasks in deterministic wave order and publish dedupe records.
        for t in [*concurrent_tasks, *serial_tasks]:
            raw_res = raw_results_by_order[t["order_idx"]]
            entry, warn = _evaluate_task_result(t, raw_res)
            results_by_idx[t["order_idx"]] = entry
            if warn is not None:
                boundary_warnings_by_idx[t["order_idx"]] = warn
            if not _has_exclusive_io_context(t):
                executed_by_canon.setdefault(t["canon_cmd"], (f"{t['kind']}:{t['name']}", raw_res))
            _queue_cache_save(t, entry)

        # 6) Resolve same-wave command duplicates.
        for dup_task, canon, owner_ref in wave_dupes:
            _, raw_res = executed_by_canon[canon]
            entry, warn = _evaluate_task_result(dup_task, raw_res, deduped_from=owner_ref)
            results_by_idx[dup_task["order_idx"]] = entry
            if warn is not None:
                boundary_warnings_by_idx[dup_task["order_idx"]] = warn
            _queue_cache_save(dup_task, entry)

    # If there were no check waves (e.g., `spike` profile with only `show:` specimens), run specimens now.
    if not specimens_dispatched and specimen_tasks:
        if max_workers > 1 and len(specimen_tasks) > 1:
            with ThreadPoolExecutor(max_workers=min(max_workers, len(specimen_tasks))) as pool:
                spec_futs = {pool.submit(_run_specimen, repo, sp): sp for sp in specimen_tasks}
                for fut in as_completed(spec_futs):
                    sp = spec_futs[fut]
                    specimens_by_idx[sp["order_idx"]] = fut.result()
        else:
            for sp in specimen_tasks:
                specimens_by_idx[sp["order_idx"]] = _run_specimen(repo, sp)

    results = [results_by_idx[i] for i in range(len(check_tasks))]
    specimens = [specimens_by_idx[i] for i in range(len(specimen_tasks))]
    boundary_warnings = [boundary_warnings_by_idx[i] for i in sorted(boundary_warnings_by_idx)]

    all_passed = True
    failed_stage: str | None = None
    for r in results:
        if not r["ok"]:
            all_passed = False
            if failed_stage is None:
                failed_stage = f"{r['kind']}:{r['name']}"

    # Verify working tree was not mutated by gates or concurrent edits during Stage B.
    _, post_tree = store.compute_candidate_tree(repo)
    tree_clean = post_tree == candidate_tree
    if tree_clean:
        for cache_key, cache_rec, art_dir, exp_arts in pending_cache_saves:
            _persist_cached_artifacts(repo, cache_key, art_dir, exp_arts)
            store.save_check_cache(repo, cache_key, cache_rec)

    mutated_tree = all_passed and not tree_clean
    if mutated_tree:
        all_passed = False
        failed_stage = "tree_mutated"

    unconfigured_boundaries = policy.detect_unconfigured_boundaries(
        changed_files,
        base_manifest.get("boundaries") or [],
    )

    slice_state["cost"]["verify_runs"] = int(slice_state["cost"].get("verify_runs", 0)) + 1
    record = {
        "tree_sha": candidate_tree,
        "head_sha": head_sha,
        "manifest_hash": manifest_hash,
        "passed": all_passed,
        "failed_stage": failed_stage,
        "changed_files": changed_files,
        "protect_hits": protect_hits,
        "monotonic_manifest_auto_approved": monotonic_auto,
        "suppressions": [],
        "suppression_audits": supp_audits,
        "examiner_changes": examiner_changes,
        "results": results,
        "specimens": specimens,
        "boundary_warnings": boundary_warnings,
        "unconfigured_boundaries": unconfigured_boundaries,
    }
    slice_state["verify"] = record
    if all_passed:
        slice_state["phase"] = "VERIFIED"
        slice_state["pause_reason"] = None
        slice_state["pause_detail"] = None
    reason = None
    if mutated_tree:
        reason = "VERIFY_MUTATED_TREE"
    elif not all_passed:
        reason = "CHECKS_FAILED"
    out: dict[str, Any] = {
        "status": "OK" if all_passed else "FAIL",
        "reason": reason,
        "failed_stage": failed_stage,
        "cached": False,
        "tree_sha": candidate_tree,
        "manifest_hash": manifest_hash,
        "effective_profile": eff_profile,
        "verify": record,
    }
    if mutated_tree:
        out["post_tree_sha"] = post_tree
        out["hint"] = "A gate/verify command modified or left untracked files in the working tree; clean or gitignore them and re-run verify."
    return out
