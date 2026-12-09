"""IO layer for v6 deterministic verification ("thermometer"):
- Stage A ~50ms static pre-check (`run_static_precheck`, monotonic manifest auto-approval, examiner persistence)
- Stage B concurrent topological DAG execution (`depends_on`, `reads_only`, gate-before-verify ordering, `ThreadPoolExecutor`)
- Command canonicalization & deduplication
- Merkle subtree incremental check cache (`covers` + upstream `depends_on` hashes + atomic locked artifact restore)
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


def _max_verify_workers() -> int:
    return min(_VERIFY_MAX_WORKERS_CAP, max(1, (os.cpu_count() or 2) // 2))


def _is_serial_mode() -> bool:
    return os.environ.get("DEV_LOOP_VERIFY_SERIAL", "").strip() == "1"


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
    prefix = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("_")[:48] or "rule"
    digest = hashlib.sha256(name.encode("utf-8")).hexdigest()[:8]
    return f"{prefix}-{digest}"


def _prepare_clean_artifact_dir(artifact_dir: Path | None) -> None:
    if artifact_dir is None:
        return
    if artifact_dir.exists():
        shutil.rmtree(artifact_dir, ignore_errors=True)
    artifact_dir.mkdir(parents=True, exist_ok=True)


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

    Checks: monotonic `.devloop/manifest.json` auto-approval BEFORE profile escalation, `protect`,
    examiner changes disclosure (persisted to `slice_state["precheck"]` for speculative review),
    unauthorized suppressions, and profile acceptance floor.
    """
    base_sha = str(slice_state["base_sha"])
    if candidate_tree is None or head_sha is None:
        head_sha, candidate_tree = store.compute_candidate_tree(repo)
    if base_manifest is None or manifest_hash is None:
        base_manifest, manifest_hash = store.read_base_manifest(repo, base_sha)

    entries, rename_map = store.diff_name_status_with_renames(repo, base_sha, candidate_tree)
    changed_files = sorted({p for _, p in entries})
    contract = slice_state.get("contract") or {}

    # Evaluate monotonic `.devloop/manifest.json` auto-approval BEFORE profile escalation so
    # strictly monotonic manifest enhancements do not falsely escalate `standard` -> `strict`.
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
                is_mono, mono_reasons = policy.is_monotonic_manifest_change(base_manifest, cand_manifest)
                if is_mono:
                    monotonic_manifest_auto_approved = True
                    protect_hits = [p for p in protect_hits if p != ".devloop/manifest.json"]
                else:
                    monotonic_manifest_reasons = mono_reasons

    eff_profile, prof_reasons = st.compute_effective_profile(
        contract.get("requested_profile", "standard"),
        user_requested_strict=bool(contract.get("user_requested_strict")),
        status_entries=entries,
        manifest_protect=base_manifest.get("protect") or [],
        sensitive_globs=sensitive_globs,
        extra_config_globs=base_manifest.get("examiner_configs") or [],
        manifest_monotonic_auto_approved=monotonic_manifest_auto_approved,
    )
    slice_state["effective_profile"] = eff_profile
    if prof_reasons:
        slice_state["profile_reasons"] = prof_reasons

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

    if acc_err := st.check_acceptance_floor(slice_state, has_base_gates=bool(base_manifest.get("gate"))):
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

    slice_state["precheck"] = {
        "tree_sha": candidate_tree,
        "head_sha": head_sha,
        "manifest_hash": manifest_hash,
        "changed_files": changed_files,
        "protect_hits": protect_hits,
        "monotonic_manifest_auto_approved": monotonic_manifest_auto_approved,
        "suppression_audits": supp_audits,
        "examiner_changes": examiner_changes,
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
    dep_fingerprints: dict[str, str] | None = None,
) -> str:
    payload = json.dumps(
        {
            "v": 2,
            "cmd": str(cmd).strip(),
            "covers_hash": covers_hash,
            "manifest_hash": manifest_hash,
            "artifacts": sorted(expected_artifacts),
            "deps": dep_fingerprints or {},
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
        if not src.is_file() or src.stat().st_size == 0:
            return False
    _prepare_clean_artifact_dir(artifact_dir)
    for rel in expected_artifacts:
        src = cache_art_dir / rel
        dst = artifact_dir / rel
        store.atomic_copy_file(src, dst)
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
        store.atomic_copy_file(src, dst)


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
            gcmd = str(g["cmd"])
            used_dag_names.add(gname)
            explicit_deps = list(g.get("depends_on") or [])
            check_tasks.append({
                "order_idx": len(check_tasks),
                "dag_name": gname,
                "kind": "gate",
                "name": gname,
                "cmd": gcmd,
                "canon_cmd": policy.canonicalize_cmd(gcmd),
                "covers": list(g.get("covers") or []),
                "depends_on": explicit_deps,
                "explicit_depends_on": list(explicit_deps),
                "reads_only": bool(g.get("reads_only", not policy.is_mutating_verify_cmd(gcmd))),
                "timeout_s": int(g.get("timeout_s") or DEFAULT_CMD_TIMEOUT_S),
                "extra_env": None,
                "artifact_dir": None,
                "expected_artifacts": [],
                "vcr_fixture": "",
            })

    # 2. Activated verify rules.
    activated = policy.select_verify_rules(base_manifest.get("verify") or [], changed_files)
    art_root = store.slice_artifacts_dir(repo, str(slice_state["slice_id"])) / "verify_artifacts"
    for v in activated:
        vname = str(v["name"]).strip()
        vcmd = str(v["cmd"])
        rule_art_dir = art_root / _safe_rule_dir_name(vname)
        used_dag_names.add(vname)
        explicit_deps = list(v.get("depends_on") or [])
        check_tasks.append({
            "order_idx": len(check_tasks),
            "dag_name": vname,
            "kind": "verify",
            "name": vname,
            "cmd": vcmd,
            "canon_cmd": policy.canonicalize_cmd(vcmd),
            "covers": list(v.get("covers") or []),
            "depends_on": explicit_deps,
            "explicit_depends_on": list(explicit_deps),
            "reads_only": bool(v.get("reads_only", not policy.is_mutating_verify_cmd(vcmd))),
            "timeout_s": int(v.get("timeout_s") or DEFAULT_CMD_TIMEOUT_S),
            "extra_env": {"DEVLOOP_ARTIFACT_DIR": str(rule_art_dir)},
            "artifact_dir": rule_art_dir,
            "expected_artifacts": list(v.get("artifacts") or []),
            "vcr_fixture": "",
        })

    # 3. Activated Tier 3 boundary rules.
    activated_bounds = policy.select_boundary_rules(base_manifest.get("boundaries") or [], changed_files)
    for b in activated_bounds:
        bname = str(b["name"]).strip()
        bcmd = str(b["cmd"])
        vcr_fixture = str(b.get("vcr_fixture") or "").strip()
        b_env = {"DEVLOOP_VCR_FIXTURE": str(repo / vcr_fixture)} if vcr_fixture else None
        used_dag_names.add(bname)
        explicit_deps = list(b.get("depends_on") or [])
        check_tasks.append({
            "order_idx": len(check_tasks),
            "dag_name": bname,
            "kind": "boundary",
            "name": bname,
            "cmd": bcmd,
            "canon_cmd": policy.canonicalize_cmd(bcmd),
            "covers": list(b.get("covers") or []),
            "depends_on": explicit_deps,
            "explicit_depends_on": list(explicit_deps),
            "reads_only": bool(b.get("reads_only", not policy.is_mutating_verify_cmd(bcmd))),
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
            acmd = str(acc["cmd"])
            dag_name = aid if aid not in used_dag_names else f"accept:{aid}"
            used_dag_names.add(dag_name)
            check_tasks.append({
                "order_idx": len(check_tasks),
                "dag_name": dag_name,
                "kind": kind,
                "name": aid,
                "cmd": acmd,
                "canon_cmd": policy.canonicalize_cmd(acmd),
                "covers": [],
                "depends_on": [],
                "explicit_depends_on": [],
                "reads_only": not policy.is_mutating_verify_cmd(acmd),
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
    scheduled_gates = [t["dag_name"] for t in check_tasks if t["kind"] == "gate"]
    dag_nodes: list[dict[str, Any]] = []
    for t in check_tasks:
        raw_deps = list(t.get("depends_on") or [])
        # Legacy v5 manifests omit `depends_on` on `verify`/`boundaries`; schedule `gate` waves
        # strictly before `verify`/`boundaries` waves by default to prevent build-vs-E2E races.
        if not raw_deps and t["kind"] in ("verify", "boundary") and scheduled_gates:
            raw_deps = list(scheduled_gates)
        eff_deps = [
            d for d in raw_deps
            if d in scheduled_names or d not in all_manifest_names
        ]
        t["_eff_deps"] = list(eff_deps)
        dag_nodes.append({"name": t["dag_name"], "depends_on": eff_deps, "reads_only": t["reads_only"]})
    raw_waves = policy.plan_verify_waves(dag_nodes)
    return [[task_by_dag_name[str(node["name"])] for node in wave] for wave in raw_waves]


def _run_task_shell(repo: Path, task: dict[str, Any]) -> dict[str, Any]:
    _prepare_clean_artifact_dir(task.get("artifact_dir"))
    return _run_shell(
        task["cmd"],
        repo,
        timeout_s=task["timeout_s"],
        env=task["extra_env"],
    )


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
    failed_dag_names: set[str] = set()
    resolved_dep_fingerprints: dict[str, str] = {}

    serial_mode = _is_serial_mode()
    max_workers = 1 if serial_mode else _max_verify_workers()

    def _record_task_fingerprint(task: dict[str, Any]) -> None:
        if task.get("_cache_key"):
            resolved_dep_fingerprints[task["dag_name"]] = f"cache:{task['_cache_key']}"
        elif task.get("_covers_hash"):
            resolved_dep_fingerprints[task["dag_name"]] = f"covers:{task['_covers_hash']}"
        else:
            resolved_dep_fingerprints[task["dag_name"]] = f"tree:{candidate_tree}:{task['canon_cmd']}"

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
            # 0) Skip downstream tasks when an upstream dependency in an earlier wave failed.
            failed_up = next((d for d in (task.get("_eff_deps") or []) if d in failed_dag_names), None)
            if failed_up is not None:
                results_by_idx[task["order_idx"]] = {
                    "kind": task["kind"],
                    "name": task["name"],
                    "cmd": task["cmd"],
                    "rc": -1,
                    "timed_out": False,
                    "elapsed_s": 0.0,
                    "ok": False,
                    "skipped_due_to_dependency": failed_up,
                    "output_tail": f"skipped because upstream dependency `{failed_up}` failed",
                }
                failed_dag_names.add(task["dag_name"])
                continue

            # 1) Merkle Subtree Incremental Cache lookup (for gate/verify rules declaring `covers`).
            if task["kind"] in ("gate", "verify") and task["covers"]:
                covers_hash = store.compute_covers_hash(
                    repo, candidate_tree, task["covers"], tree_blobs=tree_blobs
                )
                dep_fps = {
                    dep: resolved_dep_fingerprints[dep]
                    for dep in sorted(task.get("explicit_depends_on") or [])
                    if dep in resolved_dep_fingerprints
                }
                cache_key = _compute_check_cache_key(
                    task["cmd"], covers_hash, manifest_hash, task["expected_artifacts"], dep_fps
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
                        _record_task_fingerprint(task)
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
                    if not entry["ok"]:
                        failed_dag_names.add(task["dag_name"])
                    _record_task_fingerprint(task)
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
                    pool.submit(_run_task_shell, repo, t): t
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
                raw_results_by_order[t["order_idx"]] = _run_task_shell(repo, t)
            for sp in wave_specimens:
                specimens_by_idx[sp["order_idx"]] = _run_specimen(repo, sp)

        # 4) Run `reads_only=False` tasks sequentially in deterministic order.
        for t in serial_tasks:
            raw_results_by_order[t["order_idx"]] = _run_task_shell(repo, t)

        # 5) Finalize executed tasks in deterministic wave order and publish dedupe records.
        for t in [*concurrent_tasks, *serial_tasks]:
            raw_res = raw_results_by_order[t["order_idx"]]
            entry, warn = _evaluate_task_result(t, raw_res)
            results_by_idx[t["order_idx"]] = entry
            if warn is not None:
                boundary_warnings_by_idx[t["order_idx"]] = warn
            if not entry["ok"]:
                failed_dag_names.add(t["dag_name"])
            if not _has_exclusive_io_context(t):
                executed_by_canon.setdefault(t["canon_cmd"], (f"{t['kind']}:{t['name']}", raw_res))
            _record_task_fingerprint(t)
            _queue_cache_save(t, entry)

        # 6) Resolve same-wave command duplicates.
        for dup_task, canon, owner_ref in wave_dupes:
            _, raw_res = executed_by_canon[canon]
            entry, warn = _evaluate_task_result(dup_task, raw_res, deduped_from=owner_ref)
            results_by_idx[dup_task["order_idx"]] = entry
            if warn is not None:
                boundary_warnings_by_idx[dup_task["order_idx"]] = warn
            if not entry["ok"]:
                failed_dag_names.add(dup_task["dag_name"])
            _record_task_fingerprint(dup_task)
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
    if tree_clean and all_passed and pending_cache_saves:
        with store.SharedLock(repo):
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
