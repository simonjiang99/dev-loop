#!/usr/bin/env python3
"""Tier 3 live boundary contract probe and VCR golden schema validator.

Extracts deterministic structural JSON schemas and string format invariants
(including URL scheme enums) without ever persisting secret or token values.
Runs under Python 3.9+ with stdlib only.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time
from typing import Any
from urllib.parse import urlsplit

EX_TEMPFAIL = 75
TEMPFAIL_EXIT_CODES = frozenset({EX_TEMPFAIL, 6, 7, 28, 35, 52, 56})

_URL_RE = re.compile(r"^([a-zA-Z][a-zA-Z0-9+.-]*)://\S+$")
_ISO_DT_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?$"
)
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_TEMPFAIL_PATTERNS = re.compile(
    r"temporary failure in name resolution"
    r"|could not resolve host"
    r"|name or service not known"
    r"|nodename nor servname provided"
    r"|connection refused"
    r"|connection timed out"
    r"|network is unreachable"
    r"|no route to host"
    r"|enotfound|econnrefused|etimedout|eai_again"
    r"|ex_tempfail"
    r"|missing required env|credentials? not configured|not logged in",
    re.I,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    fd, tmp = tempfile.mkstemp(prefix=".tmp-boundary-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _classify_string(value: str) -> dict[str, Any]:
    """Extract format invariants from a string without retaining its value."""
    s = value.strip()
    if _URL_RE.match(s):
        parsed = urlsplit(s)
        if parsed.scheme:
            return {"type": "string", "format": "url", "url_schemes": [parsed.scheme.lower()]}
    if _ISO_DT_RE.match(s):
        return {"type": "string", "format": "datetime"}
    if _ISO_DATE_RE.match(s):
        return {"type": "string", "format": "date"}
    if _UUID_RE.match(s):
        return {"type": "string", "format": "uuid"}
    return {"type": "string"}


def _merge_same_type(kind: str, nodes: list[dict[str, Any]]) -> dict[str, Any]:
    if len(nodes) == 1:
        return nodes[0]
    if kind in ("null", "boolean", "integer", "number"):
        return {"type": kind}
    if kind == "string":
        formats = sorted({str(n["format"]) for n in nodes if n.get("format")})
        schemes = sorted({str(sc) for n in nodes for sc in (n.get("url_schemes") or [])})
        has_plain = any(
            (not n.get("format") and not n.get("url_schemes") and not n.get("formats"))
            or bool(n.get("allow_plain"))
            for n in nodes
        )
        out: dict[str, Any] = {"type": "string"}
        if len(formats) == 1 and all(n.get("format") == formats[0] for n in nodes) and not has_plain:
            out["format"] = formats[0]
        if schemes and (out.get("format") == "url" or len(formats) > 1 or has_plain):
            out["url_schemes"] = schemes
        if len(formats) > 1 or (formats and has_plain):
            out["formats"] = formats
        if has_plain and (schemes or formats):
            out["allow_plain"] = True
        return out
    if kind == "object":
        all_keys = sorted({k for n in nodes for k in (n.get("properties") or {})})
        req_sets = [
            set(n.get("required_keys") if "required_keys" in n else (n.get("properties") or {}).keys())
            for n in nodes
        ]
        req_keys = sorted(set.intersection(*req_sets)) if req_sets else []
        merged_props: dict[str, Any] = {}
        for key in all_keys:
            prop_nodes = [(n.get("properties") or {})[key] for n in nodes if key in (n.get("properties") or {})]
            merged_props[key] = _merge_schemas(prop_nodes)
        res: dict[str, Any] = {"type": "object", "keys": all_keys, "properties": merged_props}
        if req_keys != all_keys:
            res["required_keys"] = req_keys
        return res
    if kind == "array":
        non_empty_items = [n["items"] for n in nodes if n.get("items") is not None]
        if not non_empty_items:
            return {"type": "array", "empty": True, "items": None}
        return {"type": "array", "empty": False, "items": _merge_schemas(non_empty_items)}
    return nodes[0]


def _merge_schemas(schemas: list[dict[str, Any]]) -> dict[str, Any]:
    flat: list[dict[str, Any]] = []
    for sch in schemas:
        if sch.get("type") == "union":
            flat.extend(v for v in (sch.get("variants") or []) if isinstance(v, dict))
            continue
        flat.append(sch)
    if not flat:
        return {"type": "null"}
    by_type: dict[str, list[dict[str, Any]]] = {}
    for node in flat:
        by_type.setdefault(str(node.get("type") or "unknown"), []).append(node)
    if "integer" in by_type and "number" in by_type:
        by_type["number"].extend(by_type.pop("integer"))
    merged = [_merge_same_type(k, grp) for k, grp in sorted(by_type.items())]
    if len(merged) == 1:
        return merged[0]
    ordered = sorted(merged, key=lambda n: json.dumps(n, sort_keys=True))
    return {"type": "union", "variants": ordered}


def extract_contract_schema(payload: Any) -> dict[str, Any]:
    """Deterministically extract structural JSON schema and format invariants without storing raw values."""
    if payload is None:
        return {"type": "null"}
    if isinstance(payload, bool):
        return {"type": "boolean"}
    if isinstance(payload, int):
        return {"type": "integer"}
    if isinstance(payload, float):
        return {"type": "number"}
    if isinstance(payload, str):
        return _classify_string(payload)
    if isinstance(payload, dict):
        props = {
            str(k): extract_contract_schema(v)
            for k, v in sorted(payload.items(), key=lambda kv: str(kv[0]))
        }
        return {"type": "object", "keys": list(props.keys()), "properties": props}
    if isinstance(payload, list):
        if not payload:
            return {"type": "array", "empty": True, "items": None}
        return {"type": "array", "empty": False, "items": _merge_schemas([extract_contract_schema(el) for el in payload])}
    return {"type": type(payload).__name__}


def _unwrap_schema(schema: dict[str, Any]) -> dict[str, Any]:
    inner = schema.get("contract_schema")
    if isinstance(inner, dict) and "type" in inner:
        return inner
    return schema


def _diff_string_node(live: dict[str, Any], golden: dict[str, Any], path: str) -> list[str]:
    diffs: list[str] = []
    live_schemes = set(live.get("url_schemes") or [])
    golden_schemes = set(golden.get("url_schemes") or [])
    live_fmt = live.get("format")
    golden_fmt = golden.get("format")

    if golden_schemes or live_schemes:
        unexpected = sorted(live_schemes - golden_schemes)
        if unexpected:
            diffs.append(
                f"{path}: unexpected URL scheme(s) {unexpected} in live contract "
                f"(golden allows {sorted(golden_schemes)})"
            )
        if golden_schemes and not live_schemes:
            if golden.get("allow_plain") and not live_fmt:
                return diffs
            diffs.append(
                f"{path}: expected URL with scheme(s) {sorted(golden_schemes)}, got string format {live_fmt!r}"
            )
        return diffs

    golden_formats = set(golden.get("formats") or [])
    if golden_fmt and live_fmt != golden_fmt:
        if not (golden.get("allow_plain") and not live_fmt):
            diffs.append(f"{path}: string format mismatch (live={live_fmt!r}, golden={golden_fmt!r})")
    if not golden_fmt and golden_formats and live_fmt and live_fmt not in golden_formats:
        diffs.append(f"{path}: unexpected string format {live_fmt!r} (golden allows {sorted(golden_formats)})")
    return diffs


def diff_contract_schemas(
    live_schema: dict[str, Any],
    golden_schema: dict[str, Any],
    *,
    path: str = "$",
) -> list[str]:
    """Compare live contract schema against golden schema and return human-readable drift messages."""
    live = _unwrap_schema(live_schema)
    golden = _unwrap_schema(golden_schema)
    live_type = live.get("type")
    golden_type = golden.get("type")

    if golden_type == "union":
        variants = [v for v in (golden.get("variants") or []) if isinstance(v, dict)]
        if live_type == "union":
            diffs: list[str] = []
            for idx, lv in enumerate(live.get("variants") or []):
                if not isinstance(lv, dict):
                    continue
                if not any(not diff_contract_schemas(lv, gv, path=path) for gv in variants):
                    diffs.append(f"{path}: live union variant[{idx}] ({lv.get('type')!r}) not allowed by golden union")
            return diffs
        if any(not diff_contract_schemas(live, gv, path=path) for gv in variants):
            return []
        allowed_types = sorted({str(v.get("type")) for v in variants})
        return [f"{path}: live type {live_type!r} does not match golden union variants {allowed_types}"]

    if live_type == "union":
        diffs = []
        for idx, lv in enumerate(live.get("variants") or []):
            if isinstance(lv, dict):
                diffs.extend(diff_contract_schemas(lv, golden, path=f"{path}|v{idx}"))
        return diffs

    if live_type != golden_type:
        if golden_type == "number" and live_type == "integer":
            return []
        return [f"{path}: type mismatch (live={live_type!r}, golden={golden_type!r})"]

    if live_type == "string":
        return _diff_string_node(live, golden, path)

    if live_type == "object":
        diffs = []
        live_props = live.get("properties") or {}
        golden_props = golden.get("properties") or {}
        live_keys = set(live_props) | set(live.get("keys") or [])
        golden_keys = set(golden_props) | set(golden.get("keys") or [])
        golden_required = set(golden["required_keys"]) if "required_keys" in golden else golden_keys

        for key in sorted(golden_required - live_keys):
            diffs.append(f"{path}.{key}: missing key in live contract (expected by golden)")
        for key in sorted(live_keys - golden_keys):
            diffs.append(f"{path}.{key}: unexpected key in live contract (not in golden)")
        for key in sorted(live_keys & golden_keys):
            if key in live_props and key in golden_props:
                diffs.extend(diff_contract_schemas(live_props[key], golden_props[key], path=f"{path}.{key}"))
        return diffs

    if live_type == "array":
        golden_empty = bool(golden.get("empty"))
        live_empty = bool(live.get("empty"))
        if golden_empty and not live_empty:
            return [f"{path}: live array is non-empty while golden schema recorded empty array"]
        if not golden_empty and live_empty:
            return [f"{path}: live array is empty (cannot validate golden item shape)"]
        if live.get("items") is not None and golden.get("items") is not None:
            return diff_contract_schemas(live["items"], golden["items"], path=f"{path}[]")
        return []

    return []


def load_golden_schema(golden_path: Path) -> tuple[dict[str, Any] | None, str | None]:
    if not golden_path.is_file():
        return None, f"missing golden VCR schema: {golden_path}"
    try:
        raw = json.loads(golden_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"invalid golden VCR schema JSON ({golden_path}): {exc}"
    if not isinstance(raw, dict):
        return None, f"golden VCR schema root must be a JSON object: {golden_path}"
    return _unwrap_schema(raw), None


def save_golden_schema(golden_path: Path, schema: dict[str, Any]) -> Path:
    doc = {
        "schema_version": 1,
        "updated_at": _utc_now_iso(),
        "contract_schema": _unwrap_schema(schema),
    }
    _atomic_write_json(golden_path, doc)
    return golden_path


def validate_mock_against_golden(mock_payload: Any, golden_path: Path) -> dict[str, Any]:
    """Validate a unit-test mock payload against a recorded live VCR golden schema."""
    golden_schema, err = load_golden_schema(golden_path)
    mock_schema = extract_contract_schema(mock_payload)
    if err or golden_schema is None:
        return {
            "ok": False,
            "vcr_fixture": str(golden_path),
            "mock_schema": mock_schema,
            "diffs": [err or "failed to load golden schema"],
        }
    diffs = diff_contract_schemas(mock_schema, golden_schema)
    return {
        "ok": not diffs,
        "vcr_fixture": str(golden_path),
        "mock_schema": mock_schema,
        "golden_schema": golden_schema,
        "diffs": diffs,
    }


def _is_tempfail_output(stderr: str, stdout: str) -> bool:
    combined = f"{stderr}\n{stdout}"
    return bool(_TEMPFAIL_PATTERNS.search(combined))


def run_boundary_probe(
    cmd: str,
    cwd: Path,
    *,
    vcr_fixture: Path | None = None,
    update_golden: bool = False,
    timeout_s: int = 30,
) -> dict[str, Any]:
    """Run read-only boundary probe command and validate JSON stdout against VCR golden schema."""
    if not isinstance(cmd, str) or not cmd.strip():
        return {"ok": False, "exit_code": 1, "status": "invalid_cmd", "error": "probe command must be non-empty", "diffs": []}
    try:
        with tempfile.TemporaryDirectory(prefix="devloop-bound-") as tmp:
            out_path = Path(tmp) / "stdout.txt"
            err_path = Path(tmp) / "stderr.txt"
            with out_path.open("wb") as fo, err_path.open("wb") as fe:
                proc = subprocess.Popen(
                    cmd,
                    shell=True,
                    cwd=str(cwd),
                    stdin=subprocess.DEVNULL,
                    stdout=fo,
                    stderr=fe,
                    start_new_session=True,
                )
            try:
                rc = proc.wait(timeout=timeout_s)
            except subprocess.TimeoutExpired:
                try:
                    pgid = os.getpgid(proc.pid)
                    os.killpg(pgid, signal.SIGTERM)
                except OSError:
                    pgid = None
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and proc.poll() is None:
                    time.sleep(0.1)
                if proc.poll() is None and pgid is not None:
                    try:
                        os.killpg(pgid, signal.SIGKILL)
                    except OSError:
                        pass
                    try:
                        proc.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        pass
                return {
                    "ok": False,
                    "exit_code": EX_TEMPFAIL,
                    "status": "tempfail",
                    "error": f"boundary probe timed out after {timeout_s}s",
                    "diffs": [],
                }
            stdout_txt = out_path.read_text(encoding="utf-8", errors="replace") if out_path.is_file() else ""
            stderr_txt = err_path.read_text(encoding="utf-8", errors="replace") if err_path.is_file() else ""
    except OSError as exc:
        return {
            "ok": False,
            "exit_code": EX_TEMPFAIL,
            "status": "tempfail",
            "error": f"boundary probe execution unavailable: {exc}",
            "diffs": [],
        }

    if rc != 0:
        detail = (stderr_txt or stdout_txt or f"exit code {rc}").strip()
        if rc in TEMPFAIL_EXIT_CODES or _is_tempfail_output(stderr_txt, stdout_txt):
            return {
                "ok": False,
                "exit_code": EX_TEMPFAIL,
                "status": "tempfail",
                "returncode": rc,
                "error": detail[:400],
                "diffs": [],
            }
        return {
            "ok": False,
            "exit_code": 1,
            "status": "probe_failed",
            "returncode": rc,
            "error": detail[:400],
            "diffs": [],
        }

    try:
        payload = json.loads(stdout_txt)
    except json.JSONDecodeError as exc:
        return {
            "ok": False,
            "exit_code": 1,
            "status": "invalid_json",
            "error": f"boundary probe stdout is not valid JSON: {exc}",
            "diffs": [],
        }

    live_schema = extract_contract_schema(payload)
    if vcr_fixture is None:
        return {
            "ok": True,
            "exit_code": 0,
            "status": "ok",
            "schema": live_schema,
            "diffs": [],
        }

    if update_golden:
        save_golden_schema(vcr_fixture, live_schema)
        return {
            "ok": True,
            "exit_code": 0,
            "status": "golden_updated",
            "vcr_fixture": str(vcr_fixture),
            "schema": live_schema,
            "diffs": [],
        }

    golden_schema, err = load_golden_schema(vcr_fixture)
    if err or golden_schema is None:
        return {
            "ok": False,
            "exit_code": 1,
            "status": "missing_golden",
            "vcr_fixture": str(vcr_fixture),
            "schema": live_schema,
            "diffs": [err or "missing golden schema"],
        }

    diffs = diff_contract_schemas(live_schema, golden_schema)
    if diffs:
        return {
            "ok": False,
            "exit_code": 1,
            "status": "drift_detected",
            "vcr_fixture": str(vcr_fixture),
            "schema": live_schema,
            "golden_schema": golden_schema,
            "diffs": diffs,
        }
    return {
        "ok": True,
        "exit_code": 0,
        "status": "ok",
        "vcr_fixture": str(vcr_fixture),
        "schema": live_schema,
        "diffs": [],
    }


def _read_json_arg(raw_path: str) -> Any:
    if raw_path == "-":
        return json.loads(sys.stdin.read())
    return json.loads(Path(raw_path).expanduser().resolve().read_text(encoding="utf-8"))


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="python3 -m devloop.boundary",
        description="Tier 3 live boundary contract probe and VCR golden schema validator.",
    )
    sub = ap.add_subparsers(dest="subcmd", required=True)

    p_probe = sub.add_parser("probe", help="Run read-only boundary probe command and validate against VCR golden schema.")
    p_probe.add_argument("--cmd", required=True, help="Read-only shell command outputting JSON payload to stdout.")
    p_probe.add_argument("--cwd", default=".", help="Working directory (default: .).")
    p_probe.add_argument("--vcr-fixture", default=None, help="Path to VCR golden schema JSON file.")
    p_probe.add_argument("--update-golden", action="store_true", help="Write extracted schema to --vcr-fixture.")
    p_probe.add_argument("--timeout", type=int, default=30, help="Command timeout in seconds (default: 30).")

    p_mock = sub.add_parser("check-mock", help="Validate a mock JSON payload against a recorded VCR golden schema.")
    p_mock.add_argument("--mock", required=True, help="Path to mock JSON file (or `-` for stdin).")
    p_mock.add_argument("--golden", required=True, help="Path to golden VCR schema JSON file.")

    p_ext = sub.add_parser("extract", help="Extract sanitized structural schema from JSON input.")
    p_ext.add_argument("--input", default="-", help="Input JSON path (or `-` for stdin).")

    p_diff = sub.add_parser("diff", help="Diff live contract schema JSON against golden schema JSON.")
    p_diff.add_argument("--live", required=True, help="Live schema or payload JSON path.")
    p_diff.add_argument("--golden", required=True, help="Golden schema JSON path.")
    return ap


def _is_schema_doc(obj: Any) -> bool:
    if not isinstance(obj, dict):
        return False
    if isinstance(obj.get("contract_schema"), dict):
        return True
    kind = obj.get("type")
    if kind in ("null", "boolean", "integer", "number", "string"):
        return set(obj) <= {"type", "format", "formats", "url_schemes", "allow_plain"}
    if kind == "object":
        return isinstance(obj.get("properties"), dict) or isinstance(obj.get("keys"), list)
    if kind == "array":
        return "items" in obj
    if kind == "union":
        return isinstance(obj.get("variants"), list)
    return False


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.subcmd == "probe":
        fixture = Path(args.vcr_fixture).expanduser().resolve() if args.vcr_fixture else None
        res = run_boundary_probe(
            args.cmd,
            Path(args.cwd).expanduser().resolve(),
            vcr_fixture=fixture,
            update_golden=bool(args.update_golden),
            timeout_s=int(args.timeout),
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return int(res["exit_code"])
    try:
        if args.subcmd == "check-mock":
            payload = _read_json_arg(args.mock)
            res = validate_mock_against_golden(payload, Path(args.golden).expanduser().resolve())
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res["ok"] else 1
        if args.subcmd == "extract":
            payload = _read_json_arg(args.input)
            print(json.dumps(extract_contract_schema(payload), ensure_ascii=False, indent=2))
            return 0
        live_obj = _read_json_arg(args.live)
        golden_obj = _read_json_arg(args.golden)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    live_sch = live_obj if _is_schema_doc(live_obj) else extract_contract_schema(live_obj)
    golden_sch = golden_obj if _is_schema_doc(golden_obj) else extract_contract_schema(golden_obj)
    diffs = diff_contract_schemas(live_sch, golden_sch)
    print(json.dumps({"ok": not diffs, "diffs": diffs}, ensure_ascii=False, indent=2))
    return 0 if not diffs else 1


if __name__ == "__main__":
    raise SystemExit(main())
