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
    if signal == "repeated_tool_error":
        repeated = [(cnt, sig) for sig, cnt in error_counts.items() if cnt >= 2]
        if repeated:
            repeated.sort(key=lambda pair: (-pair[0], pair[1]))
            record["error_signature"] = repeated[0][1]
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


def _normalize_repo_path(raw: object) -> str:
    if raw is None:
        return ""
    s = os.fspath(raw) if isinstance(raw, os.PathLike) else str(raw)
    cleaned = s.strip()
    if not cleaned:
        return ""
    return os.path.realpath(os.path.abspath(os.path.expanduser(cleaned)))


def _resolve_git_common_dir(repo_root: str) -> str | None:
    """Resolve `<git-common-dir>` purely from `.git` metadata (zero subprocesses)."""
    if not repo_root:
        return None
    dot_git = os.path.join(repo_root, ".git")
    if os.path.isdir(dot_git):
        return os.path.realpath(dot_git)
    if not os.path.isfile(dot_git):
        return None
    try:
        with open(dot_git, "r", encoding="utf-8") as fh:
            raw = fh.read().strip()
    except OSError:
        return None
    if not raw.startswith("gitdir:"):
        return None
    gitdir_raw = raw[len("gitdir:"):].strip()
    gitdir = gitdir_raw if os.path.isabs(gitdir_raw) else os.path.normpath(os.path.join(repo_root, gitdir_raw))
    commondir_file = os.path.join(gitdir, "commondir")
    if os.path.isfile(commondir_file):
        try:
            with open(commondir_file, "r", encoding="utf-8") as fh:
                rel = fh.read().strip()
            if rel:
                common = rel if os.path.isabs(rel) else os.path.normpath(os.path.join(gitdir, rel))
                return os.path.realpath(common)
        except OSError:
            return os.path.realpath(gitdir)
    return os.path.realpath(gitdir)


def default_runbook_path(repo_root: str | os.PathLike[str] | None, *, in_tree: bool = False) -> str:
    """Return default runbook path (off-tree `<git-common-dir>/dev-loop/v5/runbook.json` or `.devloop/runbook.json`)."""
    norm_repo = _normalize_repo_path(repo_root)
    if not norm_repo:
        return os.path.abspath(os.path.expanduser("~/.local/state/devloop/runbook.json"))
    if in_tree:
        return os.path.join(norm_repo, ".devloop", "runbook.json")
    common = _resolve_git_common_dir(norm_repo)
    if common:
        return os.path.join(common, "dev-loop", "v5", "runbook.json")
    return os.path.join(norm_repo, ".devloop", "runbook.json")


def _normalize_lesson_signature(record: dict[str, object]) -> str:
    signal = _clean_str(record.get("signal")) or "unknown"
    raw = (
        _clean_str(record.get("error_signature"))
        or _clean_str(record.get("error_sig"))
        or _clean_str(record.get("user_text"))
    )
    if not raw:
        return f"{signal}:empty"
    if signal == "repeated_tool_error":
        sig = normalize_error_signature(raw)
        if sig:
            return sig
    sig = _ISO_TS_RE.sub("<ts>", raw)
    sig = _UUID_RE.sub("<uuid>", sig)
    sig = _HEX_RE.sub("<hex>", sig)
    return _norm_ws(sig).lower().rstrip(".,!?;:。！？；：")[:160]


def _proposal_id(source: str, kind: str, repo: str, signature: str) -> str:
    import hashlib

    digest = hashlib.sha256(f"{source}|{kind}|{repo}|{signature}".encode("utf-8")).hexdigest()[:10]
    return f"prop-{digest}"


