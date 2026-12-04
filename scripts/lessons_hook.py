#!/usr/bin/env python3
"""Cross-harness, zero-LLM Stop hook for capturing high-precision session lessons.

Supports Antigravity (agy camelCase) and Claude Code / Codex (snake_case) payloads
on stdin, plus an idempotent CLI installer mode (--install-agy, --install-claude,
--install-codex). Python 3.9+ stdlib only; no LLM, network, or subprocess calls.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import sys
import time

DEFAULT_INBOX_PATH = "~/.local/state/devloop/lessons.inbox.jsonl"
DEFAULT_AGY_CONFIG = "~/.gemini/config/hooks.json"
DEFAULT_CLAUDE_CONFIG = "~/.claude/settings.json"
DEFAULT_CODEX_CONFIG = "~/.codex/hooks.json"

AGY_HOOK_NAME = "devloop-lessons"
HOOK_TIMEOUT_SECONDS = 2
MAX_TAIL_BYTES = 65536
MAX_USER_TEXT_CHARS = 200
MAX_RECORDS_PER_SESSION = 3
MAX_REPO_WALK_LEVELS = 6
REPHRASE_MIN_CHARS = 6
REPHRASE_JACCARD_THRESHOLD = 0.5
NGRAM_MAX_INPUT_CHARS = 2000

_DURABLE_ZH_RE = re.compile(r"(?:以后|每次|永远|总是|记住|别再|不要再|说过|又[^\n]{1,16}了)")
_DURABLE_EN_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:always|never|from\s+now\s+on|stop\s+doing|remember\s+to|every\s+time)(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_USER_REQUEST_TAG_RE = re.compile(r"^\s*<USER_REQUEST>\s*|\s*</USER_REQUEST>\s*$")
_INTERRUPT_MARKER_RE = re.compile(r"\[Request interrupted by user[^\]]*\]")
_WS_RE = re.compile(r"\s+")

_EXIT_CODE_NONZERO_RE = re.compile(
    r"(?:command\s+exited\s+with\s+code|process\s+exited\s+with\s+code|exit\s+code:?|exit\s+status)\s+([1-9]\d*)",
    re.IGNORECASE,
)
_EXIT_CODE_ZERO_RE = re.compile(
    r"(?:command\s+exited\s+with\s+code|process\s+exited\s+with\s+code|exit\s+code:?|exit\s+status)\s+0\b",
    re.IGNORECASE,
)
_CODEX_LINE_ERROR_RE = re.compile(
    r"^(?:Error:|Traceback \(most recent call last\):|fatal:|FAILED\b)",
    re.MULTILINE,
)
_EXPLICIT_ERROR_LINE_RE = re.compile(
    r"(?:^|\b)(?:[A-Za-z0-9_]*Error|[A-Za-z0-9_]*Exception|FAILED|fatal:|error:|error\[|"
    r"Encountered error|command not found|No such file|Permission denied|not found|denied)\b",
    re.IGNORECASE,
)
_BOILERPLATE_LINE_RE = re.compile(
    r"^(?:Created At:.*|Completed At:.*|Command exited with code \d+\.?|Process exited with code \d+\.?|"
    r"(?:Error:\s*)?Exit code:?\s*\d+\.?|Command output:|Output:|Script completed|Wall time .*|Traceback \(most recent call last\):)\s*$",
    re.IGNORECASE,
)
_AGY_HEADER_LINE_RE = re.compile(r"^(?:Created At:|Completed At:)\s*")
_ISO_TS_RE = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?")
_UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE)
_HEX_RE = re.compile(r"\b0x[0-9a-f]+\b", re.IGNORECASE)
_CODEX_BOOTSTRAP_PREFIXES = (
    "# AGENTS.md instructions",
    "<environment_context>",
    "<INSTRUCTIONS>",
    "<permissions instructions>",
)


def _is_int(val: object) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _clean_str(val: object) -> str:
    return val.strip() if isinstance(val, str) else ""


def _norm_ws(text: str) -> str:
    return _WS_RE.sub(" ", text).strip()


def _clean_user_text(raw: object) -> str:
    if not isinstance(raw, str):
        return ""
    cleaned = _USER_REQUEST_TAG_RE.sub("", raw).strip()
    if cleaned.startswith("<SYSTEM_MESSAGE>"):
        return ""
    return cleaned


def trim_user_text(text: str, limit: int = MAX_USER_TEXT_CHARS) -> str:
    return _norm_ws(text)[:limit]


def detect_harness(payload: dict[str, object]) -> str | None:
    if "hookEventName" in payload or "conversationId" in payload:
        return "agy"
    if "hook_event_name" in payload or "session_id" in payload:
        return "claude_codex"
    return None


def has_durable_marker(text: str) -> bool:
    if not text:
        return False
    return bool(_DURABLE_ZH_RE.search(text) or _DURABLE_EN_RE.search(text))


def jaccard_3gram(a: str, b: str) -> float:
    na = _norm_ws(a).lower()[:NGRAM_MAX_INPUT_CHARS]
    nb = _norm_ws(b).lower()[:NGRAM_MAX_INPUT_CHARS]
    if len(na) < REPHRASE_MIN_CHARS or len(nb) < REPHRASE_MIN_CHARS:
        return 0.0
    ga = {na[i : i + 3] for i in range(len(na) - 2)}
    gb = {nb[i : i + 3] for i in range(len(nb) - 2)}
    union = len(ga | gb)
    return (len(ga & gb) / union) if union else 0.0


def derive_repo_root(start_dir: str, max_levels: int = MAX_REPO_WALK_LEVELS) -> str:
    cleaned = start_dir.strip()
    if not cleaned:
        return ""
    expanded = os.path.expanduser(cleaned)
    cur = os.path.normpath(expanded) if os.path.isabs(expanded) else os.path.abspath(expanded)
    fallback = cur
    for _ in range(max_levels + 1):
        if os.path.exists(os.path.join(cur, ".git")):
            return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return fallback


def read_tail_text(path: str | None, max_bytes: int = MAX_TAIL_BYTES) -> str:
    if not path:
        return ""
    expanded = os.path.expanduser(path)
    try:
        with open(expanded, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            if size <= 0:
                return ""
            if size <= max_bytes:
                fh.seek(0)
                return fh.read(size).decode("utf-8", errors="replace")
            fh.seek(size - max_bytes)
            raw = fh.read(max_bytes)
            nl = raw.find(b"\n")
            trimmed = raw[nl + 1 :] if nl != -1 else raw
            return trimmed.decode("utf-8", errors="replace")
    except OSError:
        return ""


def _extract_content_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
            continue
        if isinstance(block, dict):
            btype = block.get("type")
            if btype in (None, "text", "input_text", "output_text") and isinstance(block.get("text"), str):
                parts.append(block["text"])
    return "\n".join(parts)


def normalize_error_signature(raw: str) -> str:
    if not raw or not raw.strip():
        return ""
    lines = [
        ln.strip()
        for ln in raw.splitlines()
        if ln.strip() and not _AGY_HEADER_LINE_RE.match(ln.strip())
    ]
    if not lines:
        return ""

    exit_match = _EXIT_CODE_NONZERO_RE.search("\n".join(lines))
    exit_prefix = f"exit:{exit_match.group(1)}" if exit_match else ""

    detail = ""
    fallback_line = ""
    for ln in lines:
        if _BOILERPLATE_LINE_RE.match(ln):
            continue
        if not fallback_line:
            fallback_line = ln
        if _EXPLICIT_ERROR_LINE_RE.search(ln):
            detail = ln
    detail = detail or fallback_line

    sig = f"{exit_prefix} | {detail}" if (exit_prefix and detail) else (exit_prefix or detail)
    sig = _ISO_TS_RE.sub("<ts>", sig)
    sig = _UUID_RE.sub("<uuid>", sig)
    sig = _HEX_RE.sub("<hex>", sig)
    return _norm_ws(sig).lower()[:160]


def _record_user_text(
    raw_text: str,
    hint: int | None,
    user_messages: list[tuple[str, int | None]],
) -> bool:
    cleaned = _clean_user_text(raw_text)
    if not cleaned:
        return False
    interrupted = bool(_INTERRUPT_MARKER_RE.search(cleaned))
    if interrupted:
        cleaned = _INTERRUPT_MARKER_RE.sub("", cleaned).strip()
    if cleaned:
        user_messages.append((cleaned, hint))
    return interrupted


def _record_error_sig(raw_text: str, error_counts: dict[str, int]) -> None:
    sig = normalize_error_signature(raw_text)
    if sig:
        error_counts[sig] = error_counts.get(sig, 0) + 1


def parse_transcript_tail(tail_text: str) -> tuple[list[tuple[str, int | None]], dict[str, int], bool]:
    user_messages: list[tuple[str, int | None]] = []
    error_counts: dict[str, int] = {}
    has_interrupt = False

    for line in tail_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            if _INTERRUPT_MARKER_RE.search(stripped):
                has_interrupt = True
            continue
        if not isinstance(obj, dict):
            continue

        entry_type = obj.get("type")

        # 1. Antigravity USER_INPUT
        if entry_type == "USER_INPUT":
            if obj.get("source") != "SYSTEM" and isinstance(obj.get("content"), str):
                hint = obj.get("step_index") if _is_int(obj.get("step_index")) else None
                if _record_user_text(obj["content"], hint, user_messages):
                    has_interrupt = True
            continue

        # 2. Skip model/system prose entries from error extraction
        if entry_type in ("PLANNER_RESPONSE", "SYSTEM_MESSAGE", "assistant"):
            continue

        # 3. Claude Code "user" entries (either user prompt or tool_result carrier)
        if entry_type == "user":
            msg = obj.get("message")
            content = msg.get("content") if isinstance(msg, dict) else (obj.get("content") or obj.get("text"))
            is_tool_carrier = obj.get("toolUseResult") is not None or (
                isinstance(content, list)
                and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)
            )
            if is_tool_carrier:
                found_block_err = False
                if isinstance(content, list):
                    for block in content:
                        if not isinstance(block, dict):
                            continue
                        btype = block.get("type")
                        if btype == "text" and isinstance(block.get("text"), str):
                            if _INTERRUPT_MARKER_RE.search(block["text"]):
                                has_interrupt = True
                            continue
                        if btype != "tool_result":
                            continue
                        btext = _extract_content_text(block.get("content"))
                        if btext.lstrip().startswith("[Request interrupted by user"):
                            has_interrupt = True
                        if block.get("is_error") is True:
                            _record_error_sig(btext, error_counts)
                            found_block_err = True
                if not found_block_err and isinstance(obj.get("toolUseResult"), str):
                    tur = obj["toolUseResult"]
                    if tur.lstrip().startswith("Error:") or _EXIT_CODE_NONZERO_RE.search(tur):
                        _record_error_sig(tur, error_counts)
                continue

            if obj.get("isMeta") is True:
                continue
            turn_pos = obj.get("turnPosition")
            hint = turn_pos.get("turnIndex") if isinstance(turn_pos, dict) and _is_int(turn_pos.get("turnIndex")) else None
            if _record_user_text(_extract_content_text(content), hint, user_messages):
                has_interrupt = True
            continue

        # 4. Codex response_item entries
        if entry_type == "response_item" and isinstance(obj.get("payload"), dict):
            pl = obj["payload"]
            pl_type = pl.get("type")
            if pl.get("role") == "user":
                text = _extract_content_text(pl.get("content")).strip()
                if text and not text.startswith(_CODEX_BOOTSTRAP_PREFIXES):
                    hint = obj.get("ordinal") if _is_int(obj.get("ordinal")) else None
                    if _record_user_text(text, hint, user_messages):
                        has_interrupt = True
                continue
            if pl_type in ("function_call_output", "custom_tool_call_output"):
                out_text = _extract_content_text(pl.get("output"))
                if out_text and not _EXIT_CODE_ZERO_RE.search(out_text):
                    if _EXIT_CODE_NONZERO_RE.search(out_text) or _CODEX_LINE_ERROR_RE.search(out_text[:500]):
                        _record_error_sig(out_text, error_counts)
            continue

        # 5. Generic user message entries
        if obj.get("role") == "user" or entry_type == "user_message":
            raw_u = _extract_content_text(obj.get("content") if "content" in obj else obj.get("text"))
            hint = next((obj[hk] for hk in ("turn_hint", "turn_index", "turn", "step_index") if _is_int(obj.get(hk))), None)
            if _record_user_text(raw_u, hint, user_messages):
                has_interrupt = True
            continue

        if obj.get("role") in ("assistant", "system"):
            continue

        # 6. AGY & generic tool error entries
        if obj.get("status") == "ERROR":
            err_text = _clean_str(obj.get("error")) or _extract_content_text(obj.get("content"))
            _record_error_sig(err_text, error_counts)
            continue

        if entry_type == "tool_result" and obj.get("is_error") is True:
            err_text = _extract_content_text(obj.get("content")) or _clean_str(obj.get("error"))
            _record_error_sig(err_text, error_counts)
            continue

        if entry_type in ("tool_error", "error") or (
            obj.get("role") == "tool"
            and (
                obj.get("is_error") is True
                or bool(_clean_str(obj.get("error")))
                or (_is_int(obj.get("exit_code")) and obj["exit_code"] != 0)
            )
        ):
            err_text = (
                _clean_str(obj.get("error"))
                or _extract_content_text(obj.get("content"))
                or _extract_content_text(obj.get("output"))
            )
            if _is_int(obj.get("exit_code")) and obj["exit_code"] != 0 and not _EXIT_CODE_NONZERO_RE.search(err_text):
                err_text = f"Exit code {obj['exit_code']}\n{err_text}"
            _record_error_sig(err_text, error_counts)
            continue

        if entry_type == "GENERIC" and isinstance(obj.get("content"), str):
            content_str = obj["content"]
            if _EXIT_CODE_NONZERO_RE.search(content_str) or "Encountered error in step execution:" in content_str:
                _record_error_sig(content_str, error_counts)
            continue

        if isinstance(obj.get("error"), str) and obj["error"].strip():
            _record_error_sig(obj["error"], error_counts)

    return user_messages, error_counts, has_interrupt


def append_inbox_record(inbox_path: str, record: dict[str, object]) -> bool:
    expanded = os.path.expanduser(inbox_path)
    parent = os.path.dirname(expanded)
    if parent:
        os.makedirs(parent, exist_ok=True)

    conv_id = str(record["conversation_id"])
    dedupe_key = (conv_id, str(record["signal"]), str(record["user_text"]))
    serialized = json.dumps(record, ensure_ascii=False) + "\n"

    with open(expanded, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            fh.seek(0)
            session_count = 0
            for line in fh:
                if conv_id not in line:
                    continue
                try:
                    existing = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(existing, dict) or existing.get("conversation_id") != conv_id:
                    continue
                session_count += 1
                if session_count >= MAX_RECORDS_PER_SESSION:
                    return False
                existing_key = (
                    str(existing.get("conversation_id", "")),
                    str(existing.get("signal", "")),
                    str(existing.get("user_text", "")),
                )
                if existing_key == dedupe_key:
                    return False

            fh.seek(0, os.SEEK_END)
            fh.write(serialized)
            fh.flush()
            return True
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _first_nonempty_str(items: object) -> str:
    if not isinstance(items, list):
        return ""
    for item in items:
        if isinstance(item, str) and item.strip():
            return item.strip()
    return ""


def _extract_harness_fields(
    harness: str, payload: dict[str, object]
) -> tuple[str, str | None, str, str, str, int | None]:
    if harness == "agy":
        conv_id = _clean_str(payload.get("conversationId")) or "unknown"
        tpath = _clean_str(payload.get("transcriptPath")) or None
        user_txt = _clean_user_text(payload.get("lastUserInput"))
        cwd = _clean_str(payload.get("cwd")) or _first_nonempty_str(payload.get("workspacePaths"))
        term = _clean_str(payload.get("terminationReason"))
        exec_num = payload.get("executionNum") if _is_int(payload.get("executionNum")) else None
        return conv_id, tpath, user_txt, cwd, term, exec_num

    conv_id = _clean_str(payload.get("session_id")) or "unknown"
    tpath = _clean_str(payload.get("transcript_path")) or None
    raw_prompt = next(
        (payload.get(k) for k in ("last_user_message", "prompt", "user_prompt") if _clean_str(payload.get(k))),
        None,
    )
    user_txt = _clean_user_text(raw_prompt)
    cwd = _clean_str(payload.get("cwd")) or _first_nonempty_str(payload.get("workspace_paths"))
    term = _clean_str(payload.get("termination_reason"))
    return conv_id, tpath, user_txt, cwd, term, None


def _resolve_turn_context(
    payload_user: str,
    user_messages: list[tuple[str, int | None]],
    exec_num: int | None,
) -> tuple[str, str | None, int | None]:
    if not payload_user:
        if not user_messages:
            return "", None, exec_num
        last_text, last_hint = user_messages[-1]
        prev_user = user_messages[-2][0] if len(user_messages) >= 2 else None
        return last_text, prev_user, (last_hint if last_hint is not None else len(user_messages))

    if user_messages and _norm_ws(user_messages[-1][0]) == _norm_ws(payload_user):
        last_hint = user_messages[-1][1]
        prev_user = user_messages[-2][0] if len(user_messages) >= 2 else None
        return payload_user, prev_user, (last_hint if last_hint is not None else len(user_messages))

    if not user_messages:
        return payload_user, None, exec_num
    last_text, last_hint = user_messages[-1]
    next_hint = (last_hint + 1) if last_hint is not None else (len(user_messages) + 1)
    return payload_user, last_text, next_hint


def _pick_signal(
    latest_user: str,
    prev_user: str | None,
    term_reason: str,
    has_interrupt: bool,
    error_counts: dict[str, int],
) -> str | None:
    if has_durable_marker(latest_user):
        return "durable_marker"
    if term_reason.upper() == "USER_CANCELED" or has_interrupt:
        return "user_canceled"
    if prev_user is not None and jaccard_3gram(latest_user, prev_user) >= REPHRASE_JACCARD_THRESHOLD:
        return "rephrased_retry"
    if any(count >= 2 for count in error_counts.values()):
        return "repeated_tool_error"
    return None


def evaluate_payload(payload: dict[str, object]) -> tuple[str | None, dict[str, object] | None]:
    harness = detect_harness(payload)
    if harness is None:
        return None, None
    if bool(payload.get("continuationActive")) or bool(payload.get("stop_hook_active")):
        return harness, None

    conversation_id, transcript_path, payload_user, cwd, term_reason, exec_num = _extract_harness_fields(
        harness, payload
    )

    has_interrupt = False
    if payload_user and _INTERRUPT_MARKER_RE.search(payload_user):
        has_interrupt = True
        payload_user = _INTERRUPT_MARKER_RE.sub("", payload_user).strip()

    tail_text = read_tail_text(transcript_path, MAX_TAIL_BYTES)
    user_messages, error_counts, transcript_interrupt = parse_transcript_tail(tail_text)
    has_interrupt = has_interrupt or transcript_interrupt

    latest_user, prev_user, turn_hint = _resolve_turn_context(payload_user, user_messages, exec_num)
    signal = _pick_signal(latest_user, prev_user, term_reason, has_interrupt, error_counts)
    if signal is None:
        return harness, None

    record: dict[str, object] = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "harness": harness,
        "repo": derive_repo_root(cwd),
        "conversation_id": conversation_id,
        "transcript_path": transcript_path,
        "signal": signal,
        "user_text": trim_user_text(latest_user, MAX_USER_TEXT_CHARS),
        "turn_hint": turn_hint,
    }
    return harness, record


def _build_hook_command(script_path: str) -> str:
    import shlex

    return f"python3 -S {shlex.quote(os.path.abspath(os.path.expanduser(script_path)))}"


def merge_agy_hooks(existing: dict[str, object], command: str) -> dict[str, object]:
    merged: dict[str, object] = json.loads(json.dumps(existing))
    entry = {"type": "command", "command": command, "timeout": HOOK_TIMEOUT_SECONDS}
    current = merged.get(AGY_HOOK_NAME)
    if isinstance(current, dict):
        current["Stop"] = [entry]
        return merged
    merged[AGY_HOOK_NAME] = {"Stop": [entry]}
    return merged


def merge_claude_codex_hooks(existing: dict[str, object], command: str) -> dict[str, object]:
    merged: dict[str, object] = json.loads(json.dumps(existing))
    entry = {"type": "command", "command": command, "timeout": HOOK_TIMEOUT_SECONDS}

    hooks = merged.get("hooks")
    if not isinstance(hooks, dict):
        hooks = {}
        merged["hooks"] = hooks

    stop_list = hooks.get("Stop")
    if not isinstance(stop_list, list):
        stop_list = []
        hooks["Stop"] = stop_list

    for idx, item in enumerate(stop_list):
        if not isinstance(item, dict):
            continue
        nested = item.get("hooks")
        if isinstance(nested, list):
            for h_idx, handler in enumerate(nested):
                if isinstance(handler, dict) and "lessons_hook.py" in str(handler.get("command", "")):
                    nested[h_idx] = entry
                    return merged
            continue
        if "lessons_hook.py" in str(item.get("command", "")):
            stop_list[idx] = {"hooks": [entry]}
            return merged

    stop_list.append({"hooks": [entry]})
    return merged


def _write_json_atomic(path: str, data: dict[str, object]) -> None:
    import tempfile

    expanded = os.path.abspath(os.path.expanduser(path))
    parent = os.path.dirname(expanded)
    if parent:
        os.makedirs(parent, exist_ok=True)
    orig_mode = os.stat(expanded).st_mode if os.path.exists(expanded) else None
    serialized = json.dumps(data, indent=2, ensure_ascii=False) + "\n"

    fd, tmp_path = tempfile.mkstemp(prefix=".lessons_hook.", suffix=".tmp", dir=parent or ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(serialized)
        if orig_mode is not None:
            os.chmod(tmp_path, orig_mode)
        os.replace(tmp_path, expanded)
    except Exception:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


def install_hook_config(target_kind: str, config_path: str, script_path: str, *, dry_run: bool = False) -> dict[str, object]:
    expanded = os.path.abspath(os.path.expanduser(config_path))
    existing: dict[str, object] = {}
    if os.path.exists(expanded):
        with open(expanded, "r", encoding="utf-8") as fh:
            loaded = json.load(fh)
        if not isinstance(loaded, dict):
            raise ValueError(f"{expanded}: root JSON must be an object")
        existing = loaded

    command = _build_hook_command(script_path)
    merged = merge_agy_hooks(existing, command) if target_kind == "agy" else merge_claude_codex_hooks(existing, command)

    if not dry_run:
        _write_json_atomic(expanded, merged)
    return merged


def _run_installer(argv: list[str]) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        description="Idempotent hook installer for devloop lessons_hook.py (or pipe Stop JSON to stdin with no args)."
    )
    parser.add_argument(
        "--install-agy",
        nargs="?",
        const=DEFAULT_AGY_CONFIG,
        default=None,
        metavar="PATH",
        help=f"Install/merge into agy hooks.json (default: {DEFAULT_AGY_CONFIG})",
    )
    parser.add_argument(
        "--install-claude",
        nargs="?",
        const=DEFAULT_CLAUDE_CONFIG,
        default=None,
        metavar="PATH",
        help=f"Install/merge into Claude settings.json (default: {DEFAULT_CLAUDE_CONFIG})",
    )
    parser.add_argument(
        "--install-codex",
        nargs="?",
        const=DEFAULT_CODEX_CONFIG,
        default=None,
        metavar="PATH",
        help=f"Install/merge into Codex hooks.json (default: {DEFAULT_CODEX_CONFIG})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print resulting merged JSON without modifying files on disk",
    )
    parser.add_argument(
        "--script-path",
        default=os.path.abspath(__file__),
        help="Absolute path to scripts/lessons_hook.py for the generated hook command",
    )
    args = parser.parse_args(argv)

    targets: list[tuple[str, str]] = []
    if args.install_agy is not None:
        targets.append(("agy", args.install_agy))
    if args.install_claude is not None:
        targets.append(("claude", args.install_claude))
    if args.install_codex is not None:
        targets.append(("codex", args.install_codex))

    if not targets:
        parser.error("specify at least one of --install-agy, --install-claude, or --install-codex")

    results: dict[str, object] = {}
    for kind, path in targets:
        try:
            merged = install_hook_config(kind, path, args.script_path, dry_run=args.dry_run)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            print(f"ERROR ({kind} -> {path}): {exc}", file=sys.stderr)
            return 1
        results[kind] = {
            "path": os.path.abspath(os.path.expanduser(path)),
            "dry_run": args.dry_run,
            "config": merged,
        }

    print(json.dumps(results, indent=2, ensure_ascii=False))
    return 0


def _run_hook_stdin() -> int:
    harness: str | None = None
    try:
        raw_stdin = sys.stdin.read()
        if raw_stdin.strip():
            payload = json.loads(raw_stdin)
            if isinstance(payload, dict):
                harness, record = evaluate_payload(payload)
                if record is not None:
                    target_inbox = os.environ.get("DEVLOOP_LESSONS_INBOX") or DEFAULT_INBOX_PATH
                    append_inbox_record(target_inbox, record)
    except Exception as exc:
        if os.environ.get("DEVLOOP_LESSONS_DEBUG"):
            sys.stderr.write(f"lessons_hook fail-open: {type(exc).__name__}: {exc}\n")

    if harness != "claude_codex":
        sys.stdout.write("{}\n")
        sys.stdout.flush()
    return 0


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args:
        return _run_installer(args)
    return _run_hook_stdin()


if __name__ == "__main__":
    raise SystemExit(main())
