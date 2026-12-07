"""IO layer for v5.1 deterministic verification ("thermometer"): 50ms static pre-check,
tree-addressed credential cache, language-agnostic red/pass/show acceptance, and base manifest gates.
"""

from __future__ import annotations

import hashlib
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
_DEP_SYMLINK_DIRS = ("node_modules", ".venv", "venv")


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


_SCAN_EXTS = policy.PY_EXT | policy.JS_EXT | policy.AUDIT_EXT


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


def run_verify(
    repo: Path,
    slice_state: dict[str, Any],
    *,
    sensitive_globs: Iterable[str] = (),
    force: bool = False,
) -> dict[str, Any]:
    """Run 50ms static pre-check -> cache check -> deterministic base gates + acceptance."""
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
    entries, rename_map = store.diff_name_status_with_renames(repo, base_sha, candidate_tree)
    changed_files = sorted({p for _, p in entries})
    contract = slice_state.get("contract") or {}
    eff_profile, prof_reasons = st.compute_effective_profile(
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
            "suppressions": supp_hits,
            "suppression_audits": supp_audits,
            "examiner_changes": examiner_changes,
            "results": [],
            "specimens": [],
        }
        slice_state["verify"] = record
        slice_state["phase"] = "PAUSED_FOR_DECISION"
        slice_state["pause_reason"] = "PROTECT_APPROVAL_REQUIRED"
        slice_state["pause_detail"] = {"paths": unapproved_protect}
        return {
            "status": "PAUSED_FOR_DECISION",
            "reason": "PROTECT_APPROVAL_REQUIRED",
            "paths": unapproved_protect,
            "cached": False,
            "effective_profile": eff_profile,
            "verify": record,
        }

    if supp_hits:
        record = {
            "tree_sha": candidate_tree,
            "head_sha": head_sha,
            "manifest_hash": manifest_hash,
            "passed": False,
            "failed_stage": "static_suppressions",
            "changed_files": changed_files,
            "protect_hits": protect_hits,
            "suppressions": supp_hits,
            "suppression_audits": supp_audits,
            "examiner_changes": examiner_changes,
            "results": [],
            "specimens": [],
        }
        slice_state["verify"] = record
        slice_state["phase"] = "INIT"
        first = supp_hits[0]
        return {
            "status": "FAIL",
            "reason": "UNAUTHORIZED_SUPPRESSIONS",
            "suppressions": supp_hits,
            "waiver_hint": f"Remove the marker, or if strictly legitimate (e.g. platform skipif), obtain human approval via `approve --kind suppression --target \"{first['file']}:{first['token']}\" --user-said \"...\"`.",
            "cached": False,
            "effective_profile": eff_profile,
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
            "suppressions": [],
            "suppression_audits": supp_audits,
            "examiner_changes": examiner_changes,
            "results": [],
            "specimens": [],
        }
        slice_state["verify"] = record
        return {
            "status": "FAIL",
            "reason": "ACCEPTANCE_REQUIRED_FOR_PROFILE",
            "error": acc_err,
            "cached": False,
            "effective_profile": eff_profile,
            "verify": record,
        }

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
                    "suppressions": [],
                    "suppression_audits": supp_audits,
                    "examiner_changes": examiner_changes,
                    "results": [],
                    "specimens": [],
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

    # Stage B: Run deterministic base gates, activated verify rules, and acceptance items.
    results: list[dict[str, Any]] = []
    specimens: list[dict[str, Any]] = []
    all_passed = True
    failed_stage: str | None = None

    def _exec_check(
        kind: str,
        name: str,
        cmd: str,
        *,
        extra_env: dict[str, str] | None = None,
        artifact_dir: Path | None = None,
        expected_artifacts: list[str] | None = None,
    ) -> bool:
        nonlocal all_passed, failed_stage
        res = _run_shell(cmd, repo, env=extra_env)
        ok = (not res["timed_out"]) and res["rc"] == 0
        art_err = ""
        if ok and artifact_dir is not None and expected_artifacts:
            missing = [
                rel for rel in expected_artifacts
                if not (artifact_dir / rel).is_file() or (artifact_dir / rel).stat().st_size == 0
            ]
            if missing:
                ok = False
                art_err = f"missing or empty verify artifact(s): {', '.join(missing)}"
        results.append({
            "kind": kind,
            "name": name,
            "cmd": cmd,
            "rc": res["rc"],
            "timed_out": res["timed_out"],
            "elapsed_s": res["elapsed_s"],
            "ok": ok,
            "output_tail": (art_err or res["stderr"] or res["stdout"])[-800:] if not ok else "",
        })
        if not ok:
            all_passed = False
            if failed_stage is None:
                failed_stage = f"{kind}:{name}"
        return ok

    for g in base_manifest.get("gate") or []:
        _exec_check("gate", g["name"], g["cmd"])

    activated = policy.select_verify_rules(base_manifest.get("verify") or [], changed_files)
    art_root = store.slice_artifacts_dir(repo, str(slice_state["slice_id"])) / "verify_artifacts"
    for v in activated:
        rule_art_dir = art_root / _safe_rule_dir_name(str(v["name"]))
        rule_art_dir.mkdir(parents=True, exist_ok=True)
        _exec_check(
            "verify",
            v["name"],
            v["cmd"],
            extra_env={"DEVLOOP_ARTIFACT_DIR": str(rule_art_dir)},
            artifact_dir=rule_art_dir,
            expected_artifacts=list(v.get("artifacts") or []),
        )

    for acc in acc_items:
        kind = acc["kind"]
        if kind == "show":
            res = _run_shell(acc["cmd"], repo)
            combined = (res["stdout"] + ("\n" + res["stderr"] if res["stderr"].strip() else "")).strip()
            clipped, was_clipped = review.clip_specimen(combined)
            specimens.append({
                "id": acc["id"],
                "cmd": acc["cmd"],
                "rc": res["rc"],
                "timed_out": res["timed_out"],
                "elapsed_s": res["elapsed_s"],
                "truncated": was_clipped,
                "output": clipped,
            })
        else:
            _exec_check(kind, acc["id"], acc["cmd"])

    # Verify working tree was not mutated by gates or concurrent edits during Stage B.
    _, post_tree = store.compute_candidate_tree(repo)
    mutated_tree = all_passed and post_tree != candidate_tree
    if mutated_tree:
        all_passed = False
        failed_stage = "tree_mutated"

    slice_state["cost"]["verify_runs"] = int(slice_state["cost"].get("verify_runs", 0)) + 1
    record = {
        "tree_sha": candidate_tree,
        "head_sha": head_sha,
        "manifest_hash": manifest_hash,
        "passed": all_passed,
        "failed_stage": failed_stage,
        "changed_files": changed_files,
        "protect_hits": protect_hits,
        "suppressions": [],
        "suppression_audits": supp_audits,
        "examiner_changes": examiner_changes,
        "results": results,
        "specimens": specimens,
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