def _classify_lesson_proposal(signal: str, signature: str, examples: list[str]) -> tuple[str, str]:
    blob = (signature + " " + " ".join(examples)).lower()
    boundary_keys = (
        "http://", "https://", "webhook", "boundary", "endpoint", "payment",
        "crawler", "schema drift", "contract", "api response", "502", "503",
        "401", "403", "cors", "live api", "vcr", "external api", "docker",
        "sandbox", "接口", "回调", "支付", "契约",
    )
    if any(k in blob for k in boundary_keys):
        return (
            "boundary_probe",
            "Add a Tier 3 boundary check in `.devloop/manifest.json` (`boundaries`) with a VCR golden schema fixture.",
        )

    lint_keys = (
        "lint", "lint_repo", "ruff", "eslint", "flake8", "mypy", "pyright",
        "typecheck", "type error", "py39", "python 3.9", "tomllib", "noqa",
        "type: ignore", "bare except", "hardcode", "syntaxerror", "syntax error",
        "format", "unused import", "protected", "规范", "格式", "语法", "类型",
    )
    if any(k in blob for k in lint_keys):
        return (
            "lint_rule",
            "Encode this recurring invariant as a deterministic rule in `scripts/lint_repo.py` or repository linter config.",
        )

    verify_keys = (
        "pytest", "unittest", "vitest", "jest", "playwright", "compileall",
        "verify", "gate", "build failed", "test failed", "assertionerror",
        "modulenotfounderror", "importerror", "exit:", "e2e", "单测", "测试", "构建", "验证",
    )
    if any(k in blob for k in verify_keys):
        return (
            "manifest_verify",
            "Add or narrow a covered `verify` / `gate` command in `.devloop/manifest.json` to catch this automatically.",
        )

    roles_keys = (
        "reviewer", "review timeout", "idle_timeout", "quota", "roles.json",
        "strict waiver", "waiver", "partial_quorum", "审查", "配额", "超时",
    )
    if any(k in blob for k in roles_keys):
        return (
            "roles_tuning",
            "Tune reviewer timeouts, model fallback order, or strict policy in `roles.json`.",
        )

    if signal == "repeated_tool_error":
        return (
            "manifest_verify",
            "Promote this recurring tool error into an automated check in `.devloop/manifest.json`.",
        )
    return (
        "runbook_note",
        "Persist this recurring quirk/preference in the repo runbook so future slices follow it automatically.",
    )


def _read_jsonl_records(path: str | None) -> list[dict[str, object]]:
    if not path or not os.path.isfile(path):
        return []
    rows: list[dict[str, object]] = []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    obj = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    rows.append(obj)
    except OSError:
        return []
    return rows


def _read_slice_decision_waivers(git_common_dir: str | None) -> list[dict[str, object]]:
    """Read real approval/waiver records from `<git-common-dir>/dev-loop/v5/slices/*/decisions.jsonl`."""
    if not git_common_dir:
        return []
    slices_dir = os.path.join(git_common_dir, "dev-loop", "v5", "slices")
    if not os.path.isdir(slices_dir):
        return []
    out: list[dict[str, object]] = []
    try:
        entries = sorted(os.listdir(slices_dir))
    except OSError:
        return []
    for name in entries:
        dpath = os.path.join(slices_dir, name, "decisions.jsonl")
        if not os.path.isfile(dpath):
            continue
        for rec in _read_jsonl_records(dpath):
            kind = _clean_str(rec.get("kind")).lower()
            if kind in ("review", "strict_blocker", "protect", "suppression", "budget") and _clean_str(rec.get("user_said")):
                out.append(rec)
    return out


