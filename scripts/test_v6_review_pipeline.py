#!/usr/bin/env python3
"""Unit and integration tests for Dev-Loop v6 fast review pipeline.

Covers:
1. Quota TTL cache + on-demand channel fetch + concurrent multi-channel fetch.
2. Tiered timeouts (primary/secondary) + active progress idle watchdog.
3. Smart structured diff folding preserving code over bulk lockfiles/locales/assets.
4. Speculative pipelining (`allow_speculative=True`) + `cancel_review_if_stale`.
5. Non-blocking strict L2 partial-quorum degradation + honest Section 2/4/5/6 report disclosure.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import stat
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

from devloop import review, runner, state as st, store, verify as verify_mod


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(["git", *args], cwd=str(repo), text=True, capture_output=True, check=True)
    return res.stdout.strip()


def _quota_payload(claude_rem: float = 80.0, agy_rem: float = 80.0) -> list[dict]:
    reset_iso = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=3600)).isoformat(timespec="seconds")
    return [
        {
            "provider": "claude",
            "kind": "subscription",
            "windows": [
                {"name": "5 hours", "remaining": claude_rem, "resetsAt": reset_iso},
                {"name": "7 days", "remaining": claude_rem, "resetsAt": reset_iso},
            ],
        },
        {
            "provider": "agy-cli",
            "kind": "subscription",
            "windows": [
                {"name": "5 hours", "pool": "Gemini", "remaining": agy_rem, "resetsAt": reset_iso},
                {"name": "7 days", "pool": "Gemini", "remaining": agy_rem, "resetsAt": reset_iso},
            ],
        },
    ]


def _agy_usage_json(rem_frac: float = 0.85) -> str:
    return json.dumps({
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "groups": [{
                    "name": "Gemini Models",
                    "buckets": [
                        {"id": "gemini-5h", "name": "Five Hour Limit Remaining", "window": "5h", "remaining_fraction": rem_frac, "reset_time": "2099-01-01T05:00:00Z"},
                        {"id": "gemini-weekly", "name": "Weekly Limit Remaining", "window": "weekly", "remaining_fraction": rem_frac, "reset_time": "2099-01-08T00:00:00Z"},
                    ],
                }],
            },
        },
    })


def _make_fake_bin(path: Path, body: str) -> Path:
    path.write_text(f"#!{sys.executable}\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _v6_roles(
    *,
    degrade: bool = True,
    primary_timeout_s: float = 30.0,
    secondary_timeout_s: float = 15.0,
    idle_timeout_s: float = 10.0,
    claude_cmd: list[str] | None = None,
    gemini_cmd: list[str] | None = None,
) -> dict:
    return {
        "schema_version": 5,
        "families": {
            "claude": {
                "family": "claude",
                "cli": {
                    "cmd": claude_cmd or [sys.executable, "-c", "import json; print(json.dumps({'verdict': 'ok', 'summary': 'ok', 'findings': []}))"],
                    "model": "m-primary",
                    "effort": "medium",
                    "output_mode": "stdout",
                },
                "quota_sources": [{"provider": "claude", "kind": "subscription"}],
            },
            "gemini": {
                "family": "gemini",
                "cli": {
                    "cmd": gemini_cmd or [sys.executable, "-c", "import json; print(json.dumps({'verdict': 'ok', 'summary': 'ok', 'findings': []}))"],
                    "model": "m-secondary",
                    "effort": "medium",
                    "output_mode": "stdout",
                },
                "quota_sources": [{"provider": "agy-cli", "kind": "subscription", "pool": "Gemini"}],
            },
        },
        "review_order_by_author_family": {
            "gemini": ["claude"],
            "claude": ["gemini"],
        },
        "default_review_order": ["claude", "gemini"],
        "quota_policy": {
            "role_floors": {"reviewer": {"5h": 10.0, "7d": 8.0}},
        },
        "review_policy": {
            "k_caps": {"spike": 5, "smoke": 3, "standard": 5, "strict": 8},
            "regression_recheck_line_threshold": 120,
            "allow_same_family_second_reviewer_in_strict": True,
            "primary_timeout_s": primary_timeout_s,
            "secondary_timeout_s": secondary_timeout_s,
            "idle_timeout_s": idle_timeout_s,
            "degrade_strict_on_secondary_failure": degrade,
        },
        "sensitive_globs": ["**/auth/**"],
        "budget": {"max_wall_time_seconds": 3600, "max_review_jobs_per_branch": 20},
    }


def _init_repo_with_slice(
    root: Path,
    *,
    profile: str = "standard",
    user_requested_strict: bool = False,
    author_family: str = "gemini",
) -> Path:
    repo = root / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "dev@example.com")
    _git(repo, "config", "user.name", "Dev")
    (repo / ".gitignore").write_text("__pycache__/\n*.pyc\n", encoding="utf-8")
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / ".devloop").mkdir(parents=True, exist_ok=True)
    (repo / ".devloop" / "manifest.json").write_text(
        json.dumps({"schema": 1, "gate": [{"name": "ok", "cmd": "true"}]}),
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    _git(repo, "checkout", "-b", "feat/v6-review-test")
    base_sha = _git(repo, "rev-parse", "HEAD")
    eff_profile = "strict" if (profile == "strict" and user_requested_strict) else profile
    slice_state = st.new_slice_state(
        slice_id="sl-v6-test",
        branch="feat/v6-review-test",
        base_sha=base_sha,
        goal="Exercise v6 review pipeline",
        mechanism="direct runner",
        non_goals=[],
        acceptance=[{"id": "A1", "kind": "pass", "cmd": "true"}],
        requested_profile=profile,
        effective_profile=eff_profile,
        user_requested_strict=user_requested_strict,
        author_family=author_family,
        created_at=store.utc_now_iso(),
    )
    store.save_slice_state(repo, slice_state)
    return repo


class _EnvPatch:
    def __init__(self, updates: dict[str, str | None]):
        self._updates = updates
        self._saved: dict[str, str | None] = {}

    def __enter__(self) -> "_EnvPatch":
        for k, v in self._updates.items():
            self._saved[k] = os.environ.get(k)
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        return self

    def __exit__(self, *_: object) -> None:
        for k, prev in self._saved.items():
            if prev is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = prev


class TestV6QuotaCacheAndChannels(unittest.TestCase):
    def test_on_demand_channel_skip_ttl_cache_hit_and_disable(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v6-qcache-") as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            magpie_cnt = root / "magpie.cnt"
            agy_cnt = root / "agy.cnt"
            cache_file = root / "quota-cache.json"

            magpie_out = json.dumps(_quota_payload()[:1])
            _make_fake_bin(
                bin_dir / "magpie",
                f"import pathlib\n"
                f"p = pathlib.Path({str(magpie_cnt)!r})\n"
                f"p.write_text(str((int(p.read_text()) if p.exists() else 0) + 1))\n"
                f"print({magpie_out!r})",
            )
            _make_fake_bin(
                bin_dir / "agy",
                f"import pathlib\n"
                f"p = pathlib.Path({str(agy_cnt)!r})\n"
                f"p.write_text(str((int(p.read_text()) if p.exists() else 0) + 1))\n"
                f"print({_agy_usage_json()!r})",
            )
            roles = _v6_roles()
            fake_path = f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"

            with _EnvPatch({
                "PATH": fake_path,
                "DEV_LOOP_QUOTA_FILE": None,
                "DEV_LOOP_QUOTA_CACHE_FILE": str(cache_file),
                "DEV_LOOP_QUOTA_TTL_S": "300",
            }):
                # 1. On-demand: needed_families=['claude'] MUST call magpie and skip agy completely!
                entries1, metered1 = runner.fetch_quota_entries(roles, needed_families=["claude"])
                self.assertEqual(metered1, {"magpie"})
                self.assertEqual(len(entries1), 1)
                self.assertEqual(entries1[0]["provider"], "claude")
                self.assertEqual(int(magpie_cnt.read_text()), 1)
                self.assertFalse(agy_cnt.exists(), "agy subprocess should not be spawned for claude-only fetch")
                self.assertTrue(cache_file.is_file())

                # 2. Cache hit: returns immediately (<50ms) with ZERO extra subprocess spawns!
                t0 = time.monotonic()
                entries2, metered2 = runner.fetch_quota_entries(roles, needed_families=["claude"])
                hit_elapsed = time.monotonic() - t0
                self.assertEqual(metered2, {"magpie"})
                self.assertEqual(entries2, entries1)
                self.assertEqual(int(magpie_cnt.read_text()), 1)
                self.assertLess(hit_elapsed, 0.05)

                # 3. ttl_s=0 disables cache -> forces fresh magpie call
                _, metered3 = runner.fetch_quota_entries(roles, needed_families=["claude"], ttl_s=0)
                self.assertEqual(metered3, {"magpie"})
                self.assertEqual(int(magpie_cnt.read_text()), 2)

                # 4. Expired cache entry -> triggers refresh
                raw_cache = json.loads(cache_file.read_text(encoding="utf-8"))
                raw_cache["channels"]["magpie"]["fetched_at"] = time.time() - 600.0
                cache_file.write_text(json.dumps(raw_cache), encoding="utf-8")
                _, metered4 = runner.fetch_quota_entries(roles, needed_families=["claude"])
                self.assertEqual(metered4, {"magpie"})
                self.assertEqual(int(magpie_cnt.read_text()), 3)

            # 5. DEV_LOOP_QUOTA_TTL_S=0 disables cache via env
            with _EnvPatch({
                "PATH": fake_path,
                "DEV_LOOP_QUOTA_FILE": None,
                "DEV_LOOP_QUOTA_CACHE_FILE": str(cache_file),
                "DEV_LOOP_QUOTA_TTL_S": "0",
            }):
                _, metered5 = runner.fetch_quota_entries(roles, needed_families=["claude"])
                self.assertEqual(metered5, {"magpie"})
                self.assertEqual(int(magpie_cnt.read_text()), 4)

    def test_concurrent_dual_channel_fetch_and_quota_file_isolation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v6-qpar-") as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            cache_file = root / "quota-cache.json"
            qfile = root / "explicit-quota.json"
            qfile.write_text(json.dumps(_quota_payload()), encoding="utf-8")

            magpie_out = json.dumps(_quota_payload()[:1])
            _make_fake_bin(
                bin_dir / "magpie",
                f"import time\ntime.sleep(0.35)\nprint({magpie_out!r})",
            )
            _make_fake_bin(
                bin_dir / "agy",
                f"import time\ntime.sleep(0.35)\nprint({_agy_usage_json()!r})",
            )
            roles = _v6_roles()
            fake_path = f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"

            # DEV_LOOP_QUOTA_FILE keeps exact legacy behavior and never creates cache file
            with _EnvPatch({
                "PATH": fake_path,
                "DEV_LOOP_QUOTA_FILE": str(qfile),
                "DEV_LOOP_QUOTA_CACHE_FILE": str(cache_file),
            }):
                entries_f, metered_f = runner.fetch_quota_entries(roles, needed_families=["claude"])
                self.assertEqual(metered_f, {"magpie", "agy-cli"})
                self.assertEqual(len(entries_f), 2)
                self.assertFalse(cache_file.exists())

            # Cache miss on BOTH channels fetches concurrently (~0.35s, well under 0.70s serial)
            with _EnvPatch({
                "PATH": fake_path,
                "DEV_LOOP_QUOTA_FILE": None,
                "DEV_LOOP_QUOTA_CACHE_FILE": str(cache_file),
                "DEV_LOOP_QUOTA_TTL_S": "300",
            }):
                t0 = time.monotonic()
                entries_both, metered_both = runner.fetch_quota_entries(roles, needed_families=["claude", "gemini"])
                elapsed = time.monotonic() - t0
                self.assertEqual(metered_both, {"magpie", "agy-cli"})
                provs = {e["provider"] for e in entries_both}
                self.assertEqual(provs, {"claude", "agy-cli"})
                self.assertLess(elapsed, 0.68, f"expected parallel fetch < 0.68s, got {elapsed:.3f}s")

    def test_run_review_standard_only_fetches_needed_channel(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v6-rev-qskip-") as td:
            root = Path(td)
            repo = _init_repo_with_slice(root, profile="standard", author_family="gemini")
            (repo / "src" / "app.py").write_text("VALUE = 77\n", encoding="utf-8")
            bin_dir = root / "bin"
            bin_dir.mkdir()
            magpie_cnt = root / "magpie.cnt"
            agy_cnt = root / "agy.cnt"
            cache_file = root / "quota-cache.json"
            magpie_out = json.dumps(_quota_payload()[:1])
            _make_fake_bin(
                bin_dir / "magpie",
                f"import pathlib\n"
                f"p = pathlib.Path({str(magpie_cnt)!r})\n"
                f"p.write_text(str((int(p.read_text()) if p.exists() else 0) + 1))\n"
                f"print({magpie_out!r})",
            )
            _make_fake_bin(
                bin_dir / "agy",
                f"import pathlib\n"
                f"p = pathlib.Path({str(agy_cnt)!r})\n"
                f"p.write_text(str((int(p.read_text()) if p.exists() else 0) + 1))\n"
                f"print({_agy_usage_json()!r})",
            )
            roles = _v6_roles()
            s = store.load_slice_state(repo)
            assert s is not None
            verify_mod.run_verify(repo, s, sensitive_globs=roles["sensitive_globs"])
            store.save_slice_state(repo, s)
            fake_path = f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"
            with _EnvPatch({
                "PATH": fake_path,
                "DEV_LOOP_QUOTA_FILE": None,
                "DEV_LOOP_QUOTA_CACHE_FILE": str(cache_file),
                "DEV_LOOP_QUOTA_TTL_S": "300",
                "DEV_LOOP_REVIEWER_CMD": None,
            }):
                res = runner.run_review(repo, roles, wait_s=10)
            self.assertEqual(res["status"], "OK", msg=res)
            self.assertEqual(res["review_status"], "COMPLETED")
            self.assertEqual(int(magpie_cnt.read_text()), 1)
            self.assertFalse(agy_cnt.exists(), "standard gemini-authored review must skip agy /usage")


class TestV6TieredTimeoutsAndIdleWatchdog(unittest.TestCase):
    def test_idle_watchdog_terminates_silent_hang_and_allows_active_output(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v6-idle-") as td:
            d = Path(td)
            # 1. Silent hanging process (with grandchild) -> killed by IDLE_TIMEOUT well before wall timeout!
            hang_py = d / "hang.py"
            hang_py.write_text(
                "import subprocess, time\n"
                "subprocess.Popen(['sleep', '30'])\n"
                "time.sleep(30)\n",
                encoding="utf-8",
            )
            status_hang = d / "hang_status.json"
            meta_hang = d / "hang_meta.json"
            meta_hang.write_text(
                json.dumps({
                    "argv": [sys.executable, str(hang_py)],
                    "snap_dir": str(d),
                    "out_path": str(d / "hang.out"),
                    "err_path": str(d / "hang.err"),
                    "reply_path": str(d / "hang.reply"),
                    "status_path": str(status_hang),
                    "timeout_s": 10.0,
                    "idle_timeout_s": 0.6,
                    "watchdog_poll_s": 0.1,
                }),
                encoding="utf-8",
            )
            t0 = time.monotonic()
            rc = runner.supervise_slot(meta_hang)
            elapsed = time.monotonic() - t0
            self.assertEqual(rc, 1)
            sdata = json.loads(status_hang.read_text(encoding="utf-8"))
            self.assertEqual(sdata["status"], "IDLE_TIMEOUT")
            self.assertTrue(sdata["timed_out"])
            self.assertTrue(sdata["idle_timed_out"])
            self.assertIn("idle timeout", sdata["error"])
            self.assertLess(elapsed, 5.0)

            # 2. Active process writing progress every 0.25s for 1.0s with idle_timeout_s=0.6 -> succeeds!
            prog_py = d / "prog.py"
            prog_py.write_text(
                "import json, sys, time\n"
                "for i in range(4):\n"
                "    sys.stderr.write(f'tick {i}\\n')\n"
                "    sys.stderr.flush()\n"
                "    time.sleep(0.25)\n"
                "print(json.dumps({'verdict': 'ok', 'summary': 'active', 'findings': []}))\n",
                encoding="utf-8",
            )
            status_prog = d / "prog_status.json"
            meta_prog = d / "prog_meta.json"
            meta_prog.write_text(
                json.dumps({
                    "argv": [sys.executable, str(prog_py)],
                    "snap_dir": str(d),
                    "out_path": str(d / "prog.out"),
                    "err_path": str(d / "prog.err"),
                    "reply_path": str(d / "prog.reply"),
                    "status_path": str(status_prog),
                    "timeout_s": 10.0,
                    "idle_timeout_s": 0.6,
                    "watchdog_poll_s": 0.1,
                }),
                encoding="utf-8",
            )
            rc_prog = runner.supervise_slot(meta_prog)
            self.assertEqual(rc_prog, 0)
            s_prog = json.loads(status_prog.read_text(encoding="utf-8"))
            self.assertEqual(s_prog["status"], "DONE")
            self.assertFalse(s_prog["idle_timed_out"])

            # 3. idle_timeout_s=0 disables idle check -> silent 0.7s process completes cleanly!
            quiet_py = d / "quiet.py"
            quiet_py.write_text(
                "import json, time\n"
                "time.sleep(0.7)\n"
                "print(json.dumps({'verdict': 'ok', 'summary': 'quiet', 'findings': []}))\n",
                encoding="utf-8",
            )
            status_quiet = d / "quiet_status.json"
            meta_quiet = d / "quiet_meta.json"
            meta_quiet.write_text(
                json.dumps({
                    "argv": [sys.executable, str(quiet_py)],
                    "snap_dir": str(d),
                    "out_path": str(d / "quiet.out"),
                    "err_path": str(d / "quiet.err"),
                    "reply_path": str(d / "quiet.reply"),
                    "status_path": str(status_quiet),
                    "timeout_s": 10.0,
                    "idle_timeout_s": 0,
                    "watchdog_poll_s": 0.1,
                }),
                encoding="utf-8",
            )
            self.assertEqual(runner.supervise_slot(meta_quiet), 0)

    def test_live_roles_tiered_timeouts_and_env_overrides(self) -> None:
        live_roles = json.loads((REPO_ROOT / "roles.json").read_text(encoding="utf-8"))
        rpol = live_roles["review_policy"]
        self.assertEqual(rpol["primary_timeout_s"], 300)
        self.assertEqual(rpol["secondary_timeout_s"], 180)
        self.assertEqual(rpol["idle_timeout_s"], 150)
        self.assertTrue(rpol["degrade_strict_on_secondary_failure"])

        with _EnvPatch({"DEV_LOOP_REVIEW_TIMEOUT_S": None, "DEV_LOOP_REVIEW_IDLE_TIMEOUT_S": None}):
            self.assertEqual(runner._resolve_slot_timeouts(live_roles, is_secondary=False), (300.0, 150.0))
            self.assertEqual(runner._resolve_slot_timeouts(live_roles, is_secondary=True), (180.0, 150.0))

        with _EnvPatch({"DEV_LOOP_REVIEW_TIMEOUT_S": "42", "DEV_LOOP_REVIEW_IDLE_TIMEOUT_S": "0"}):
            self.assertEqual(runner._resolve_slot_timeouts(live_roles, is_secondary=True), (42.0, 0.0))


class TestV6SmartDiffFolding(unittest.TestCase):
    def test_fold_preserves_logic_code_over_300kb_i18n_and_bulk_files(self) -> None:
        # Place huge locale JSON alphabetically BEFORE logic code to verify prioritization!
        locale_lines = [f'+"k{i}": "本地化文案条目内容_{i:05d}_填充字符用于超过三百KB门槛",' for i in range(4200)]
        locale_diff = (
            "diff --git a/a_frontend/i18n/zh-CN.json b/a_frontend/i18n/zh-CN.json\n"
            "index 1111111..2222222 100644\n"
            "--- a/a_frontend/i18n/zh-CN.json\n"
            "+++ b/a_frontend/i18n/zh-CN.json\n"
            "@@ -1,2 +1,4202 @@\n"
            " {\n"
            + "\n".join(locale_lines)
            + "\n-  \"old_key\": \"legacy\"\n"
            + " }\n"
        )
        lock_diff = (
            "diff --git a/package-lock.json b/package-lock.json\n"
            "index 3333333..4444444 100644\n"
            "--- a/package-lock.json\n"
            "+++ b/package-lock.json\n"
            "@@ -1,3 +1,5 @@\n"
            " {\n"
            "+  \"lockfileVersion\": 3,\n"
            "+  \"packages\": {}\n"
            "-  \"lockfileVersion\": 2\n"
            " }\n"
        )
        svg_diff = (
            "diff --git a/assets/hero.svg b/assets/hero.svg\n"
            "new file mode 100644\n"
            "--- /dev/null\n"
            "+++ b/assets/hero.svg\n"
            "@@ -0,0 +1,2 @@\n"
            "+<svg xmlns='http://www.w3.org/2000/svg'>\n"
            "+<rect width='100' height='100'/></svg>\n"
        )
        code_diff = (
            "diff --git a/src/z_billing.py b/src/z_billing.py\n"
            "index 5555555..6666666 100644\n"
            "--- a/src/z_billing.py\n"
            "+++ b/src/z_billing.py\n"
            "@@ -1,3 +1,5 @@\n"
            " def charge(amount):\n"
            "+    if amount <= 0:\n"
            "+        raise ValueError('must be positive')\n"
            "     return amount * 100\n"
        )
        full_diff = locale_diff + lock_diff + svg_diff + code_diff
        self.assertGreater(len(full_diff.encode("utf-8")), 300_000)

        folded, folded_files = review.fold_unified_diff(full_diff, max_bytes=262144)
        self.assertLessEqual(len(folded.encode("utf-8")), 262144)
        # 100% of real logic code diff MUST be preserved verbatim at top!
        self.assertIn("diff --git a/src/z_billing.py b/src/z_billing.py", folded)
        self.assertIn("+        raise ValueError('must be positive')", folded)
        self.assertEqual(folded_files, ["a_frontend/i18n/zh-CN.json", "package-lock.json", "assets/hero.svg"])
        self.assertIn("[folded bulk diff: a_frontend/i18n/zh-CN.json (+4200/-1 lines)]", folded)
        self.assertIn("[folded bulk diff: package-lock.json (+2/-1 lines)]", folded)
        self.assertIn("[folded bulk diff: assets/hero.svg (+2/-0 lines)]", folded)
        # Bulk content itself must NOT bloat the diff
        self.assertNotIn("k4199", folded)

    def test_small_diff_is_not_folded_and_runner_persists_folded_files(self) -> None:
        small = (
            "diff --git a/package-lock.json b/package-lock.json\n"
            "--- a/package-lock.json\n"
            "+++ b/package-lock.json\n"
            "@@ -1 +1 @@\n"
            "-{}\n"
            "+{\"v\": 1}\n"
        )
        out, folded_files = review.fold_unified_diff(small, max_bytes=262144)
        self.assertEqual(out, small)
        self.assertEqual(folded_files, [])

        with tempfile.TemporaryDirectory(prefix="v6-fold-run-") as td:
            root = Path(td)
            repo = _init_repo_with_slice(root)
            (repo / "a_i18n").mkdir()
            # Create >270KB locale JSON under i18n/ + real code edit
            (repo / "i18n").mkdir()
            big_locale = {f"msg_{i:05d}": "value_" + ("x" * 60) for i in range(4200)}
            (repo / "i18n" / "zh-CN.json").write_text(json.dumps(big_locale, indent=2), encoding="utf-8")
            (repo / "src" / "app.py").write_text("VALUE = 42\nCRITICAL_MARKER = True\n", encoding="utf-8")

            roles = _v6_roles()
            s = store.load_slice_state(repo)
            assert s is not None
            vres = verify_mod.run_verify(repo, s, sensitive_globs=roles["sensitive_globs"])
            self.assertEqual(vres["status"], "OK")
            store.save_slice_state(repo, s)

            qfile = root / "q.json"
            qfile.write_text(json.dumps(_quota_payload()), encoding="utf-8")
            with _EnvPatch({"DEV_LOOP_QUOTA_FILE": str(qfile)}):
                r_ext = runner.run_review(repo, roles, mode="external")
            self.assertEqual(r_ext["status"], "EXTERNAL_PENDING")
            s_after = store.load_slice_state(repo)
            assert s_after is not None
            self.assertEqual(s_after["review"]["folded_diff_files"], ["i18n/zh-CN.json"])
            diff_patch = (Path(s_after["review"]["job_dir"]) / "diff.patch").read_text(encoding="utf-8")
            self.assertIn("CRITICAL_MARKER = True", diff_patch)
            self.assertIn("[folded bulk diff: i18n/zh-CN.json", diff_patch)
            prompt_txt = Path(s_after["review"]["prompt_path"]).read_text(encoding="utf-8")
            self.assertIn("Folded bulk diffs", prompt_txt)
            self.assertIn("i18n/zh-CN.json", prompt_txt)
            runner.cleanup_active_review(repo, s_after)


class TestV6SpeculativeAndNonBlockingL2(unittest.TestCase):
    def test_speculative_launch_attach_and_stale_cancel(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v6-spec-") as td:
            root = Path(td)
            repo = _init_repo_with_slice(root)
            (repo / "src" / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
            qfile = root / "q.json"
            qfile.write_text(json.dumps(_quota_payload()), encoding="utf-8")

            fast_rev = root / "fast_rev.py"
            fast_rev.write_text(
                "import json, time\n"
                "time.sleep(0.5)\n"
                "print(json.dumps({'verdict': 'ok', 'summary': 'speculative ok', 'findings': []}))\n",
                encoding="utf-8",
            )
            roles = _v6_roles(claude_cmd=[sys.executable, str(fast_rev)])

            with _EnvPatch({"DEV_LOOP_QUOTA_FILE": str(qfile), "DEV_LOOP_REVIEWER_CMD": None}):
                # Normal review without verify still fails VERIFY_REQUIRED
                with self.assertRaises(store.StoreError) as ctx:
                    runner.run_review(repo, roles, wait_s=0, allow_speculative=False)
                self.assertEqual(ctx.exception.code, "VERIFY_REQUIRED")

                # Speculative launch succeeds WITHOUT verify.passed!
                r_launch = runner.run_review(repo, roles, wait_s=0, allow_speculative=True)
                self.assertEqual(r_launch["status"], "RUNNING")
                self.assertTrue(r_launch["speculative"])

                s_mid = store.load_slice_state(repo)
                assert s_mid is not None
                self.assertTrue(s_mid["review"]["speculative"])
                tree_1 = s_mid["review"]["tree_sha"]

                # cancel_review_if_stale with SAME tree returns False and keeps review alive
                self.assertFalse(runner.cancel_review_if_stale(repo, s_mid, tree_1))
                self.assertEqual(s_mid["review"]["status"], "RUNNING")

                # Now run verify on the same tree and attach with normal run_review -> reuses Round 1!
                vres = verify_mod.run_verify(repo, s_mid, sensitive_globs=roles["sensitive_globs"])
                self.assertEqual(vres["status"], "OK")
                store.save_slice_state(repo, s_mid)

                r_done = runner.run_review(repo, roles, wait_s=10)
                self.assertEqual(r_done["status"], "OK")
                self.assertEqual(r_done["review_status"], "COMPLETED")
                self.assertEqual(r_done["round"], 1)
                self.assertTrue(r_done["speculative"])

                # Launch slow speculative review on tree_1, mutate file -> cancel_review_if_stale kills & cleans up!
                slow_rev = root / "slow_rev.py"
                slow_rev.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
                roles_slow = _v6_roles(claude_cmd=[sys.executable, str(slow_rev)])
                r_slow = runner.run_review(repo, roles_slow, wait_s=0, force=True, allow_speculative=True)
                self.assertEqual(r_slow["status"], "RUNNING")
                s_slow = store.load_slice_state(repo)
                assert s_slow is not None
                snap_dir = Path(s_slow["review"]["snap_dir"])
                pid = s_slow["review"]["reviewers"]["reviewer_1"]["pid"]
                self.assertTrue(snap_dir.exists())

                (repo / "src" / "app.py").write_text("VALUE = 3\n", encoding="utf-8")
                _, tree_2 = store.compute_candidate_tree(repo)
                self.assertNotEqual(tree_1, tree_2)

                cancelled = runner.cancel_review_if_stale(repo, s_slow, tree_2)
                self.assertTrue(cancelled)
                self.assertEqual(s_slow["review"]["status"], "ABORTED")
                self.assertFalse(snap_dir.exists())
                self.assertFalse(runner._pid_alive(pid))

    def test_strict_l2_nonblocking_secondary_idle_timeout_degrades_cleanly(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v6-l2-deg-") as td:
            root = Path(td)
            repo = _init_repo_with_slice(root, profile="strict", user_requested_strict=True, author_family="gemini")
            (repo / "src" / "app.py").write_text("VALUE = 9\n", encoding="utf-8")
            qfile = root / "q.json"
            qfile.write_text(json.dumps(_quota_payload()), encoding="utf-8")

            primary_ok = root / "primary_ok.py"
            primary_ok.write_text(
                "import json\n"
                "print(json.dumps({'verdict': 'issues_found', 'summary': 'found 1', 'findings': ["
                "{'severity': 'important', 'file': 'src/app.py', 'line': 1, 'summary': 'magic value', 'failure_scenario': 'hardcoded'}"
                "]}))\n",
                encoding="utf-8",
            )
            secondary_hang = root / "secondary_hang.py"
            secondary_hang.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")

            roles = _v6_roles(
                degrade=True,
                primary_timeout_s=15.0,
                secondary_timeout_s=5.0,
                idle_timeout_s=0.7,
                claude_cmd=[sys.executable, str(primary_ok)],
                gemini_cmd=[sys.executable, str(secondary_hang)],
            )
            s = store.load_slice_state(repo)
            assert s is not None
            vres = verify_mod.run_verify(repo, s, sensitive_globs=roles["sensitive_globs"])
            self.assertEqual(vres["status"], "OK")
            store.save_slice_state(repo, s)

            with _EnvPatch({
                "DEV_LOOP_QUOTA_FILE": str(qfile),
                "DEV_LOOP_REVIEWER_CMD": None,
                "DEV_LOOP_REVIEW_TIMEOUT_S": None,
                "DEV_LOOP_REVIEW_IDLE_TIMEOUT_S": None,
            }):
                res = runner.run_review(repo, roles, wait_s=15)

            self.assertEqual(res["status"], "OK", msg=res)
            self.assertEqual(res["review_status"], "COMPLETED")
            self.assertTrue(res["partial_quorum"])
            self.assertEqual(res["reviewers"]["reviewer_1"]["status"], "OK")
            self.assertEqual(res["reviewers"]["reviewer_2"]["status"], "IDLE_TIMEOUT")
            self.assertTrue(res["reviewers"]["reviewer_2"]["same_family_blind"])
            self.assertEqual(len(res["findings"]), 1)

            s_done = store.load_slice_state(repo)
            assert s_done is not None
            self.assertEqual(s_done["review"]["status"], "COMPLETED")
            self.assertTrue(s_done["review"]["partial_quorum"])

            # Verify Section 5 Unverified Surface honestly discloses partial quorum & failed secondary reviewer!
            report_md = review.render_final_report(s_done, {"slices_completed": 1, "review_jobs": 2, "reviewer_seconds": 1.0}, roles=roles)
            self.assertIn("Partial Quorum", report_md)
            self.assertIn("partial quorum", report_md)
            self.assertIn("IDLE_TIMEOUT", report_md)

    def test_strict_l2_still_pauses_when_degrade_false_or_primary_fails(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v6-l2-pause-") as td:
            root = Path(td)
            qfile = root / "q.json"
            qfile.write_text(json.dumps(_quota_payload()), encoding="utf-8")

            ok_py = root / "ok.py"
            ok_py.write_text("import json\nprint(json.dumps({'verdict': 'ok', 'summary': 'ok', 'findings': []}))\n", encoding="utf-8")
            bad_py = root / "bad.py"
            bad_py.write_text("import sys\nsys.exit(1)\n", encoding="utf-8")

            # Case A: degrade=True, but primary (cross-family claude) FAILS and only same-family gemini succeeds -> MUST PAUSE!
            repo_a = _init_repo_with_slice(root / "a", profile="strict", user_requested_strict=True, author_family="gemini")
            (repo_a / "src" / "app.py").write_text("VALUE = 11\n", encoding="utf-8")
            roles_a = _v6_roles(degrade=True, claude_cmd=[sys.executable, str(bad_py)], gemini_cmd=[sys.executable, str(ok_py)])
            sa = store.load_slice_state(repo_a)
            assert sa is not None
            verify_mod.run_verify(repo_a, sa, sensitive_globs=roles_a["sensitive_globs"])
            store.save_slice_state(repo_a, sa)
            with _EnvPatch({"DEV_LOOP_QUOTA_FILE": str(qfile), "DEV_LOOP_REVIEWER_CMD": None}):
                res_a = runner.run_review(repo_a, roles_a, wait_s=10)
            self.assertEqual(res_a["status"], "PAUSED_FOR_DECISION")
            self.assertEqual(res_a["reason"], "INSUFFICIENT_STRICT_REVIEWERS")

            # Case B: degrade=False explicitly, primary succeeds and secondary fails -> MUST PAUSE!
            repo_b = _init_repo_with_slice(root / "b", profile="strict", user_requested_strict=True, author_family="gemini")
            (repo_b / "src" / "app.py").write_text("VALUE = 12\n", encoding="utf-8")
            roles_b = _v6_roles(degrade=False, claude_cmd=[sys.executable, str(ok_py)], gemini_cmd=[sys.executable, str(bad_py)])
            sb = store.load_slice_state(repo_b)
            assert sb is not None
            verify_mod.run_verify(repo_b, sb, sensitive_globs=roles_b["sensitive_globs"])
            store.save_slice_state(repo_b, sb)
            with _EnvPatch({"DEV_LOOP_QUOTA_FILE": str(qfile), "DEV_LOOP_REVIEWER_CMD": None}):
                res_b = runner.run_review(repo_b, roles_b, wait_s=10)
            self.assertEqual(res_b["status"], "PAUSED_FOR_DECISION")
            self.assertEqual(res_b["reason"], "INSUFFICIENT_STRICT_REVIEWERS")

            # Case C: degrade=True, BOTH reviewers fail -> MUST PAUSE ALL_REVIEWERS_FAILED!
            repo_c = _init_repo_with_slice(root / "c", profile="strict", user_requested_strict=True, author_family="gemini")
            (repo_c / "src" / "app.py").write_text("VALUE = 13\n", encoding="utf-8")
            roles_c = _v6_roles(degrade=True, claude_cmd=[sys.executable, str(bad_py)], gemini_cmd=[sys.executable, str(bad_py)])
            sc = store.load_slice_state(repo_c)
            assert sc is not None
            verify_mod.run_verify(repo_c, sc, sensitive_globs=roles_c["sensitive_globs"])
            store.save_slice_state(repo_c, sc)
            with _EnvPatch({"DEV_LOOP_QUOTA_FILE": str(qfile), "DEV_LOOP_REVIEWER_CMD": None}):
                res_c = runner.run_review(repo_c, roles_c, wait_s=10)
            self.assertEqual(res_c["status"], "PAUSED_FOR_DECISION")
            self.assertEqual(res_c["reason"], "ALL_REVIEWERS_FAILED")

            # Case D: degrade=True, secondary family quota exhausted at launch -> runs primary cross-family and completes partial_quorum!
            qfile_low_agy = root / "q_low_agy.json"
            qfile_low_agy.write_text(json.dumps(_quota_payload(claude_rem=80.0, agy_rem=2.0)), encoding="utf-8")
            repo_d = _init_repo_with_slice(root / "d", profile="strict", user_requested_strict=True, author_family="gemini")
            (repo_d / "src" / "app.py").write_text("VALUE = 14\n", encoding="utf-8")
            roles_d = _v6_roles(degrade=True, claude_cmd=[sys.executable, str(ok_py)], gemini_cmd=[sys.executable, str(ok_py)])
            sd = store.load_slice_state(repo_d)
            assert sd is not None
            verify_mod.run_verify(repo_d, sd, sensitive_globs=roles_d["sensitive_globs"])
            store.save_slice_state(repo_d, sd)
            with _EnvPatch({"DEV_LOOP_QUOTA_FILE": str(qfile_low_agy), "DEV_LOOP_REVIEWER_CMD": None}):
                res_d = runner.run_review(repo_d, roles_d, wait_s=10)
            self.assertEqual(res_d["status"], "OK", msg=res_d)
            self.assertEqual(res_d["review_status"], "COMPLETED")
            self.assertTrue(res_d["partial_quorum"])
            self.assertEqual(list(res_d["reviewers"].keys()), ["reviewer_1"])
            self.assertEqual(res_d["reviewers"]["reviewer_1"]["family"], "claude")


class TestV6FinalReportDisclosures(unittest.TestCase):
    def test_render_final_report_surfaces_v6_telemetry_and_unverified_surface(self) -> None:
        s = st.new_slice_state(
            slice_id="sl-v6-rep",
            branch="feat/v6",
            base_sha="abc1234567",
            goal="Fast pipeline report",
            mechanism="speculative + cache",
            non_goals=[],
            acceptance=[],
            requested_profile="strict",
            effective_profile="strict",
            user_requested_strict=True,
            author_family="gemini",
            created_at="2026-12-09T00:00:00+00:00",
        )
        s["verify"] = {
            "tree_sha": "tree111111",
            "manifest_hash": "mh",
            "passed": True,
            "results": [
                {"kind": "gate", "name": "lint", "cmd": "python3 lint.py", "rc": 0, "elapsed_s": 0.2, "ok": True},
                {"kind": "verify", "name": "fe-check", "cmd": "npm run check", "rc": 0, "elapsed_s": 0.0, "ok": True, "cached_subtree": True},
                {"kind": "pass", "name": "A1", "cmd": "python3 lint.py", "rc": 0, "elapsed_s": 0.0, "ok": True, "deduped_from": "gate:lint"},
            ],
            "specimens": [],
            "examiner_changes": {"modified_or_renamed": [], "deleted_tests": [], "config_changed": []},
            "boundary_warnings": [
                {"name": "xorpay-live", "status": "env_unavailable", "detail": "exit 75 EX_TEMPFAIL"},
            ],
            "unconfigured_boundaries": ["src/billing/webhook.py"],
        }
        s["review"] = {
            "status": "COMPLETED",
            "tree_sha": "tree111111",
            "profile": "strict",
            "partial_quorum": True,
            "speculative": True,
            "folded_diff_files": ["i18n/zh-CN.json", "package-lock.json"],
            "findings": [],
            "truncated_count": 0,
            "reviewers": {
                "reviewer_1": {"family": "claude", "model": "m-primary", "status": "OK"},
                "reviewer_2": {"family": "gemini", "model": "m-secondary", "same_family_blind": True, "status": "IDLE_TIMEOUT", "error": "idle timeout after 150s"},
            },
        }
        md = review.render_final_report(s, {"slices_completed": 1, "review_jobs": 2, "reviewer_seconds": 45.0}, commit_sha="def9876543")

        # Section 2: deduped & cached_subtree inline + summary
        self.assertIn("[cached_subtree]", md)
        self.assertIn("[deduped_from=gate:lint]", md)
        self.assertIn("Verify acceleration", md)
        self.assertIn("deduped=1, cached_subtree=1", md)
        # Section 4: Partial Quorum
        self.assertIn("Partial Quorum", md)
        # Section 5: Unverified Surface disclosures
        sec5 = md.split("## 5. Unverified Surface", 1)[1].split("## 6.", 1)[0]
        self.assertIn("partial quorum", sec5)
        self.assertIn("i18n/zh-CN.json", sec5)
        self.assertIn("package-lock.json", sec5)
        self.assertIn("xorpay-live", sec5)
        self.assertIn("env_unavailable", sec5)
        self.assertIn("src/billing/webhook.py", sec5)
        self.assertIn("IDLE_TIMEOUT", sec5)
        # Section 6: Pipeline optimizations
        sec6 = md.split("## 6. Cost & Branch Budget", 1)[1]
        self.assertIn("Pipeline optimizations", sec6)
        self.assertIn("deduped=1", sec6)
        self.assertIn("cached_subtree=1", sec6)
        self.assertIn("speculative_review=true", sec6)
        self.assertIn("folded_diff_files=2", sec6)


if __name__ == "__main__":
    unittest.main()
