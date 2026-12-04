from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS_DIR.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import lessons_hook

HOOK_SCRIPT = SCRIPTS_DIR / "lessons_hook.py"


def _run_hook(
    payload_raw: str,
    inbox_path: Path,
    *,
    python_exe: str = sys.executable,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["DEVLOOP_LESSONS_INBOX"] = str(inbox_path)
    return subprocess.run(
        [python_exe, "-S", str(HOOK_SCRIPT)],
        input=payload_raw,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _read_inbox(inbox_path: Path) -> list[dict[str, object]]:
    if not inbox_path.exists():
        return []
    return [json.loads(line) for line in inbox_path.read_text(encoding="utf-8").splitlines() if line.strip()]


class TestLessonsHookSignals(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.inbox = self.tmp / "state" / "lessons.inbox.jsonl"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_agy_durable_markers_chinese_and_english(self) -> None:
        repo_dir = self.tmp / "myrepo"
        (repo_dir / ".git").mkdir(parents=True)
        nested = repo_dir / "a" / "b" / "c"
        nested.mkdir(parents=True)

        positives = [
            "以后改完代码直接跑单测",
            "每次提交前检查 lint",
            "永远不要修改 protected 文件",
            "总是使用中文回复结论",
            "记住先读文件再改代码",
            "别再自动格式化无关文件",
            "不要再添加多余的 fallback",
            "我之前说过用 Python 3.9 语法",
            "你又忘了跑 lint 了",
            "Always run unit tests before commit",
            "NEVER mock the database layer",
            "From now on keep diffs minimal",
            "Please stop doing unrelated refactors",
            "Remember to check compileall",
            "Every time you touch scripts, run lint_repo",
        ]
        for idx, text in enumerate(positives):
            payload = {
                "hookEventName": "Stop",
                "conversationId": f"conv-dur-{idx}",
                "workspacePaths": [str(repo_dir)],
                "cwd": str(nested),
                "transcriptPath": None,
                "lastUserInput": text,
                "terminationReason": "NO_TOOL_CALL",
                "continuationActive": False,
                "fullyIdle": True,
            }
            res = _run_hook(json.dumps(payload, ensure_ascii=False), self.inbox)
            self.assertEqual(res.returncode, 0, msg=text)
            self.assertEqual(json.loads(res.stdout), {}, msg=text)
            self.assertNotIn("continue", res.stdout)

        records = _read_inbox(self.inbox)
        self.assertEqual(len(records), len(positives))
        first = records[0]
        self.assertEqual(
            set(first.keys()),
            {"ts", "harness", "repo", "conversation_id", "transcript_path", "signal", "user_text", "turn_hint"},
        )
        self.assertEqual(first["harness"], "agy")
        self.assertEqual(first["repo"], str(repo_dir))
        self.assertEqual(first["signal"], "durable_marker")
        self.assertTrue(str(first["ts"]).endswith("Z"))
        self.assertIsNone(first["transcript_path"])
        self.assertEqual(first["user_text"], positives[0])

    def test_negative_chinese_steering_noise_and_english_substrings_produce_zero_records(self) -> None:
        negatives = [
            "不是这个文件",
            "不要改太复杂",
            "别动",
            "别动这里",
            "不对，改一下按钮位置",
            "不是那个接口，换一下参数",
            "不要用这个颜色",
            "Check always_on setting in SKILL.md",
            "Update never_fail flag and nevertheless keep logs",
            "Run whenever the build completes",
            "又了",
        ]
        for idx, text in enumerate(negatives):
            payload = {
                "hookEventName": "Stop",
                "conversationId": f"conv-neg-{idx}",
                "cwd": str(self.tmp),
                "lastUserInput": text,
                "terminationReason": "NO_TOOL_CALL",
                "continuationActive": False,
            }
            res = _run_hook(json.dumps(payload, ensure_ascii=False), self.inbox)
            self.assertEqual(res.returncode, 0, msg=text)
            self.assertEqual(json.loads(res.stdout), {}, msg=text)

        self.assertEqual(_read_inbox(self.inbox), [])

    def test_claude_codex_snake_case_payload_and_empty_stdout(self) -> None:
        worktree = self.tmp / "wt"
        worktree.mkdir()
        (worktree / ".git").write_text("gitdir: /tmp/fake\n", encoding="utf-8")
        sub = worktree / "pkg" / "sub"
        sub.mkdir(parents=True)

        payload = {
            "hook_event_name": "Stop",
            "session_id": "sess-cc-1",
            "cwd": str(sub),
            "transcript_path": None,
            "last_user_message": "Remember to keep Python 3.9 compatibility",
            "stop_hook_active": False,
        }
        res = _run_hook(json.dumps(payload), self.inbox)
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.stdout, "")

        records = _read_inbox(self.inbox)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["harness"], "claude_codex")
        self.assertEqual(records[0]["repo"], str(worktree))
        self.assertEqual(records[0]["conversation_id"], "sess-cc-1")
        self.assertEqual(records[0]["signal"], "durable_marker")

    def test_agy_user_canceled_and_claude_interrupt_marker(self) -> None:
        # 1. agy USER_CANCELED
        agy_payload = {
            "hookEventName": "Stop",
            "conversationId": "conv-cancel-agy",
            "cwd": str(self.tmp),
            "lastUserInput": "重构整个模块结构",
            "terminationReason": "USER_CANCELED",
            "continuationActive": False,
            "executionNum": 2,
        }
        res = _run_hook(json.dumps(agy_payload, ensure_ascii=False), self.inbox)
        self.assertEqual(res.returncode, 0)
        self.assertEqual(json.loads(res.stdout), {})

        # 2. Claude [Request interrupted by user] in tail transcript
        transcript = self.tmp / "claude_interrupt.jsonl"
        transcript.write_text(
            "\n".join([
                json.dumps({
                    "type": "user",
                    "message": {"role": "user", "content": [{"type": "text", "text": "Fix the sidebar width"}]},
                    "turnPosition": {"turnIndex": 4},
                }),
                json.dumps({
                    "type": "user",
                    "message": {"role": "user", "content": [{"type": "text", "text": "[Request interrupted by user]"}]},
                }),
            ]) + "\n",
            encoding="utf-8",
        )
        cc_payload = {
            "hook_event_name": "Stop",
            "session_id": "sess-cancel-cc",
            "cwd": str(self.tmp),
            "transcript_path": str(transcript),
            "stop_hook_active": False,
        }
        res2 = _run_hook(json.dumps(cc_payload), self.inbox)
        self.assertEqual(res2.returncode, 0)
        self.assertEqual(res2.stdout, "")

        records = _read_inbox(self.inbox)
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0]["signal"], "user_canceled")
        self.assertEqual(records[0]["turn_hint"], 2)
        self.assertEqual(records[1]["signal"], "user_canceled")
        self.assertEqual(records[1]["user_text"], "Fix the sidebar width")
        self.assertEqual(records[1]["turn_hint"], 4)

    def test_interrupt_marker_inside_normal_file_read_does_not_false_trigger(self) -> None:
        transcript = self.tmp / "claude_read_source.jsonl"
        transcript.write_text(
            "\n".join([
                json.dumps({
                    "type": "user",
                    "message": {"role": "user", "content": "Inspect lessons_hook.py"},
                }),
                json.dumps({
                    "type": "user",
                    "message": {
                        "role": "user",
                        "content": [{
                            "type": "tool_result",
                            "tool_use_id": "t1",
                            "is_error": False,
                            "content": '12: _MARKER = "[Request interrupted by user]"',
                        }],
                    },
                    "toolUseResult": {"type": "text", "file": {"filePath": "scripts/lessons_hook.py"}},
                }),
            ]) + "\n",
            encoding="utf-8",
        )
        payload = {
            "hook_event_name": "Stop",
            "session_id": "sess-no-false-int",
            "cwd": str(self.tmp),
            "transcript_path": str(transcript),
        }
        res = _run_hook(json.dumps(payload), self.inbox)
        self.assertEqual(res.returncode, 0)
        self.assertEqual(_read_inbox(self.inbox), [])

    def test_rephrased_retry_triggers_and_guards_short_or_self_comparison(self) -> None:
        # 1. Rephrased retry (flushed transcript containing both previous & current turn)
        tr = self.tmp / "agy_rephrase.jsonl"
        tr.write_text(
            "\n".join([
                json.dumps({
                    "step_index": 0,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "content": "<USER_REQUEST>\n帮我把顶部导航栏对齐一下\n</USER_REQUEST>",
                }, ensure_ascii=False),
                json.dumps({
                    "step_index": 5,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "content": "<USER_REQUEST>\n帮我把顶部导航栏重新对齐一下\n</USER_REQUEST>",
                }, ensure_ascii=False),
            ]) + "\n",
            encoding="utf-8",
        )
        payload = {
            "hookEventName": "Stop",
            "conversationId": "conv-rephrase",
            "cwd": str(self.tmp),
            "transcriptPath": str(tr),
            "lastUserInput": "帮我把顶部导航栏重新对齐一下",
            "terminationReason": "NO_TOOL_CALL",
        }
        res = _run_hook(json.dumps(payload, ensure_ascii=False), self.inbox)
        self.assertEqual(res.returncode, 0)
        records = _read_inbox(self.inbox)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["signal"], "rephrased_retry")
        self.assertEqual(records[0]["turn_hint"], 5)

        # 2. Single turn already in transcript must NOT compare against itself
        tr_single = self.tmp / "agy_single.jsonl"
        tr_single.write_text(
            json.dumps({
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "content": "<USER_REQUEST>\n帮我检查一下配置文件的格式\n</USER_REQUEST>",
            }, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        payload_single = {
            "hookEventName": "Stop",
            "conversationId": "conv-single",
            "cwd": str(self.tmp),
            "transcriptPath": str(tr_single),
            "lastUserInput": "帮我检查一下配置文件的格式",
        }
        _run_hook(json.dumps(payload_single, ensure_ascii=False), self.inbox)
        self.assertEqual(len(_read_inbox(self.inbox)), 1)

        # 3. Short messages (< 6 chars) must NOT trigger rephrased_retry
        tr_short = self.tmp / "agy_short.jsonl"
        tr_short.write_text(
            "\n".join([
                json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "继续"}),
                json.dumps({"step_index": 2, "type": "USER_INPUT", "content": "继续"}),
            ]) + "\n",
            encoding="utf-8",
        )
        payload_short = {
            "hookEventName": "Stop",
            "conversationId": "conv-short",
            "cwd": str(self.tmp),
            "transcriptPath": str(tr_short),
            "lastUserInput": "继续",
        }
        _run_hook(json.dumps(payload_short, ensure_ascii=False), self.inbox)
        self.assertEqual(len(_read_inbox(self.inbox)), 1)

    def test_repeated_tool_error_agy_claude_codex_and_negative_controls(self) -> None:
        # 1. AGY repeated non-zero command error (different timestamps normalized away)
        tr_agy = self.tmp / "agy_err.jsonl"
        tr_agy.write_text(
            "\n".join([
                json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "跑一下测试"}),
                json.dumps({
                    "step_index": 2,
                    "type": "GENERIC",
                    "status": "DONE",
                    "content": "Created At: 2026-12-04T10:00:01+08:00\nCompleted At: 2026-12-04T10:00:02+08:00\nCommand exited with code 1.\n\nCommand output:\nModuleNotFoundError: No module named 'missing_dep'",
                }),
                json.dumps({
                    "step_index": 4,
                    "type": "GENERIC",
                    "status": "DONE",
                    "content": "Created At: 2026-12-04T10:01:05+08:00\nCompleted At: 2026-12-04T10:01:06+08:00\nCommand exited with code 1.\n\nCommand output:\nModuleNotFoundError: No module named 'missing_dep'",
                }),
            ]) + "\n",
            encoding="utf-8",
        )
        _run_hook(
            json.dumps({
                "hookEventName": "Stop",
                "conversationId": "conv-err-agy",
                "cwd": str(self.tmp),
                "transcriptPath": str(tr_agy),
                "lastUserInput": "跑一下测试",
            }, ensure_ascii=False),
            self.inbox,
        )

        # 2. Claude repeated tool_result is_error (with toolUseResult on same line -> must not double-count single error!)
        tr_cc_once = self.tmp / "cc_err_once.jsonl"
        tr_cc_once.write_text(
            json.dumps({
                "type": "user",
                "message": {
                    "role": "user",
                    "content": [{"type": "tool_result", "is_error": True, "content": "Exit code 1\nAssertionError: bad value"}],
                },
                "toolUseResult": "Error: Exit code 1\nAssertionError: bad value",
            }) + "\n",
            encoding="utf-8",
        )
        _run_hook(
            json.dumps({
                "hook_event_name": "Stop",
                "session_id": "sess-err-once",
                "cwd": str(self.tmp),
                "transcript_path": str(tr_cc_once),
                "last_user_message": "run tests",
            }),
            self.inbox,
        )

        # 3. Codex repeated function_call_output error
        tr_codex = self.tmp / "codex_err.jsonl"
        err_entry = {
            "type": "response_item",
            "ordinal": 3,
            "payload": {
                "type": "function_call_output",
                "output": "Process exited with code 2\nSyntaxError: invalid syntax",
            },
        }
        tr_codex.write_text(
            "\n".join([
                json.dumps({
                    "type": "response_item",
                    "ordinal": 1,
                    "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Run typecheck"}]},
                }),
                json.dumps(err_entry),
                json.dumps({**err_entry, "ordinal": 5}),
            ]) + "\n",
            encoding="utf-8",
        )
        _run_hook(
            json.dumps({
                "hook_event_name": "Stop",
                "session_id": "sess-err-codex",
                "cwd": str(self.tmp),
                "transcript_path": str(tr_codex),
            }),
            self.inbox,
        )

        # 4. Exit code 0 twice must NOT trigger
        tr_ok = self.tmp / "agy_ok.jsonl"
        tr_ok.write_text(
            "\n".join([
                json.dumps({"step_index": 1, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\nOK"}),
                json.dumps({"step_index": 2, "type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\nOK"}),
            ]) + "\n",
            encoding="utf-8",
        )
        _run_hook(
            json.dumps({
                "hookEventName": "Stop",
                "conversationId": "conv-exit0",
                "cwd": str(self.tmp),
                "transcriptPath": str(tr_ok),
                "lastUserInput": "check build",
            }),
            self.inbox,
        )

        records = _read_inbox(self.inbox)
        self.assertEqual([r["conversation_id"] for r in records], ["conv-err-agy", "sess-err-codex"])
        self.assertTrue(all(r["signal"] == "repeated_tool_error" for r in records))

    def test_continuation_active_and_stop_hook_active_skip(self) -> None:
        agy_res = _run_hook(
            json.dumps({
                "hookEventName": "Stop",
                "conversationId": "conv-cont",
                "cwd": str(self.tmp),
                "lastUserInput": "以后每次都要检查单测",
                "continuationActive": True,
            }, ensure_ascii=False),
            self.inbox,
        )
        self.assertEqual(agy_res.returncode, 0)
        self.assertEqual(json.loads(agy_res.stdout), {})

        cc_res = _run_hook(
            json.dumps({
                "hook_event_name": "Stop",
                "session_id": "sess-cont",
                "cwd": str(self.tmp),
                "last_user_message": "Always run pytest",
                "stop_hook_active": True,
            }),
            self.inbox,
        )
        self.assertEqual(cc_res.returncode, 0)
        self.assertEqual(cc_res.stdout, "")
        self.assertEqual(_read_inbox(self.inbox), [])

    def test_max_three_per_session_cap_and_exact_dedupe_and_trim(self) -> None:
        long_msg = "以后 " + ("测试规则" * 80)
        msgs = [
            long_msg,
            long_msg,  # exact duplicate -> deduped
            "永远不要直接改 main 分支",
            "记住每次改动跑 lint_repo",
            "每次提交前检查单测",  # 4th unique record in same session -> capped at 3
        ]
        for text in msgs:
            res = _run_hook(
                json.dumps({
                    "hookEventName": "Stop",
                    "conversationId": "conv-cap",
                    "cwd": str(self.tmp),
                    "lastUserInput": text,
                }, ensure_ascii=False),
                self.inbox,
            )
            self.assertEqual(res.returncode, 0)

        # A different conversation_id still captures independently
        _run_hook(
            json.dumps({
                "hookEventName": "Stop",
                "conversationId": "conv-other",
                "cwd": str(self.tmp),
                "lastUserInput": "记住保持函数简洁",
            }, ensure_ascii=False),
            self.inbox,
        )

        records = _read_inbox(self.inbox)
        cap_records = [r for r in records if r["conversation_id"] == "conv-cap"]
        other_records = [r for r in records if r["conversation_id"] == "conv-other"]
        self.assertEqual(len(cap_records), 3)
        self.assertEqual(len(other_records), 1)
        self.assertLessEqual(len(str(cap_records[0]["user_text"])), 200)

    def test_fail_open_on_malformed_stdin_missing_transcript_and_unwritable_inbox(self) -> None:
        # 1. Malformed JSON stdin
        bad = _run_hook("{not valid json", self.inbox)
        self.assertEqual(bad.returncode, 0)
        self.assertEqual(json.loads(bad.stdout), {})

        # 2. Empty stdin
        empty = _run_hook("", self.inbox)
        self.assertEqual(empty.returncode, 0)
        self.assertEqual(json.loads(empty.stdout), {})

        # 3. Missing transcript path still captures durable_marker without error
        missing_tr = _run_hook(
            json.dumps({
                "hookEventName": "Stop",
                "conversationId": "conv-missing-tr",
                "cwd": str(self.tmp),
                "transcriptPath": str(self.tmp / "does_not_exist.jsonl"),
                "lastUserInput": "记住先跑单测",
            }, ensure_ascii=False),
            self.inbox,
        )
        self.assertEqual(missing_tr.returncode, 0)
        self.assertEqual(json.loads(missing_tr.stdout), {})
        self.assertEqual(len(_read_inbox(self.inbox)), 1)

        # 4. Unwritable inbox (point inbox at an existing directory) -> fail-open, exit 0
        dir_as_inbox = self.tmp / "inbox_is_dir"
        dir_as_inbox.mkdir()
        fail_agy = _run_hook(
            json.dumps({
                "hookEventName": "Stop",
                "conversationId": "conv-io-err",
                "cwd": str(self.tmp),
                "lastUserInput": "Always verify outputs",
            }),
            dir_as_inbox,
        )
        self.assertEqual(fail_agy.returncode, 0)
        self.assertEqual(json.loads(fail_agy.stdout), {})

        fail_cc = _run_hook(
            json.dumps({
                "hook_event_name": "Stop",
                "session_id": "sess-io-err",
                "cwd": str(self.tmp),
                "last_user_message": "Always verify outputs",
            }),
            dir_as_inbox,
        )
        self.assertEqual(fail_cc.returncode, 0)
        self.assertEqual(fail_cc.stdout, "")

    def test_tail_64kb_window_ignores_old_errors_beyond_tail(self) -> None:
        tr = self.tmp / "big_old_err.jsonl"
        old_errors = "\n".join([
            json.dumps({"step_index": 1, "type": "GENERIC", "status": "ERROR", "content": "Encountered error in step execution: stale failure"}),
            json.dumps({"step_index": 2, "type": "GENERIC", "status": "ERROR", "content": "Encountered error in step execution: stale failure"}),
        ])
        filler_line = json.dumps({"step_index": 10, "type": "PLANNER_RESPONSE", "content": "x" * 1000})
        filler = "\n".join(filler_line for _ in range(100))  # > 100KB after old errors
        tr.write_text(old_errors + "\n" + filler + "\n", encoding="utf-8")

        res = _run_hook(
            json.dumps({
                "hookEventName": "Stop",
                "conversationId": "conv-old-err",
                "cwd": str(self.tmp),
                "transcriptPath": str(tr),
                "lastUserInput": "看一下输出结果",
            }, ensure_ascii=False),
            self.inbox,
        )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(_read_inbox(self.inbox), [])

    def test_derive_repo_root_walks_max_6_levels_and_falls_back(self) -> None:
        root = self.tmp / "repo"
        (root / ".git").mkdir(parents=True)
        at_6 = root / "d1" / "d2" / "d3" / "d4" / "d5" / "d6"
        at_6.mkdir(parents=True)
        at_7 = at_6 / "d7"
        at_7.mkdir()

        self.assertEqual(lessons_hook.derive_repo_root(str(at_6)), str(root))
        self.assertEqual(lessons_hook.derive_repo_root(str(at_7)), str(at_7))


class TestLessonsHookInstallerAndSnippets(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_reference_manifests_are_valid_json_with_expected_schema(self) -> None:
        agy_snippet = json.loads((REPO_ROOT / "hooks" / "agy-hooks.snippet.json").read_text(encoding="utf-8"))
        self.assertIn("devloop-lessons", agy_snippet)
        agy_stop = agy_snippet["devloop-lessons"]["Stop"]
        self.assertEqual(len(agy_stop), 1)
        self.assertEqual(agy_stop[0]["type"], "command")
        self.assertIn("python3 -S ", agy_stop[0]["command"])
        self.assertEqual(agy_stop[0]["timeout"], 2)

        cc_snippet = json.loads((REPO_ROOT / "hooks" / "claude-codex-hooks.json").read_text(encoding="utf-8"))
        cc_stop = cc_snippet["hooks"]["Stop"]
        self.assertEqual(len(cc_stop), 1)
        self.assertEqual(cc_stop[0]["hooks"][0]["type"], "command")
        self.assertIn("python3 -S ", cc_stop[0]["hooks"][0]["command"])
        self.assertEqual(cc_stop[0]["hooks"][0]["timeout"], 2)

    def test_installer_dry_run_and_idempotent_merge_preserving_siblings(self) -> None:
        agy_cfg = self.tmp / "agy_hooks.json"
        claude_cfg = self.tmp / "claude_settings.json"
        codex_cfg = self.tmp / "codex_hooks.json"

        agy_orig = {
            "codeisland": {"Stop": [{"hooks": [{"type": "command", "command": "/bin/ci", "timeout": 5}]}]},
            "seedmux": {"Stop": [{"type": "command", "command": "/bin/sm", "timeout": 5}]},
        }
        claude_orig = {
            "model": "auto",
            "env": {"FOO": "bar"},
            "hooks": {
                "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "rtk hook claude"}]}],
            },
        }
        codex_orig = {
            "hooks": {
                "Stop": [{"hooks": [{"type": "command", "command": "node /other/hook.mjs", "timeout": 30}]}],
                "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "rtk hook codex"}]}],
            },
        }
        agy_cfg.write_text(json.dumps(agy_orig, indent=2), encoding="utf-8")
        claude_cfg.write_text(json.dumps(claude_orig, indent=2), encoding="utf-8")
        codex_cfg.write_text(json.dumps(codex_orig, indent=2), encoding="utf-8")

        fake_script = str(self.tmp / "custom" / "lessons_hook.py")

        # 1. --dry-run must NOT modify files on disk
        dry = subprocess.run(
            [
                sys.executable, "-S", str(HOOK_SCRIPT),
                "--install-agy", str(agy_cfg),
                "--install-claude", str(claude_cfg),
                "--install-codex", str(codex_cfg),
                "--script-path", fake_script,
                "--dry-run",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        dry_out = json.loads(dry.stdout)
        self.assertTrue(dry_out["agy"]["dry_run"])
        self.assertIn("devloop-lessons", dry_out["agy"]["config"])
        self.assertEqual(json.loads(agy_cfg.read_text(encoding="utf-8")), agy_orig)
        self.assertEqual(json.loads(claude_cfg.read_text(encoding="utf-8")), claude_orig)
        self.assertEqual(json.loads(codex_cfg.read_text(encoding="utf-8")), codex_orig)

        # 2. Real merge into temp files + idempotent second run
        for _ in range(2):
            subprocess.run(
                [
                    sys.executable, "-S", str(HOOK_SCRIPT),
                    "--install-agy", str(agy_cfg),
                    "--install-claude", str(claude_cfg),
                    "--install-codex", str(codex_cfg),
                    "--script-path", fake_script,
                ],
                capture_output=True,
                text=True,
                check=True,
            )

        agy_merged = json.loads(agy_cfg.read_text(encoding="utf-8"))
        self.assertEqual(agy_merged["codeisland"], agy_orig["codeisland"])
        self.assertEqual(agy_merged["seedmux"], agy_orig["seedmux"])
        self.assertEqual(
            agy_merged["devloop-lessons"],
            {"Stop": [{"type": "command", "command": f"python3 -S {os.path.abspath(fake_script)}", "timeout": 2}]},
        )

        claude_merged = json.loads(claude_cfg.read_text(encoding="utf-8"))
        self.assertEqual(claude_merged["model"], "auto")
        self.assertEqual(claude_merged["env"], {"FOO": "bar"})
        self.assertEqual(claude_merged["hooks"]["PreToolUse"], claude_orig["hooks"]["PreToolUse"])
        self.assertEqual(len(claude_merged["hooks"]["Stop"]), 1)
        self.assertEqual(
            claude_merged["hooks"]["Stop"][0]["hooks"][0]["command"],
            f"python3 -S {os.path.abspath(fake_script)}",
        )

        codex_merged = json.loads(codex_cfg.read_text(encoding="utf-8"))
        self.assertEqual(codex_merged["hooks"]["PreToolUse"], codex_orig["hooks"]["PreToolUse"])
        self.assertEqual(len(codex_merged["hooks"]["Stop"]), 2)
        self.assertEqual(codex_merged["hooks"]["Stop"][0], codex_orig["hooks"]["Stop"][0])
        self.assertEqual(
            codex_merged["hooks"]["Stop"][1]["hooks"][0]["command"],
            f"python3 -S {os.path.abspath(fake_script)}",
        )


class TestLessonsHookLatency(unittest.TestCase):
    def test_p95_latency_under_80ms_across_20_runs_with_200kb_transcript(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            inbox = tmp / "lessons.inbox.jsonl"
            transcript = tmp / "transcript_200kb.jsonl"

            lines: list[str] = []
            # Build > 200KB transcript with realistic noise + tail repeated error
            for idx in range(210):
                lines.append(
                    json.dumps({
                        "step_index": idx,
                        "source": "MODEL",
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "content": f"Step {idx}: " + ("analysis output " * 60),
                    })
                )
            lines.append(
                json.dumps({
                    "step_index": 211,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "content": "<USER_REQUEST>\n跑一下全量验证\n</USER_REQUEST>",
                }, ensure_ascii=False)
            )
            for idx in (212, 213):
                lines.append(
                    json.dumps({
                        "step_index": idx,
                        "source": "MODEL",
                        "type": "GENERIC",
                        "status": "DONE",
                        "content": (
                            f"Created At: 2026-12-04T11:0{idx - 210}:00+08:00\n"
                            "Command exited with code 1.\n\nCommand output:\n"
                            "AssertionError: gate check failed"
                        ),
                    })
                )
            transcript.write_text("\n".join(lines) + "\n", encoding="utf-8")
            self.assertGreaterEqual(transcript.stat().st_size, 200 * 1024)

            latencies_ms: list[float] = []
            for run_idx in range(20):
                payload = json.dumps({
                    "hookEventName": "Stop",
                    "conversationId": f"bench-conv-{run_idx}",
                    "cwd": str(tmp),
                    "transcriptPath": str(transcript),
                    "lastUserInput": "跑一下全量验证",
                    "terminationReason": "NO_TOOL_CALL",
                    "continuationActive": False,
                }, ensure_ascii=False)
                t0 = time.perf_counter()
                res = _run_hook(payload, inbox)
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                self.assertEqual(res.returncode, 0)
                self.assertEqual(json.loads(res.stdout), {})
                latencies_ms.append(elapsed_ms)

            latencies_ms.sort()
            p95_ms = latencies_ms[18]  # 19th of 20 sorted samples (95th percentile)
            self.assertEqual(len(_read_inbox(inbox)), 20)
            self.assertLess(
                p95_ms,
                80.0,
                msg=f"p95 latency {p95_ms:.1f}ms >= 80ms (samples={[round(x, 1) for x in latencies_ms]})",
            )


if __name__ == "__main__":
    unittest.main()