def _analyze_stats_jsonl(
    stats_path: str | None,
    repo_label: str,
    *,
    min_occurrences: int,
    slow_reviewer_s: float,
    decision_waivers: list[dict[str, object]] | None = None,
) -> tuple[dict[str, object], list[dict[str, object]]]:
    summary: dict[str, object] = {
        "total_rows": 0,
        "slice_rows": 0,
        "reviewer_rows": 0,
        "failing_reviewers": {},
        "slow_reviewers": {},
        "high_verify_run_slices": [],
        "strict_waivers": 0,
        "strict_aborts": 0,
    }
    proposals: list[dict[str, object]] = []
    rows = _read_jsonl_records(stats_path)
    extra_waivers = list(decision_waivers or [])
    if not rows and not extra_waivers:
        return summary, proposals

    fail_by_rev: dict[str, list[dict[str, object]]] = {}
    slow_by_rev: dict[str, list[float]] = {}
    noisy_by_rev: dict[str, int] = {}
    high_verify_slices: list[dict[str, object]] = []
    strict_waiver_slices: list[str] = []
    seen_waiver_keys: set[tuple[str, str, str]] = set()
    strict_abort_slices: list[str] = []
    total_rows = 0
    slice_rows = 0
    reviewer_rows = 0

    for row in rows:
        total_rows += 1
        rtype = _clean_str(row.get("row"))

        if rtype == "reviewer":
            reviewer_rows += 1
            fam = _clean_str(row.get("family")) or "unknown"
            model = _clean_str(row.get("model"))
            rev_key = f"{fam}/{model}" if model else fam
            st = _clean_str(row.get("status")).upper()
            if st and st != "OK":
                fail_by_rev.setdefault(rev_key, []).append({
                    "slice_id": _clean_str(row.get("slice_id")),
                    "status": st,
                })
            elapsed = row.get("elapsed_s")
            if isinstance(elapsed, (int, float)) and not isinstance(elapsed, bool) and float(elapsed) >= slow_reviewer_s:
                slow_by_rev.setdefault(rev_key, []).append(float(elapsed))
            raised = row.get("raised")
            fixed = row.get("fixed")
            if _is_int(raised) and _is_int(fixed) and raised >= 5 and fixed == 0:
                noisy_by_rev[rev_key] = noisy_by_rev.get(rev_key, 0) + 1
            continue

        if rtype in ("waiver", "approval") or _clean_str(row.get("kind")) in ("review", "strict_blocker", "protect", "suppression"):
            prof = _clean_str(row.get("profile")).lower()
            kind = _clean_str(row.get("kind")).lower()
            if prof == "strict" or kind in ("review", "strict_blocker") or bool(row.get("strict_waiver")):
                sid = _clean_str(row.get("slice_id")) or _clean_str(row.get("target")) or "waiver"
                wkey = (sid, kind or "review", _clean_str(row.get("target")))
                seen_waiver_keys.add(wkey)
                strict_waiver_slices.append(sid)
            continue

        if rtype == "slice":
            slice_rows += 1
            sid = _clean_str(row.get("slice_id")) or f"slice-{slice_rows}"
            vruns = row.get("verify_runs")
            if _is_int(vruns) and vruns >= 3:
                high_verify_slices.append({"slice_id": sid, "verify_runs": vruns})
            prof = _clean_str(row.get("profile")).lower()
            term = _clean_str(row.get("terminal_state")).upper()
            waived_flag = bool(
                row.get("strict_waiver")
                or row.get("review_waived")
                or row.get("waived")
                or (isinstance(row.get("waivers"), list) and len(row["waivers"]) > 0)
                or (isinstance(row.get("approvals"), list) and len(row["approvals"]) > 0)
            )
            if prof == "strict" and waived_flag:
                seen_waiver_keys.add((sid, "slice", ""))
                strict_waiver_slices.append(sid)
            if prof == "strict" and term == "ABORTED":
                strict_abort_slices.append(sid)

    for wrec in extra_waivers:
        kind = _clean_str(wrec.get("kind")).lower()
        if kind not in ("review", "strict_blocker"):
            continue
        sid = _clean_str(wrec.get("slice_id")) or _clean_str(wrec.get("target")) or "waiver"
        target = _clean_str(wrec.get("target"))
        wkey = (sid, kind, target)
        if wkey in seen_waiver_keys or (sid, "slice", "") in seen_waiver_keys:
            continue
        seen_waiver_keys.add(wkey)
        strict_waiver_slices.append(f"{sid}:{kind}:{target}" if target else sid)

    summary["total_rows"] = total_rows
    summary["slice_rows"] = slice_rows
    summary["reviewer_rows"] = reviewer_rows
    summary["failing_reviewers"] = {k: len(v) for k, v in sorted(fail_by_rev.items())}
    summary["slow_reviewers"] = {
        k: {"count": len(v), "max_s": round(max(v), 1), "avg_s": round(sum(v) / len(v), 1)}
        for k, v in sorted(slow_by_rev.items())
    }
    summary["high_verify_run_slices"] = high_verify_slices
    summary["strict_waivers"] = len(strict_waiver_slices)
    summary["strict_aborts"] = len(strict_abort_slices)

    for rev_key, fails in sorted(fail_by_rev.items()):
        if len(fails) >= min_occurrences:
            statuses = sorted({str(f["status"]) for f in fails})
            sig = f"reviewer_failure:{rev_key}"
            proposals.append({
                "id": _proposal_id("stats_jsonl", "roles_tuning", repo_label, sig),
                "kind": "roles_tuning",
                "source": "stats_jsonl",
                "signal": "failing_reviewer",
                "count": len(fails),
                "signature": sig,
                "summary": f"Reviewer `{rev_key}` failed {len(fails)} times ({', '.join(statuses)}).",
                "action": f"Adjust timeout, CLI args, or reviewer priority for `{rev_key}` in `roles.json`.",
                "examples": [f"{f['slice_id']}:{f['status']}" for f in fails[:3]],
                "repo": repo_label,
            })

    for rev_key, durations in sorted(slow_by_rev.items()):
        if len(durations) >= min_occurrences:
            avg_s = round(sum(durations) / len(durations), 1)
            sig = f"reviewer_slow:{rev_key}"
            proposals.append({
                "id": _proposal_id("stats_jsonl", "roles_tuning", repo_label, sig),
                "kind": "roles_tuning",
                "source": "stats_jsonl",
                "signal": "slow_reviewer",
                "count": len(durations),
                "signature": sig,
                "summary": f"Reviewer `{rev_key}` exceeded {slow_reviewer_s:.0f}s in {len(durations)} rounds (avg {avg_s}s).",
                "action": f"Adjust `primary_timeout_s` / `secondary_timeout_s` or demote `{rev_key}` in `roles.json`.",
                "examples": [f"{round(d, 1)}s" for d in durations[:3]],
                "repo": repo_label,
            })

    for rev_key, cnt in sorted(noisy_by_rev.items()):
        if cnt >= min_occurrences:
            sig = f"reviewer_low_yield:{rev_key}"
            proposals.append({
                "id": _proposal_id("stats_jsonl", "roles_tuning", repo_label, sig),
                "kind": "roles_tuning",
                "source": "stats_jsonl",
                "signal": "noisy_reviewer",
                "count": cnt,
                "signature": sig,
                "summary": f"Reviewer `{rev_key}` raised >=5 findings with 0 adopted in {cnt} rounds.",
                "action": f"Tighten review calibration or adjust weight/order for `{rev_key}` in `roles.json`.",
                "examples": [],
                "repo": repo_label,
            })

    if len(high_verify_slices) >= min_occurrences:
        sig = "repeated_verify_runs"
        proposals.append({
            "id": _proposal_id("stats_jsonl", "manifest_verify", repo_label, sig),
            "kind": "manifest_verify",
            "source": "stats_jsonl",
            "signal": "repeated_verify_runs",
            "count": len(high_verify_slices),
            "signature": sig,
            "summary": f"{len(high_verify_slices)} slices required >=3 verify runs before completion.",
            "action": "Add targeted `covers` globs and fast precheck commands in `.devloop/manifest.json` to enable incremental caching.",
            "examples": [f"{s['slice_id']} ({s['verify_runs']} runs)" for s in high_verify_slices[:3]],
            "repo": repo_label,
        })

    if len(strict_waiver_slices) >= min_occurrences:
        sig = "frequent_strict_waivers"
        proposals.append({
            "id": _proposal_id("stats_jsonl", "roles_tuning", repo_label, sig),
            "kind": "roles_tuning",
            "source": "stats_jsonl",
            "signal": "frequent_strict_waivers",
            "count": len(strict_waiver_slices),
            "signature": sig,
            "summary": f"Strict (L2) waivers occurred {len(strict_waiver_slices)} times.",
            "action": "Audit `protect` / `sensitive_globs` scope and ensure `degrade_strict_on_secondary_failure` is enabled in `roles.json`.",
            "examples": strict_waiver_slices[:3],
            "repo": repo_label,
        })

    if len(strict_abort_slices) >= min_occurrences:
        sig = "frequent_strict_aborts"
        proposals.append({
            "id": _proposal_id("stats_jsonl", "runbook_note", repo_label, sig),
            "kind": "runbook_note",
            "source": "stats_jsonl",
            "signal": "frequent_strict_aborts",
            "count": len(strict_abort_slices),
            "signature": sig,
            "summary": f"{len(strict_abort_slices)} strict (L2) slices ended ABORTED.",
            "action": "Split strict work into smaller DAG slices and run `plan` review before coding; document recurring blockers in runbook.",
            "examples": strict_abort_slices[:3],
            "repo": repo_label,
        })

    return summary, proposals


