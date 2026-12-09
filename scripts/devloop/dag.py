"""Multi-slice DAG planner, concurrent write-set overlap checker, anti-monolith enforcer, and off-tree DAG state store.

Pure-friendly core (`globs_overlap`, `validate_dag`, `plan_waves`) plus off-tree persistence under
`<git-common-dir>/dev-loop/v5/dags/<dag_id>.json` and self-contained `/swarm` brief emission.
Python 3.9+ stdlib only.
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any

from . import policy, store

VALID_PROFILES = frozenset({
    "smoke", "standard", "strict", "spike", "plan",
    "l0", "l1", "l2", "normal", "high",
})

VALID_SLICE_STATUSES = frozenset({
    "PENDING", "RUNNING", "VERIFIED", "DONE", "FAILED", "ABORTED", "SKIPPED",
})

_DAG_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")


def _normalize_own_glob(raw: str) -> tuple[list[str], bool]:
    """Normalize a repo-relative path/glob into (segments, has_wildcards)."""
    s = str(raw or "").strip().replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    trailing_dir = s.endswith("/")
    s = s.rstrip("/")
    segs = [seg for seg in s.split("/") if seg and seg != "."]
    if trailing_dir and segs:
        segs.append("**")
    has_wild = any(any(ch in seg for ch in "*?") for seg in segs)
    return segs, has_wild


def _segments_overlap(a: str, b: str) -> bool:
    """Exact regular-language intersection for two single path-segment globs (* and ?)."""
    la, lb = len(a), len(b)
    memo: dict[tuple[int, int, bool], bool] = {}

    def dp(i: int, j: int, ne: bool) -> bool:
        key = (i, j, ne)
        if key in memo:
            return memo[key]
        if i == la and j == lb:
            memo[key] = ne
            return ne
        res = False
        if i < la and a[i] == "*":
            if dp(i + 1, j, ne):
                res = True
            elif j < lb and b[j] == "*":
                if (not ne and dp(i, j, True)) or dp(i, j + 1, ne) or dp(i + 1, j + 1, True):
                    res = True
            elif j < lb and dp(i, j + 1, True):
                res = True
        elif j < lb and b[j] == "*":
            if dp(i, j + 1, ne):
                res = True
            elif i < la and dp(i + 1, j, True):
                res = True
        elif i < la and j < lb and (a[i] == "?" or b[j] == "?" or a[i] == b[j]):
            res = dp(i + 1, j + 1, True)
        memo[key] = res
        return res

    return dp(0, 0, False)


def _segment_lists_overlap(segs_a: list[str], segs_b: list[str]) -> bool:
    la, lb = len(segs_a), len(segs_b)
    memo: dict[tuple[int, int], bool] = {}

    def pdp(i: int, j: int) -> bool:
        key = (i, j)
        if key in memo:
            return memo[key]
        if i == la and j == lb:
            memo[key] = True
            return True
        res = False
        if i < la and segs_a[i] == "**":
            res = pdp(i + 1, j) or (j < lb and pdp(i, j + 1))
        elif j < lb and segs_b[j] == "**":
            res = pdp(i, j + 1) or (i < la and pdp(i + 1, j))
        elif i < la and j < lb and _segments_overlap(segs_a[i], segs_b[j]):
            res = pdp(i + 1, j + 1)
        memo[key] = res
        return res

    return pdp(0, 0)


def globs_overlap(glob_a: str, glob_b: str) -> bool:
    """Return True if any repo path can match both `glob_a` and `glob_b` (or one is a literal dir prefix of the other)."""
    segs_a, wild_a = _normalize_own_glob(glob_a)
    segs_b, wild_b = _normalize_own_glob(glob_b)
    if not segs_a or not segs_b:
        return False
    if _segment_lists_overlap(segs_a, segs_b):
        return True
    if not wild_a and _segment_lists_overlap(segs_a + ["**"], segs_b):
        return True
    if not wild_b and _segment_lists_overlap(segs_a, segs_b + ["**"]):
        return True
    return False


def _validate_own_pattern(raw: Any) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return "must be a non-empty string"
    s = raw.strip().replace("\\", "/")
    if s.startswith("/"):
        return f"{raw!r}: must be repo-relative (no leading '/')"
    if ".." in s.split("/"):
        return f"{raw!r}: path traversal ('..') is forbidden"
    if "[" in s or "]" in s:
        return f"{raw!r}: character classes [...] are not supported in globs"
    return None


def _compute_ancestors(deps_map: dict[str, list[str]]) -> dict[str, set[str]]:
    """Compute transitive dependency sets for every slice ID (safe even if graph has cycles)."""
    ancestors: dict[str, set[str]] = {}
    for sid in deps_map:
        seen: set[str] = set()
        stack = [d for d in deps_map[sid] if d in deps_map]
        while stack:
            cur = stack.pop()
            if cur in seen:
                continue
            seen.add(cur)
            for nxt in deps_map.get(cur, []):
                if nxt in deps_map and nxt not in seen:
                    stack.append(nxt)
        ancestors[sid] = seen
    return ancestors


def _find_cycle(deps_map: dict[str, list[str]]) -> list[str]:
    """Return a cycle path [a, ..., a] if one exists, else []."""
    color: dict[str, int] = {sid: 0 for sid in deps_map}  # 0=unvisited, 1=visiting, 2=done
    path: list[str] = []

    def dfs(u: str) -> list[str]:
        color[u] = 1
        path.append(u)
        for v in deps_map.get(u, []):
            if v not in color:
                continue
            if color[v] == 1:
                idx = path.index(v)
                return path[idx:] + [v]
            if color[v] == 0:
                found = dfs(v)
                if found:
                    return found
        path.pop()
        color[u] = 2
        return []

    for sid in sorted(deps_map):
        if color[sid] == 0:
            cyc = dfs(sid)
            if cyc:
                return cyc
    return []


def validate_dag(
    slices: list[dict[str, Any]],
    *,
    max_files_per_slice: int = 15,
    max_diff_kb: int = 30,
) -> tuple[bool, list[str]]:
    """Validate slice DAG integrity, acyclicity, concurrent write-set disjointness, and anti-monolith budgets."""
    errs: list[str] = []
    if not isinstance(slices, list) or not slices:
        return False, ["slices must be a non-empty list"]
    if max_files_per_slice <= 0:
        errs.append("max_files_per_slice must be a positive integer")
    if max_diff_kb <= 0:
        errs.append("max_diff_kb must be a positive integer")

    by_id: dict[str, dict[str, Any]] = {}
    deps_map: dict[str, list[str]] = {}
    owns_map: dict[str, list[str]] = {}

    for idx, raw in enumerate(slices):
        if not isinstance(raw, dict):
            errs.append(f"slices[{idx}]: slice spec must be an object")
            continue
        sid = raw.get("id")
        if not isinstance(sid, str) or not sid.strip():
            errs.append(f"slices[{idx}]: missing non-empty string `id`")
            continue
        sid = sid.strip()
        if sid in by_id:
            errs.append(f"duplicate slice id {sid!r}")
            continue
        by_id[sid] = raw

        goal = raw.get("goal")
        if not isinstance(goal, str) or not goal.strip():
            errs.append(f"slice {sid!r}: missing non-empty string `goal`")

        owns_raw = raw.get("owns")
        valid_owns: list[str] = []
        if not isinstance(owns_raw, list):
            errs.append(f"slice {sid!r}: `owns` must be a list of repo-relative paths/globs")
        else:
            for item in owns_raw:
                if oerr := _validate_own_pattern(item):
                    errs.append(f"slice {sid!r}: invalid owns entry ({oerr})")
                else:
                    valid_owns.append(str(item).strip())
            valid_owns = list(dict.fromkeys(valid_owns))
        owns_map[sid] = valid_owns

        deps_raw = raw.get("depends_on", [])
        valid_deps: list[str] = []
        if not isinstance(deps_raw, list) or not all(isinstance(d, str) and d.strip() for d in deps_raw):
            errs.append(f"slice {sid!r}: `depends_on` must be a list of non-empty slice IDs")
        else:
            valid_deps = list(dict.fromkeys(d.strip() for d in deps_raw))
        deps_map[sid] = valid_deps

        profile = raw.get("profile")
        if profile is not None:
            if not isinstance(profile, str) or profile.strip().lower() not in VALID_PROFILES:
                errs.append(f"slice {sid!r}: unsupported profile {profile!r}")

        accept = raw.get("accept")
        if accept is not None:
            if not isinstance(accept, list) or not all(isinstance(a, str) and a.strip() for a in accept):
                errs.append(f"slice {sid!r}: `accept` must be a list of non-empty strings")

        est_files = raw.get("estimated_files")
        if est_files is not None:
            if not isinstance(est_files, int) or isinstance(est_files, bool) or est_files < 0:
                errs.append(f"slice {sid!r}: `estimated_files` must be a non-negative integer")
            elif est_files > max_files_per_slice:
                errs.append(
                    f"slice {sid!r}: anti-monolith violation (estimated_files={est_files} > max_files_per_slice={max_files_per_slice})"
                )
        if len(valid_owns) > max_files_per_slice:
            errs.append(
                f"slice {sid!r}: anti-monolith violation (owns count={len(valid_owns)} > max_files_per_slice={max_files_per_slice})"
            )

        est_kb = raw.get("estimated_diff_kb")
        if est_kb is not None:
            if not isinstance(est_kb, (int, float)) or isinstance(est_kb, bool) or est_kb < 0:
                errs.append(f"slice {sid!r}: `estimated_diff_kb` must be a non-negative number")
            elif est_kb > max_diff_kb:
                errs.append(
                    f"slice {sid!r}: anti-monolith violation (estimated_diff_kb={est_kb} > max_diff_kb={max_diff_kb})"
                )

    known_ids = set(by_id)
    for sid, deps in deps_map.items():
        for dep in deps:
            if dep == sid:
                errs.append(f"slice {sid!r}: self-dependency cycle ({sid} -> {sid})")
            elif dep not in known_ids:
                errs.append(f"slice {sid!r}: unknown depends_on target {dep!r}")

    if cycle := _find_cycle(deps_map):
        errs.append(f"dependency cycle detected: {' -> '.join(cycle)}")

    ancestors = _compute_ancestors(deps_map)
    ordered_ids = sorted(by_id)
    for i, sid_a in enumerate(ordered_ids):
        for sid_b in ordered_ids[i + 1 :]:
            if sid_a in ancestors.get(sid_b, set()) or sid_b in ancestors.get(sid_a, set()):
                continue
            for ga in owns_map.get(sid_a, []):
                for gb in owns_map.get(sid_b, []):
                    if globs_overlap(ga, gb):
                        errs.append(
                            f"concurrent slices {sid_a!r} and {sid_b!r} have overlapping owns: "
                            f"{ga!r} overlaps {gb!r} (add depends_on or split write-sets)"
                        )

    return len(errs) == 0, errs


def plan_waves(slices: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Group slices into deterministic topological execution waves (raises ValueError on invalid graph)."""
    if not isinstance(slices, list) or not slices:
        raise ValueError("slices must be a non-empty list")

    by_id: dict[str, dict[str, Any]] = {}
    deps_map: dict[str, set[str]] = {}
    for idx, raw in enumerate(slices):
        if not isinstance(raw, dict):
            raise ValueError(f"slices[{idx}] must be an object")
        sid = str(raw.get("id") or "").strip()
        if not sid:
            raise ValueError(f"slices[{idx}] missing non-empty `id`")
        if sid in by_id:
            raise ValueError(f"duplicate slice id {sid!r}")
        by_id[sid] = dict(raw)
        raw_deps = raw.get("depends_on", [])
        if not isinstance(raw_deps, list):
            raise ValueError(f"slice {sid!r}: `depends_on` must be a list")
        deps_map[sid] = {str(d).strip() for d in raw_deps if str(d).strip()}

    for sid, deps in deps_map.items():
        for dep in sorted(deps):
            if dep == sid:
                raise ValueError(f"dependency cycle: slice {sid!r} depends on itself")
            if dep not in by_id:
                raise ValueError(f"slice {sid!r} depends on unknown slice {dep!r}")

    remaining: dict[str, set[str]] = {sid: set(deps) for sid, deps in deps_map.items()}
    waves: list[list[dict[str, Any]]] = []

    while remaining:
        ready = sorted(sid for sid, deps in remaining.items() if not deps)
        if not ready:
            cyc = _find_cycle({sid: sorted(deps) for sid, deps in remaining.items()})
            detail = " -> ".join(cyc) if cyc else ", ".join(sorted(remaining))
            raise ValueError(f"dependency cycle detected: {detail}")
        waves.append([by_id[sid] for sid in ready])
        done_set = set(ready)
        for sid in ready:
            del remaining[sid]
        for deps in remaining.values():
            deps.difference_update(done_set)

    return waves


