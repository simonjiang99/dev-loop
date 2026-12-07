"""Pure quota parsing adapters, canonical normalization, and channel attribution.

Deterministic and side-effect free: stdlib only, zero subprocess, network, or file I/O.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import re
from typing import Any, NamedTuple, Protocol

AGY_QUOTA_PROVIDERS = frozenset({"agy-cli", "agy"})
_ISO_FRAC_RE = re.compile(r"\.(\d+)(?=(?:[+-]\d{2}:\d{2})?$)")
_BAL_PRE = re.compile(r"^([\$¥€£])\s*(-?\d+(?:\.\d+)?)([kKmM])?")
_BAL_SUF = re.compile(r"^(-?\d+(?:\.\d+)?)([kKmM])?\s*(credits?|点|USD|CNY)\b", re.I)


def parse_iso(value: str | None) -> dt.datetime | None:
    if not value or not isinstance(value, str):
        return None
    s = value.strip()
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    s = _ISO_FRAC_RE.sub(lambda m: "." + m.group(1)[:6].ljust(6, "0"), s)
    try:
        p = dt.datetime.fromisoformat(s)
        return p if p.tzinfo else p.replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None


def parse_balance(raw: Any) -> tuple[float | None, str | None]:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        val = float(raw)
        return (val, "default") if math.isfinite(val) else (None, None)
    if not isinstance(raw, str) or not raw.strip():
        return None, None
    t = raw.strip()
    if m := _BAL_PRE.match(t):
        sym, num, suf = m.groups()
        cur = {"$": "USD", "¥": "CNY", "€": "EUR", "£": "GBP"}.get(sym, "default")
    elif m := _BAL_SUF.match(t):
        num, suf, unit = m.groups()
        cur = unit.upper() if unit.lower() in ("usd", "cny") else "credits"
    else:
        return None, None
    mul = 1_000.0 if suf in ("k", "K") else 1_000_000.0 if suf in ("m", "M") else 1.0
    res = float(num) * mul
    return (res, cur) if math.isfinite(res) else (None, None)


def is_agy_auth_error(text: str) -> bool:
    low = text.lower()
    return "authentication required" in low or "not logged into antigravity" in low


def _extract_json_array(raw: str) -> list[Any] | None:
    try:
        obj = json.loads(raw)
        if isinstance(obj, list):
            return obj
    except json.JSONDecodeError:
        pass
    dec = json.JSONDecoder()
    for m in re.finditer(r"(?m)^\[", raw):
        try:
            obj, _ = dec.raw_decode(raw, m.start())
            if isinstance(obj, list):
                return obj
        except json.JSONDecodeError:
            continue
    return None


def _extract_json_object(raw: str) -> dict[str, Any] | None:
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    dec = json.JSONDecoder()
    for m in re.finditer(r"(?m)^\{", raw):
        try:
            obj, _ = dec.raw_decode(raw, m.start())
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            continue
    return None


class QuotaParseContext(NamedTuple):
    provider: str = ""
    kind: str = "subscription"
    requested_targets: tuple[tuple[str, str], ...] = ()


class QuotaParserAdapter(Protocol):
    name: str

    def parse(
        self, raw: str, ctx: QuotaParseContext | None = None,
    ) -> tuple[list[Any] | None, str | None]:
        ...

    def is_non_retryable_error(self, err: str) -> bool:
        ...


class MagpieJsonQuotaAdapter:
    name = "magpie_json"

    def parse(
        self, raw: str, ctx: QuotaParseContext | None = None,
    ) -> tuple[list[Any] | None, str | None]:
        if not isinstance(raw, str):
            return None, "Could not locate JSON array in magpie quota output"
        arr = _extract_json_array(raw)
        if arr is None:
            return None, "Could not locate JSON array in magpie quota output"
        return arr, None

    def is_non_retryable_error(self, err: str) -> bool:
        return False


class AgyUsageJsonQuotaAdapter:
    name = "agy_usage_json"

    def parse(
        self, raw: str, ctx: QuotaParseContext | None = None,
    ) -> tuple[list[dict[str, Any]] | None, str | None]:
        if not isinstance(raw, str) or not raw.strip():
            return None, "Empty agy /usage output"
        obj = _extract_json_object(raw)
        if obj is None:
            if is_agy_auth_error(raw):
                return None, "agy CLI authentication required"
            low = raw.lower()
            if "weekly limit remaining" in low or "five hour limit remaining" in low:
                return None, "Unsupported non-JSON agy /usage output (ambiguous timezone); expected --output-format json"
            return None, "Could not locate JSON object in agy /usage output"
        status = obj.get("status")
        if status is not None and status != "SUCCESS":
            detail = str(obj.get("error") or obj.get("response") or "").strip()[:200]
            return None, f"agy /usage returned status={status!r}" + (f": {detail}" if detail else "")
        cmd = obj.get("command")
        data = cmd.get("data") if isinstance(cmd, dict) and cmd.get("name") == "usage" else None
        groups = data.get("groups") if isinstance(data, dict) else None
        if not isinstance(groups, list) or not groups:
            if is_agy_auth_error(f"{obj.get('response') or ''} {obj.get('error') or ''}"):
                return None, "agy CLI authentication required"
            return None, "Missing command.data.groups in agy /usage output"

        tsv_pct: dict[tuple[str, str], float] = {}
        resp_text = obj.get("response")
        if isinstance(resp_text, str):
            for line in resp_text.splitlines():
                cols = [c.strip() for c in line.split("\t")]
                if len(cols) >= 3 and cols[0] and cols[1] and cols[2].endswith("%"):
                    try:
                        pval = float(cols[2][:-1].strip())
                    except ValueError:
                        return None, f"Invalid TSV percentage {cols[2]!r} in agy /usage response"
                    if not math.isfinite(pval):
                        return None, f"Non-finite TSV percentage {cols[2]!r} in agy /usage response"
                    tsv_pct[(cols[0], cols[1])] = pval

        windows: list[dict[str, Any]] = []
        seen_pools: set[str] = set()
        for grp in groups:
            if not isinstance(grp, dict):
                return None, "Non-object group in agy /usage output"
            gname = str(grp.get("name") or "").strip()
            buckets = grp.get("buckets")
            if not gname or not isinstance(buckets, list) or not buckets:
                return None, f"agy /usage group {gname!r} has no buckets"
            is_gemini_grp = gname.lower() in ("gemini", "gemini models") or all(
                isinstance(b, dict) and str(b.get("id") or "").strip().lower().startswith("gemini-") for b in buckets
            )
            pool = "Gemini" if is_gemini_grp else gname
            seen_pools.add(pool)
            group_wtypes: set[str] = set()
            for b in buckets:
                if not isinstance(b, dict):
                    return None, f"agy /usage group {gname!r} has non-object bucket"
                bname = str(b.get("name") or "").strip()
                wraw = str(b.get("window") or "").strip().lower()
                bid = str(b.get("id") or "").strip().lower()
                low_bname = bname.lower()
                if wraw in ("5h", "5_hour", "5-hour") or "5 hour" in low_bname or "five hour" in low_bname or bid.endswith("-5h"):
                    w_name, w_kind = "5 hours", "5h"
                elif wraw in ("weekly", "7d", "7_day", "7-day") or "week" in low_bname or "7 day" in low_bname or bid.endswith("-weekly"):
                    w_name, w_kind = "7 days", "7d"
                else:
                    return None, f"agy /usage group {gname!r} has unrecognized window {wraw or bname!r}"
                if w_kind in group_wtypes:
                    return None, f"agy /usage group {gname!r} has duplicate {w_kind} bucket"
                group_wtypes.add(w_kind)
                w_entry: dict[str, Any] = {"name": w_name, "pool": pool}
                if b.get("unlimited") is True:
                    w_entry["unlimited"] = True
                else:
                    if "remaining_fraction" in b and b["remaining_fraction"] is not None:
                        rf = b["remaining_fraction"]
                        if isinstance(rf, bool) or not isinstance(rf, (int, float)) or not math.isfinite(float(rf)) or not (0.0 <= float(rf) <= 1.0):
                            return None, f"agy /usage {gname}/{bname}: invalid remaining_fraction={rf!r}"
                        rem = float(rf) * 100.0
                    else:
                        if not (bname and (wraw or bid)):
                            return None, f"agy /usage {gname}: missing remaining_fraction on untyped bucket"
                        tpct = tsv_pct.get((gname, bname))
                        if tpct is not None and tpct > 0.0:
                            return None, f"agy /usage {gname}/{bname}: missing remaining_fraction conflicts with TSV {tpct}%"
                        rem = 0.0
                    w_entry["remaining"] = rem
                    w_entry["used"] = max(0.0, 100.0 - rem)
                    rt = b.get("reset_time")
                    if rt is not None and rt != "":
                        if not isinstance(rt, str):
                            return None, f"agy /usage {gname}/{bname}: non-string reset_time={rt!r}"
                        pdt = parse_iso(rt)
                        if pdt is None:
                            return None, f"agy /usage {gname}/{bname}: invalid reset_time={rt!r}"
                        if pdt.year > 1970:
                            w_entry["resetsAt"] = pdt.isoformat()
                windows.append(w_entry)
            if group_wtypes != {"5h", "7d"}:
                return None, f"agy /usage group {gname!r} missing required window(s): got {sorted(group_wtypes)}"
        if "Gemini" not in seen_pools:
            return None, "agy /usage output missing Gemini pool"

        if ctx and ctx.requested_targets:
            targets = list(dict.fromkeys(ctx.requested_targets))
        else:
            def_prov = ctx.provider if (ctx and ctx.provider) else "agy-cli"
            def_kind = ctx.kind if (ctx and ctx.kind) else "subscription"
            targets = [(def_prov, def_kind)]
        return [
            {
                "provider": prov,
                "name": "Antigravity CLI",
                "kind": kind,
                "windows": json.loads(json.dumps(windows)),
                "singleton_login": True,
                "_agy_global_cli": True,
            }
            for prov, kind in targets
        ], None

    def is_non_retryable_error(self, err: str) -> bool:
        return is_agy_auth_error(err)


class CanonicalQuotaAdapter:
    name = "canonical_json"

    def parse(
        self, raw: str, ctx: QuotaParseContext | None = None,
    ) -> tuple[list[dict[str, Any]] | None, str | None]:
        if not isinstance(raw, str) or not raw.strip():
            return None, "Empty canonical quota output"
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            return None, f"Invalid canonical quota JSON: {exc.msg}"
        if isinstance(parsed, dict):
            items: list[Any] = [parsed]
        elif isinstance(parsed, list):
            items = parsed
        else:
            return None, "Canonical quota JSON must be an object or array"

        if ctx and ctx.requested_targets:
            uniq_targets = list(dict.fromkeys((p, k) for p, k in ctx.requested_targets if p and k))
        elif ctx and ctx.provider:
            uniq_targets = [(ctx.provider, ctx.kind or "subscription")]
        else:
            uniq_targets = []

        out: list[dict[str, Any]] = []
        for idx, it in enumerate(items):
            if not isinstance(it, dict):
                return None, f"Canonical quota entry #{idx} is not an object"
            raw_prov = it.get("provider")
            raw_kind = it.get("kind")
            has_prov = isinstance(raw_prov, str) and bool(raw_prov.strip())
            has_kind = isinstance(raw_kind, str) and bool(raw_kind.strip())
            if not has_prov or not has_kind:
                if len(uniq_targets) != 1:
                    return None, "Ambiguous canonical quota entry missing provider or kind across multiple targets"
                t_prov, t_kind = uniq_targets[0]
                prov = raw_prov.strip() if has_prov else t_prov
                kind = raw_kind.strip() if has_kind else t_kind
            else:
                prov = raw_prov.strip()
                kind = raw_kind.strip()

            entry = dict(it)
            entry["provider"] = prov
            entry["kind"] = kind
            if "user" in entry and entry["user"] is not None:
                if not isinstance(entry["user"], str) or not entry["user"].strip():
                    return None, f"Invalid user field in canonical quota entry for {prov!r}"
                entry["user"] = entry["user"].strip()
            if "balance" in entry and isinstance(entry["balance"], (int, float)) and not isinstance(entry["balance"], bool):
                if not math.isfinite(float(entry["balance"])):
                    return None, f"Non-finite numeric balance in canonical quota entry for {prov!r}"
            if "windows" in entry and entry["windows"] is not None:
                if not isinstance(entry["windows"], list):
                    return None, f"Non-list windows in canonical quota entry for {prov!r}"
                for w in entry["windows"]:
                    if not isinstance(w, dict):
                        return None, f"Non-object window in canonical quota entry for {prov!r}"
                    if w.get("unlimited") is not True and "remaining" in w:
                        rem = w["remaining"]
                        if isinstance(rem, bool) or not isinstance(rem, (int, float)) or not math.isfinite(float(rem)) or not (0.0 <= float(rem) <= 100.0):
                            return None, f"Invalid remaining={rem!r} in canonical quota entry for {prov!r}"
            out.append(entry)
        return out, None

    def is_non_retryable_error(self, err: str) -> bool:
        return False


_PARSER_ADAPTERS: dict[str, QuotaParserAdapter] = {
    "magpie_json": MagpieJsonQuotaAdapter(),
    "agy_usage_json": AgyUsageJsonQuotaAdapter(),
    "canonical_json": CanonicalQuotaAdapter(),
}


def get_parser_adapter(name: str) -> QuotaParserAdapter | None:
    if not isinstance(name, str) or not name.strip():
        return None
    return _PARSER_ADAPTERS.get(name.strip())