def write_runbook(digest: dict[str, object], out_path: str | os.PathLike[str]) -> str:
    """Atomically write the compact runbook JSON from a digest payload and return its resolved path."""
    target = os.path.abspath(os.path.expanduser(os.fspath(out_path)))
    runbook = digest.get("runbook")
    if not isinstance(runbook, dict):
        raise ValueError("digest payload missing `runbook` object")
    _write_json_atomic(target, runbook)
    return target


def digest_lessons(
    inbox_path: str | os.PathLike[str] | None,
    repo_root: str | os.PathLike[str] | None,
    stats_path: str | os.PathLike[str] | None = None,
    *,
    min_occurrences: int = 2,
    out_path: str | os.PathLike[str] | None = None,
    slow_reviewer_s: float = 120.0,
) -> dict[str, object]:
    """Aggregate lessons.inbox.jsonl + optional stats.jsonl into grouped signals, Promotion Proposals, and runbook."""
    threshold = max(1, int(min_occurrences))
    resolved_inbox = os.path.abspath(
        os.path.expanduser(
            os.fspath(inbox_path) if inbox_path is not None else (os.environ.get("DEVLOOP_LESSONS_INBOX") or DEFAULT_INBOX_PATH)
        )
    )
    norm_repo = _normalize_repo_path(repo_root)

    common_dir = _resolve_git_common_dir(norm_repo) if norm_repo else None
    resolved_stats: str | None = None
    if stats_path is not None:
        resolved_stats = os.path.abspath(os.path.expanduser(os.fspath(stats_path)))
    elif common_dir:
        cand_stats = os.path.join(common_dir, "dev-loop", "stats.jsonl")
        if os.path.isfile(cand_stats):
            resolved_stats = cand_stats
    decision_waivers = _read_slice_decision_waivers(common_dir)

    clusters: list[dict[str, object]] = []
    exact_index: dict[tuple[str, str, str], int] = {}
    by_signal: dict[str, int] = {}
    matched_records = 0

    for rec in _read_jsonl_records(resolved_inbox):
        rec_repo = _normalize_repo_path(rec.get("repo"))
        if norm_repo and rec_repo != norm_repo and not rec_repo.startswith(norm_repo + os.sep):
            continue

        matched_records += 1
        signal = _clean_str(rec.get("signal")) or "unknown"
        by_signal[signal] = by_signal.get(signal, 0) + 1
        sig = _normalize_lesson_signature(rec)
        bucket_repo = norm_repo or rec_repo or "global"
        user_text = _clean_str(rec.get("user_text"))
        conv_id = _clean_str(rec.get("conversation_id"))
        harness = _clean_str(rec.get("harness"))
        ts = _clean_str(rec.get("ts"))

        key = (bucket_repo, signal, sig)
        cluster_idx = exact_index.get(key)
        if cluster_idx is None:
            for idx, existing in enumerate(clusters):
                if existing["repo"] == bucket_repo and existing["signal"] == signal:
                    if jaccard_3gram(sig, str(existing["signature"])) >= REPHRASE_JACCARD_THRESHOLD:
                        cluster_idx = idx
                        break
        if cluster_idx is None:
            cluster: dict[str, object] = {
                "repo": bucket_repo,
                "signal": signal,
                "signature": sig,
                "count": 1,
                "conversations": [conv_id] if conv_id else [],
                "harnesses": [harness] if harness else [],
                "examples": [user_text] if user_text else [],
                "first_ts": ts,
                "last_ts": ts,
            }
            exact_index[key] = len(clusters)
            clusters.append(cluster)
        else:
            cluster = clusters[cluster_idx]
            cluster["count"] = int(cluster["count"]) + 1
            convs = cluster["conversations"]
            if isinstance(convs, list) and conv_id and conv_id not in convs:
                convs.append(conv_id)
            harns = cluster["harnesses"]
            if isinstance(harns, list) and harness and harness not in harns:
                harns.append(harness)
            ex = cluster["examples"]
            if isinstance(ex, list) and user_text and user_text not in ex and len(ex) < 3:
                ex.append(user_text)
            if ts:
                if not cluster["first_ts"] or ts < str(cluster["first_ts"]):
                    cluster["first_ts"] = ts
                if not cluster["last_ts"] or ts > str(cluster["last_ts"]):
                    cluster["last_ts"] = ts

    clusters.sort(key=lambda c: (-int(c["count"]), str(c["repo"]), str(c["signal"]), str(c["signature"])))

    proposals: list[dict[str, object]] = []
    for cl in clusters:
        cnt = int(cl["count"])
        if cnt < threshold:
            continue
        signal = str(cl["signal"])
        sig = str(cl["signature"])
        repo_label = str(cl["repo"])
        examples = [str(x) for x in (cl.get("examples") or [])] if isinstance(cl.get("examples"), list) else []
        kind, action = _classify_lesson_proposal(signal, sig, examples)
        sample_label = examples[0] if examples else sig
        proposals.append({
            "id": _proposal_id("lessons_inbox", kind, repo_label, f"{signal}:{sig}"),
            "kind": kind,
            "source": "lessons_inbox",
            "signal": signal,
            "count": cnt,
            "signature": sig,
            "summary": f"Recurring `{signal}` ({cnt}x): {sample_label[:120]}",
            "action": action,
            "examples": examples,
            "repo": repo_label,
        })

    stats_summary, stats_proposals = _analyze_stats_jsonl(
        resolved_stats,
        norm_repo or "global",
        min_occurrences=threshold,
        slow_reviewer_s=slow_reviewer_s,
        decision_waivers=decision_waivers,
    )
    proposals.extend(stats_proposals)
    proposals.sort(key=lambda p: (-int(p["count"]), str(p["kind"]), str(p["id"])))

    generated_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    runbook: dict[str, object] = {
        "schema_version": 1,
        "generated_at": generated_at,
        "repo": norm_repo or "global",
        "quirks": [
            {
                "id": p["id"],
                "kind": p["kind"],
                "source": p["source"],
                "signal": p["signal"],
                "count": p["count"],
                "summary": p["summary"],
                "action": p["action"],
            }
            for p in proposals
        ],
    }

    result: dict[str, object] = {
        "schema_version": 1,
        "generated_at": generated_at,
        "repo": norm_repo or "global",
        "inbox_path": resolved_inbox,
        "stats_path": resolved_stats,
        "min_occurrences": threshold,
        "totals": {
            "inbox_records": matched_records,
            "signal_groups": len(clusters),
            "by_signal": by_signal,
            "stats_rows": int(stats_summary.get("total_rows", 0)),
            "proposals": len(proposals),
        },
        "groups": clusters,
        "stats_summary": stats_summary,
        "proposals": proposals,
        "runbook": runbook,
        "runbook_path": None,
    }

    if out_path is not None:
        result["runbook_path"] = write_runbook(result, out_path)

    return result