def _load_repo_manifest_gates(repo: Path) -> tuple[list[str], list[str]]:
    """Read gate commands and protected paths from `<repo>/.devloop/manifest.json` if available."""
    mpath = Path(repo) / ".devloop" / "manifest.json"
    if not mpath.is_file():
        return [], []
    try:
        raw = json.loads(mpath.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return [], []
    norm, errs = policy.validate_manifest(raw)
    if norm is None or errs:
        return [], []
    gates = [str(g["cmd"]) for g in (norm.get("gate") or []) if isinstance(g, dict) and g.get("cmd")]
    protect = [str(p) for p in (norm.get("protect") or []) if isinstance(p, str)]
    return gates, protect


def _render_brief_text(item: dict[str, Any]) -> str:
    lines: list[str] = [
        f"@{item['slice_id']} [Wave {item['wave']}] DAG `{item['dag_id']}`",
        f"Goal: {item['goal']}",
        f"Profile: {item['profile']}",
        f"Branch: {item['branch']}",
    ]
    owns = item["owns"]
    lines.append("Owns: " + (", ".join(f"`{p}`" for p in owns) if owns else "(none / read-only)"))
    dnt = item["do_not_touch"]
    if dnt:
        lines.append("Do NOT touch: " + ", ".join(f"`{p}`" for p in dnt))
    deps = item["depends_on"]
    if deps:
        lines.append("Depends on: " + ", ".join(f"`{d}`" for d in deps))
    accept = item["accept"]
    if accept:
        lines.append("Acceptance:")
        for a in accept:
            lines.append(f"- {a}")
    gates = item["gates"]
    if gates:
        lines.append("Gates (must pass before posting [done]):")
        for g in gates:
            lines.append(f"- `{g}`")
    return "\n".join(lines)


def emit_swarm_briefs(dag_spec: dict[str, Any], repo: Path) -> list[dict[str, Any]]:
    """Validate `dag_spec`, compute waves, and emit self-contained worker briefs for `/swarm` or Paseo."""
    if not isinstance(dag_spec, dict):
        raise ValueError("dag_spec must be a JSON object")
    slices = dag_spec.get("slices")
    if not isinstance(slices, list):
        raise ValueError("dag_spec.slices must be a list")

    max_files = int(dag_spec.get("max_files_per_slice", 15))
    max_diff_kb = int(dag_spec.get("max_diff_kb", 30))
    ok, errs = validate_dag(slices, max_files_per_slice=max_files, max_diff_kb=max_diff_kb)
    if not ok:
        raise ValueError("Invalid DAG: " + "; ".join(errs))

    dag_id = str(dag_spec.get("id") or dag_spec.get("dag_id") or "dag").strip() or "dag"
    waves = plan_waves(slices)
    gates, protect = _load_repo_manifest_gates(Path(repo))

    all_slice_owns: dict[str, list[str]] = {
        str(s["id"]).strip(): [str(p).strip() for p in (s.get("owns") or [])]
        for s in slices
    }

    briefs: list[dict[str, Any]] = []
    for wave_idx, wave in enumerate(waves):
        for s in wave:
            sid = str(s["id"]).strip()
            own_list = list(all_slice_owns[sid])
            other_owns: list[str] = []
            for other_id, patterns in sorted(all_slice_owns.items()):
                if other_id == sid:
                    continue
                for pat in patterns:
                    if not any(globs_overlap(pat, mine) for mine in own_list):
                        other_owns.append(pat)
            for prot in protect:
                if not any(globs_overlap(prot, mine) for mine in own_list):
                    other_owns.append(prot)
            do_not_touch = sorted(dict.fromkeys(other_owns))

            safe_slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", sid.lower()).strip("-")[:40] or "slice"
            entry: dict[str, Any] = {
                "dag_id": dag_id,
                "slice_id": sid,
                "wave": wave_idx,
                "goal": str(s["goal"]).strip(),
                "profile": str(s.get("profile") or "standard").strip().lower(),
                "owns": own_list,
                "do_not_touch": do_not_touch,
                "depends_on": [str(d).strip() for d in (s.get("depends_on") or [])],
                "accept": [str(a).strip() for a in (s.get("accept") or [])],
                "gates": list(gates),
                "branch": f"feat/dl-{safe_slug}",
            }
            entry["brief"] = _render_brief_text(entry)
            briefs.append(entry)

    return briefs


def _validate_dag_id(dag_id: str) -> str:
    cleaned = str(dag_id or "").strip()
    if not _DAG_ID_RE.match(cleaned) or ".." in cleaned:
        raise ValueError(f"Invalid dag_id {dag_id!r}; expected [A-Za-z0-9][A-Za-z0-9._-]{{0,79}}")
    return cleaned


def dag_state_path(repo: Path, dag_id: str) -> Path:
    """Off-tree DAG campaign state path under `<git-common-dir>/dev-loop/v5/dags/<dag_id>.json`."""
    safe_id = _validate_dag_id(dag_id)
    repo_root = store.resolve_repo_root(Path(repo))
    return store.shared_v5_dir(repo_root) / "dags" / f"{safe_id}.json"


def _compute_dag_rollup(dag_state: dict[str, Any]) -> tuple[str, list[str]]:
    slices_meta = dag_state.get("slices") or []
    status_map = dag_state.get("slice_status") or {}
    deps_by_id = {
        str(s["id"]).strip(): [str(d).strip() for d in (s.get("depends_on") or [])]
        for s in slices_meta
        if isinstance(s, dict) and s.get("id")
    }
    statuses = [
        str((status_map.get(sid) or {}).get("status") or "PENDING")
        for sid in deps_by_id
    ]
    ready = sorted(
        sid for sid, deps in deps_by_id.items()
        if str((status_map.get(sid) or {}).get("status") or "PENDING") == "PENDING"
        and all(str((status_map.get(d) or {}).get("status") or "PENDING") == "DONE" for d in deps)
    )
    if not statuses:
        return "PENDING", ready
    if all(st in ("DONE", "SKIPPED") for st in statuses):
        return "DONE", ready
    if any(st == "FAILED" for st in statuses):
        return "FAILED", ready
    if any(st == "ABORTED" for st in statuses) and not any(st in ("RUNNING", "VERIFIED") for st in statuses):
        return "ABORTED", ready
    if any(st in ("RUNNING", "VERIFIED", "DONE") for st in statuses):
        return "RUNNING", ready
    return "PENDING", ready


def save_dag_state(repo: Path, dag_id: str, dag_state: dict[str, Any]) -> Path:
    """Atomically persist DAG state off-tree under `<git-common-dir>/dev-loop/v5/dags/<dag_id>.json`."""
    safe_id = _validate_dag_id(dag_id)
    repo_root = store.resolve_repo_root(Path(repo))
    path = store.shared_v5_dir(repo_root) / "dags" / f"{safe_id}.json"

    now = store.utc_now_iso()
    payload = dict(dag_state)
    payload["schema_version"] = int(payload.get("schema_version") or 1)
    payload["dag_id"] = safe_id
    payload.setdefault("created_at", now)
    payload["updated_at"] = now
    payload.setdefault("slice_status", {})
    for s in payload.get("slices") or []:
        if isinstance(s, dict) and s.get("id"):
            sid = str(s["id"]).strip()
            payload["slice_status"].setdefault(sid, {"status": "PENDING", "updated_at": now})
    overall, ready = _compute_dag_rollup(payload)
    payload["status"] = overall
    payload["ready_slices"] = ready

    with store.SharedLock(repo_root):
        store.atomic_json(path, payload)
    return path


def load_dag_state(repo: Path, dag_id: str) -> dict[str, Any] | None:
    """Load persisted DAG state, returning None if it does not exist."""
    path = dag_state_path(repo, dag_id)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise store.StoreError("CORRUPT_DAG_STATE", f"Cannot read DAG state {path}: {exc}")
    if not isinstance(data, dict):
        raise store.StoreError("CORRUPT_DAG_STATE", f"Invalid DAG state root in {path}")
    return data


def init_dag_state(repo: Path, dag_spec: dict[str, Any]) -> dict[str, Any]:
    """Validate `dag_spec`, build execution waves, and persist initial DAG campaign state."""
    if not isinstance(dag_spec, dict):
        raise ValueError("dag_spec must be a JSON object")
    slices = dag_spec.get("slices")
    if not isinstance(slices, list):
        raise ValueError("dag_spec.slices must be a list")
    ok, errs = validate_dag(
        slices,
        max_files_per_slice=int(dag_spec.get("max_files_per_slice", 15)),
        max_diff_kb=int(dag_spec.get("max_diff_kb", 30)),
    )
    if not ok:
        raise ValueError("Invalid DAG: " + "; ".join(errs))

    dag_id = _validate_dag_id(str(dag_spec.get("id") or dag_spec.get("dag_id") or "dag"))
    waves = plan_waves(slices)
    now = store.utc_now_iso()
    state: dict[str, Any] = {
        "schema_version": 1,
        "dag_id": dag_id,
        "title": str(dag_spec.get("title") or dag_id),
        "created_at": now,
        "updated_at": now,
        "slices": [dict(s) for s in slices],
        "waves": [[str(s["id"]).strip() for s in wave] for wave in waves],
        "slice_status": {
            str(s["id"]).strip(): {"status": "PENDING", "updated_at": now}
            for s in slices
        },
    }
    save_dag_state(repo, dag_id, state)
    loaded = load_dag_state(repo, dag_id)
    return loaded if loaded is not None else state


def update_slice_status(
    repo: Path,
    dag_id: str,
    slice_id: str,
    status: str,
    *,
    branch: str | None = None,
    worktree: str | None = None,
    commit_sha: str | None = None,
    error: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Atomically update a slice's campaign status and recompute overall DAG status & ready slices."""
    norm_status = str(status or "").strip().upper()
    if norm_status not in VALID_SLICE_STATUSES:
        raise ValueError(f"Unsupported slice status {status!r}; expected one of {sorted(VALID_SLICE_STATUSES)}")
    safe_id = _validate_dag_id(dag_id)
    sid = str(slice_id or "").strip()
    if not sid:
        raise ValueError("slice_id must be non-empty")

    repo_root = store.resolve_repo_root(Path(repo))
    path = store.shared_v5_dir(repo_root) / "dags" / f"{safe_id}.json"

    with store.SharedLock(repo_root):
        if not path.is_file():
            raise store.StoreError("DAG_NOT_FOUND", f"DAG state not found for {safe_id!r}")
        try:
            dag_state = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise store.StoreError("CORRUPT_DAG_STATE", f"Cannot read DAG state {path}: {exc}")
        if not isinstance(dag_state, dict):
            raise store.StoreError("CORRUPT_DAG_STATE", f"Invalid DAG state root in {path}")

        known_ids = {
            str(s.get("id") or "").strip()
            for s in (dag_state.get("slices") or [])
            if isinstance(s, dict) and s.get("id")
        } | set((dag_state.get("slice_status") or {}).keys())
        if sid not in known_ids:
            raise store.StoreError("UNKNOWN_DAG_SLICE", f"Slice {sid!r} is not part of DAG {safe_id!r}")

        now = store.utc_now_iso()
        status_map = dag_state.setdefault("slice_status", {})
        rec = dict(status_map.get(sid) or {})
        rec["status"] = norm_status
        rec["updated_at"] = now
        if branch is not None:
            rec["branch"] = branch
        if worktree is not None:
            rec["worktree"] = worktree
        if commit_sha is not None:
            rec["commit_sha"] = commit_sha
        if error is not None:
            rec["error"] = error
        if extra:
            for k, v in extra.items():
                rec[k] = v
        status_map[sid] = rec

        overall, ready = _compute_dag_rollup(dag_state)
        dag_state["status"] = overall
        dag_state["ready_slices"] = ready
        dag_state["updated_at"] = now
        store.atomic_json(path, dag_state)
        return dag_state


def _load_dag_spec_file(spec_path: str) -> dict[str, Any]:
    data = json.loads(Path(spec_path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{spec_path}: DAG spec must be a JSON object")
    return data


def _build_cli() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="devloop.dag", description="Multi-slice DAG planner & campaign tracker.")
    ap.add_argument("--repo", default=".", help="Repository path (default: cwd).")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_val = sub.add_parser("validate", help="Validate a DAG spec JSON file.")
    p_val.add_argument("spec", help="Path to DAG spec JSON.")
    p_val.add_argument("--max-files", type=int, default=15, help="Max files per slice.")
    p_val.add_argument("--max-diff-kb", type=int, default=30, help="Max diff KB per slice.")

    p_plan = sub.add_parser("plan", help="Compute topological execution waves for a DAG spec.")
    p_plan.add_argument("spec", help="Path to DAG spec JSON.")

    p_briefs = sub.add_parser("briefs", help="Emit self-contained worker briefs for /swarm or Paseo.")
    p_briefs.add_argument("spec", help="Path to DAG spec JSON.")

    p_init = sub.add_parser("init", help="Initialize and persist DAG campaign state off-tree.")
    p_init.add_argument("spec", help="Path to DAG spec JSON.")

    p_st = sub.add_parser("status", help="Show persisted DAG campaign state.")
    p_st.add_argument("dag_id", help="DAG campaign identifier.")

    p_upd = sub.add_parser("update", help="Update a slice's status inside a DAG campaign.")
    p_upd.add_argument("dag_id", help="DAG campaign identifier.")
    p_upd.add_argument("slice_id", help="Slice ID.")
    p_upd.add_argument("status", help="New status (PENDING|RUNNING|VERIFIED|DONE|FAILED|ABORTED|SKIPPED).")
    p_upd.add_argument("--branch", default=None)
    p_upd.add_argument("--worktree", default=None)
    p_upd.add_argument("--commit-sha", default=None)
    p_upd.add_argument("--error", default=None)
    return ap


def main(argv: list[str] | None = None) -> int:
    args = _build_cli().parse_args(argv)
    repo = Path(args.repo)
    if args.cmd == "validate":
        spec = _load_dag_spec_file(args.spec)
        ok, errs = validate_dag(
            spec.get("slices", []),
            max_files_per_slice=args.max_files,
            max_diff_kb=args.max_diff_kb,
        )
        print(json.dumps({"ok": ok, "errors": errs}, indent=2, ensure_ascii=False))
        return 0 if ok else 20
    if args.cmd == "plan":
        spec = _load_dag_spec_file(args.spec)
        waves = plan_waves(spec.get("slices", []))
        print(json.dumps({"waves": [[s["id"] for s in w] for w in waves], "detail": waves}, indent=2, ensure_ascii=False))
        return 0
    if args.cmd == "briefs":
        spec = _load_dag_spec_file(args.spec)
        briefs = emit_swarm_briefs(spec, repo)
        print(json.dumps({"briefs": briefs}, indent=2, ensure_ascii=False))
        return 0
    if args.cmd == "init":
        spec = _load_dag_spec_file(args.spec)
        state = init_dag_state(repo, spec)
        print(json.dumps(state, indent=2, ensure_ascii=False))
        return 0
    if args.cmd == "status":
        state = load_dag_state(repo, args.dag_id)
        if state is None:
            print(json.dumps({"status": "NOT_FOUND", "dag_id": args.dag_id}, indent=2, ensure_ascii=False))
            return 20
        print(json.dumps(state, indent=2, ensure_ascii=False))
        return 0
    state = update_slice_status(
        repo,
        args.dag_id,
        args.slice_id,
        args.status,
        branch=args.branch,
        worktree=args.worktree,
        commit_sha=args.commit_sha,
        error=args.error,
    )
    print(json.dumps(state, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