def _run_digest(argv: list[str]) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        description="Aggregate lessons.inbox.jsonl + stats.jsonl into Promotion Proposals and optional runbook.json."
    )
    parser.add_argument("--digest", action="store_true", help="Run closed-loop lessons & stats digest.")
    parser.add_argument(
        "--inbox",
        default=None,
        metavar="PATH",
        help=f"Path to lessons.inbox.jsonl (default: $DEVLOOP_LESSONS_INBOX or {DEFAULT_INBOX_PATH})",
    )
    parser.add_argument(
        "--repo",
        default=None,
        metavar="PATH",
        help="Repository root to filter inbox records and auto-discover stats.jsonl.",
    )
    parser.add_argument(
        "--stats",
        default=None,
        metavar="PATH",
        help="Optional path to dev-loop stats.jsonl.",
    )
    parser.add_argument(
        "--out",
        default=None,
        metavar="PATH",
        help="Optional output path for compact runbook JSON (pass `auto` for off-tree <git-common-dir>/dev-loop/v5/runbook.json).",
    )
    parser.add_argument(
        "--min-count",
        type=int,
        default=2,
        help="Minimum occurrences required to emit a Promotion Proposal (default: 2).",
    )
    args = parser.parse_args(argv)

    repo_root = derive_repo_root(args.repo) if args.repo else None
    out_target: str | None = args.out
    if out_target == "auto":
        out_target = default_runbook_path(repo_root)

    digest = digest_lessons(
        args.inbox,
        repo_root,
        stats_path=args.stats,
        min_occurrences=args.min_count,
        out_path=out_target,
    )
    print(json.dumps(digest, indent=2, ensure_ascii=False))
    return 0


def _run_installer(argv: list[str]) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        description="Idempotent hook installer and --digest telemetry consumer for devloop lessons_hook.py (or pipe Stop JSON to stdin with no args)."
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
        parser.error("specify at least one of --install-agy, --install-claude, or --install-codex (or --digest)")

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
        if "--digest" in args:
            return _run_digest(args)
        return _run_installer(args)
    return _run_hook_stdin()


if __name__ == "__main__":
    raise SystemExit(main())
