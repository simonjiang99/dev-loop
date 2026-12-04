#!/usr/bin/env python3
"""Phase 1 Trust Agent upgrade tests: 9 downgraded gates, 5 preserved hard stops, slim roles.json policy, and finish-run correct_summary."""
from __future__ import annotations

import json
import os
import shutil
import sys
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from devloop import ledger, policy  # noqa: E402
from test_loop import (  # noqa: E402
    ACCEPT_BLOCK,
    F,
    PASS,
    SKILL_DIR,
    _V4Harness,
    load_loop_module,
    reply_json,
    run_git,
)


class TrustPhase1Tests(_V4Harness):

    def _events(self, run_id: str) -> list[dict]:
        p = self.state_path(run_id).with_suffix(".events.jsonl")
        return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]

    # 1. COUNCIL_SPLIT (P4 non-Blocker -> council_settled + followups, never NEEDS_DECISION)
    def test_p1_01_council_split_p4_non_blocker_settles_to_followups(self) -> None:
        tdir = self.create_task("12-04-p1-split", with_design=True, accept=True)
        r1 = self.start(tdir, "--risk", "high")
        run_id = r1["run_id"]
        # High risk starts in P2 (1 reviewer)
        self.write_reply(r1["jobs"][0], PASS)
        self.assertEqual(self.ingest(run_id)["action"], "IMPLEMENT")

        self.code_round(run_id, "x = 1\n", reply_json([F("Important", "app.py", "correctness", line=1)]), PASS)
        self.assertEqual(self.ingest(run_id)["action"], "REWORK")
        council = self.loop("dispute", "--run", run_id, "--id", "F1-1", "--evidence", "intended", "--cite", "app.py:1", expected_rc=0)[1]
        self.assertEqual(council["mode"], "council")
        for job, vote in zip(council["jobs"], ("uphold", "dismiss")):
            self.write_reply(job, json.dumps({"votes": {"F1-1": {"vote": vote, "rationale": "split"}}}))
        nxt = self.ingest(run_id, 0)
        self.assertEqual(nxt["action"], "FINISH_TASK")
        f1 = self.finding(run_id, "F1-1")
        self.assertEqual((f1["status"], f1["council_outcome"]), ("council_settled", "split"))
        self.assertIn("split", f1["close_evidence"].lower())
        self.assertEqual([fu["id"] for fu in self.state(run_id)["task"]["followups"]], ["F1-1"])
        done = self.loop("finish-task", "--run", run_id, "--title", "feat: split", "--summary", "s", expected_rc=0)[1]
        msg = run_git(self.repo, "show", "-s", "--format=%B", done["finished_task"]["work_sha"]).stdout
        self.assertIn("Dev-Loop-Followups: F1-1", msg)
        self.loop("finish-run", "--run", run_id, expected_rc=0)

    # 2. TIER2_DISPUTE (recheck_failed in P2 & P4 -> council if enabled+available, else upheld REVISE_PLAN/REWORK)
    def test_p1_02_recheck_failed_routes_to_council_or_upheld_never_tier2_dispute(self) -> None:
        # (a) Normal risk P4 (normal_council_enabled=false): dispute -> recheck -> still_open -> upheld REWORK, cap -> STOPPED_WITH_EVIDENCE
        tdir = self.create_task("12-04-p1-disp-norm")
        run_id = self.start(tdir, "--config", self.cfg_file(normal_max_code_review_rounds=1))["run_id"]
        self.code_round(run_id, "a = 1\n", reply_json([F("Important", "app.py", "correctness", line=1)]))
        # Round 1 == max_r=1 with open finding and normal_council_enabled=false -> stops immediately!
        stop_cap = self.ingest(run_id, 0)
        self.assertEqual((stop_cap["action"], stop_cap["reason"]), ("STOPPED_WITH_EVIDENCE", "max_rounds_exceeded_with_open_findings"))
        self.loop("finish-run", "--run", run_id, expected_rc=0)
        run_git(self.repo, "checkout", "--", "app.py")
        shutil.rmtree(self.repo / tdir)

        tdir2 = self.create_task("12-04-p1-disp-p4")
        run_id2 = self.start(tdir2)["run_id"]
        self.code_round(run_id2, "a = 1\n", reply_json([F("Important", "app.py", "correctness", line=1)]))
        self.assertEqual(self.ingest(run_id2)["action"], "REWORK")
        rc = self.loop("dispute", "--run", run_id2, "--id", "F1-1", "--evidence", "ok", "--cite", "app.py:1", expected_rc=0)[1]
        self.assertEqual(rc["jobs"][0]["scope"], "recheck")
        self.write_reply(rc["jobs"][0], reply_json(disp={"F1-1": {"status": "still_open", "evidence": "still broken"}}))
        rw = self.ingest(run_id2, 0)
        self.assertEqual(rw["action"], "REWORK")
        self.assertEqual(self.finding(run_id2, "F1-1")["status"], "open")
        self.assertTrue(any(e.get("kind") == "recheck_failed_upheld" and e.get("mode") == "code" for e in self._events(run_id2)))
        self.loop("finish-run", "--run", run_id2, "--abort", expected_rc=0)
        run_git(self.repo, "checkout", "--", "app.py")
        shutil.rmtree(self.repo / tdir2)

        # (b) High risk P4 Blocker recheck_failed -> escalates to council (when available & council not yet run)
        tdir3 = self.create_task("12-04-p1-disp-hi", with_design=True, accept=True)
        r1 = self.start(tdir3, "--risk", "high")
        run_id3 = r1["run_id"]
        self.write_reply(r1["jobs"][0], PASS)
        self.ingest(run_id3)
        self.code_round(run_id3, "b = 1\n", reply_json([F("Blocker", "app.py", "correctness", line=1)]), PASS)
        self.assertEqual(self.ingest(run_id3)["action"], "REWORK")
        rc3 = self.loop("dispute", "--run", run_id3, "--id", "F1-1", "--evidence", "not a bug", "--cite", "app.py:1", expected_rc=0)[1]
        self.assertEqual(rc3["jobs"][0]["scope"], "recheck")
        self.write_reply(rc3["jobs"][0], reply_json(disp={"F1-1": {"status": "still_open", "evidence": "still real"}}))
        c3 = self.ingest(run_id3, 0)
        self.assertEqual((c3["action"], c3["mode"]), ("REVIEW", "council"))
        self.assertTrue(any(e.get("kind") == "recheck_failed_to_council" and e.get("mode") == "code" for e in self._events(run_id3)))
        self.loop("finish-run", "--run", run_id3, "--abort", expected_rc=0)
        run_git(self.repo, "checkout", "--", "app.py")
        shutil.rmtree(self.repo / tdir3)

        # (c) Normal risk P2 recheck_failed -> upheld REVISE_PLAN (never TIER2_DISPUTE)
        tdir4 = self.create_task("12-04-p1-disp-p2", with_design=True)
        r4 = self.start(tdir4)
        run_id4 = r4["run_id"]
        self.write_reply(r4["jobs"][0], reply_json([F("Important", "prd.md", "contract_conflict", line=1)]))
        self.assertEqual(self.ingest(run_id4)["action"], "REVISE_PLAN")
        rc4 = self.loop("dispute", "--run", run_id4, "--id", "P1-1", "--evidence", "ok", "--cite", "prd.md:1", expected_rc=0)[1]
        self.assertEqual(rc4["jobs"][0]["scope"], "recheck")
        self.write_reply(rc4["jobs"][0], reply_json(disp={"P1-1": {"status": "still_open", "evidence": "still conflict"}}))
        rev4 = self.ingest(run_id4, 0)
        self.assertEqual(rev4["action"], "REVISE_PLAN")
        self.assertEqual(self.finding(run_id4, "P1-1")["status"], "open")
        self.assertTrue(any(e.get("kind") == "recheck_failed_upheld" and e.get("mode") == "plan" for e in self._events(run_id4)))
        self.loop("finish-run", "--run", run_id4, "--abort", expected_rc=0)

    # 3. LEDGER_REOPEN (P2 & P4 prose reopen rejected; legacy ledger_reopened auto-settled in _route)
    def test_p1_03_ledger_reopen_prose_rejected_and_legacy_auto_settled(self) -> None:
        self.loop("ledger", "add", "--kind", "waive_class", "--class", "correctness", "--glob", "app.py", "--text", "waived code", expected_rc=0)
        tdir = self.create_task("12-04-p1-ledger", with_design=True)
        self.loop("ledger", "add", "--kind", "waive_class", "--class", "untestable_acceptance", "--glob", f"{tdir}/prd.md", "--text", "waived plan", expected_rc=0)
        run_git(self.repo, "add", ledger.LEDGER_REL)
        run_git(self.repo, "commit", "-m", "commit decision ledger")

        r1 = self.start(tdir)
        run_id = r1["run_id"]
        # P2 prose reopen rejected -> ledger_settled -> IMPLEMENT
        self.write_reply(r1["jobs"][0], reply_json([
            F("Important", "prd.md", "untestable_acceptance", reopens="DEC-2", evidence="prose claim"),
        ]))
        self.assertEqual(self.ingest(run_id, 0)["action"], "IMPLEMENT")
        p1 = self.finding(run_id, "P1-1")
        self.assertEqual((p1["status"], p1["ledger_id"], p1["close_source"]), ("ledger_settled", "DEC-2", "ledger:DEC-2"))
        self.assertTrue(any(e.get("kind") == "ledger_reopen_rejected_prose" and e.get("id") == "P1-1" for e in self._events(run_id)))

        # P4 prose reopen rejected -> ledger_settled -> FINISH_TASK
        self.code_round(run_id, "x = 1\n", reply_json([
            F("Important", "app.py", "correctness", reopens="DEC-1", evidence="prose reopen"),
        ]))
        self.assertEqual(self.ingest(run_id, 0)["action"], "FINISH_TASK")
        f1 = self.finding(run_id, "F1-1")
        self.assertEqual((f1["status"], f1["ledger_id"], f1["close_source"]), ("ledger_settled", "DEC-1", "ledger:DEC-1"))
        self.assertTrue(any(e.get("kind") == "ledger_reopen_rejected_prose" and e.get("id") == "F1-1" for e in self._events(run_id)))

        # Legacy ledger_reopened entry injected into state is auto-settled by _route (never NEEDS_DECISION)
        st = self.state(run_id)
        st["task"]["findings"].append({
            "id": "F9-1", "mode": "code", "slot": "reviewer_1", "round": 1,
            "severity": "important", "class": "correctness", "file": "app.py", "line": "1",
            "summary": "legacy", "failure_scenario": "f", "status": "ledger_reopened",
            "ledger_id": "DEC-1", "dispute_count": 0,
        })
        self.state_path(run_id).write_text(json.dumps(st), encoding="utf-8")
        nxt = self.loop("next", "--run", run_id, expected_rc=0)[1]
        self.assertEqual(nxt["action"], "FINISH_TASK")
        f9 = self.finding(run_id, "F9-1")
        self.assertEqual((f9["status"], f9["close_source"]), ("ledger_settled", "ledger:DEC-1"))
        self.loop("finish-run", "--run", run_id, "--abort", expected_rc=0)

    # 4. PLAN_MODIFIED_AFTER_P2 (exhausted p2_reentry -> STOPPED_WITH_EVIDENCE with candidate_tree=None)
    def test_p1_04_plan_modified_after_p2_stops_with_evidence_no_candidate_tree(self) -> None:
        tdir = self.create_task("12-04-p1-reentry", with_design=True)
        r1 = self.start(tdir)
        run_id = r1["run_id"]
        self.write_reply(r1["jobs"][0], PASS)
        self.assertEqual(self.ingest(run_id)["action"], "IMPLEMENT")

        # 1st plan modification uses the 1 allowed p2_reentry
        (self.repo / tdir / "design.md").write_text("# Design\nRevision 1.\n")
        re1 = self.loop("next", "--run", run_id, expected_rc=0)[1]
        self.assertEqual((re1["action"], re1["mode"]), ("REVIEW", "plan"))
        self.write_reply(re1["jobs"][0], PASS)
        self.assertEqual(self.ingest(run_id)["action"], "IMPLEMENT")

        # 2nd plan modification exhausts p2_reentry -> STOPPED_WITH_EVIDENCE with candidate_tree=None (skips pin_tree_ref)
        (self.repo / tdir / "design.md").write_text("# Design\nRevision 2.\n")
        stop = self.loop("next", "--run", run_id, expected_rc=0)[1]
        self.assertEqual((stop["action"], stop["reason"]), ("STOPPED_WITH_EVIDENCE", "plan_modified_after_p2_budget_exhausted"))
        self.assertIsNone(stop["candidate_tree"])
        self.assertIsNone(self.state(run_id)["task"].get("evidence_ref"))
        self.assertTrue(Path(stop["evidence_path"]).is_file())
        self.assertTrue(Path(stop["evidence_path"]).with_name("evidence.md").is_file())
        done = self.loop("finish-run", "--run", run_id, expected_rc=0)[1]
        self.assertEqual((done["action"], done["run_status"]), ("DONE", "stopped_with_evidence"))

    # 5. PLAN_RISK_UNRESOLVED (non-irreversible auto-revise -> stop; irreversible upheld/unavailable stays NEEDS_DECISION)
    def test_p1_05_plan_risk_unresolved_auto_revise_vs_irreversible_hard_stop(self) -> None:
        # (a) Non-irreversible (contract_conflict anchored to user_request -> non-carryable) on high-risk: 1 auto-revise -> STOPPED_WITH_EVIDENCE
        tdir = self.create_task("12-04-p1-plan-nonirrev", with_design=True, accept=True)
        r1 = self.start(tdir, "--risk", "high")
        run_id = r1["run_id"]
        self.write_reply(r1["jobs"][0], reply_json([F("Important", "prd.md", "contract_conflict", line=1, evidence_ref="user_request:1")]))
        self.assertEqual(self.ingest(run_id)["action"], "REVISE_PLAN")
        (self.repo / tdir / "prd.md").write_text("# PRD\nRev 2.\n" + ACCEPT_BLOCK)
        r2 = self.loop("next", "--run", run_id, expected_rc=0)[1]
        self.write_reply(r2["jobs"][0], reply_json(disp={"P1-1": {"status": "still_open"}}))
        c = self.ingest(run_id)
        self.assertEqual(c["mode"], "council")
        for j, v in zip(c["jobs"], ("uphold", "dismiss")):
            self.write_reply(j, json.dumps({"votes": {"P1-1": v}}))
        rev = self.ingest(run_id, 0)
        self.assertEqual(rev["action"], "REVISE_PLAN")
        self.assertEqual(self.state(run_id)["task"]["p2_split_rework_used"], 1)
        self.assertTrue(any(e.get("kind") == "p2_auto_revise" for e in self._events(run_id)))
        (self.repo / tdir / "prd.md").write_text("# PRD\nRev 3.\n" + ACCEPT_BLOCK)
        r3 = self.loop("next", "--run", run_id, expected_rc=0)[1]
        self.write_reply(r3["jobs"][0], reply_json(disp={"P1-1": {"status": "still_open"}}))
        stop = self.ingest(run_id, 0)
        self.assertEqual((stop["action"], stop["reason"]), ("STOPPED_WITH_EVIDENCE", "plan_risk_unresolved_budget_exhausted"))
        self.loop("finish-run", "--run", run_id, expected_rc=0)
        shutil.rmtree(self.repo / tdir)

        # (b) High-risk irreversible upheld by council -> 1 bounded revision -> R3 still open -> PRESERVED NEEDS_DECISION PLAN_RISK_UNRESOLVED
        tdir2 = self.create_task("12-04-p1-plan-irrev-upheld", with_design=True, accept=True)
        q1 = self.start(tdir2, "--risk", "high")
        rid2 = q1["run_id"]
        self.write_reply(q1["jobs"][0], reply_json([F("Blocker", "design.md", "irreversible", line=1)]))
        self.ingest(rid2)
        (self.repo / tdir2 / "design.md").write_text("# Design\nDrop table.\n")
        q2 = self.loop("next", "--run", rid2, expected_rc=0)[1]
        self.write_reply(q2["jobs"][0], reply_json(disp={"P1-1": {"status": "still_open"}}))
        cq = self.ingest(rid2)
        for j in cq["jobs"]:
            self.write_reply(j, '{"votes": {"P1-1": "uphold"}}')
        self.assertEqual(self.ingest(rid2, 0)["action"], "REVISE_PLAN")
        (self.repo / tdir2 / "design.md").write_text("# Design\nDrop table v3.\n")
        q3 = self.loop("next", "--run", rid2, expected_rc=0)[1]
        self.write_reply(q3["jobs"][0], reply_json(disp={"P1-1": {"status": "still_open"}}))
        nd = self.ingest(rid2, 20)
        self.assertEqual((nd["action"], nd["gate"]), ("NEEDS_DECISION", "PLAN_RISK_UNRESOLVED"))
        self.loop("finish-run", "--run", rid2, "--abort", expected_rc=0)
        shutil.rmtree(self.repo / tdir2)

        # (c) High-risk irreversible with council unavailable -> PRESERVED NEEDS_DECISION PLAN_RISK_UNRESOLVED
        tdir3 = self.create_task("12-04-p1-plan-irrev-nocouncil", with_design=True, accept=True)
        u1 = self.start(tdir3, "--risk", "high", "--config", self.cfg_file(max_council_runs=0))
        rid3 = u1["run_id"]
        self.write_reply(u1["jobs"][0], reply_json([F("Blocker", "design.md", "irreversible", line=1)]))
        self.ingest(rid3)
        (self.repo / tdir3 / "design.md").write_text("# Design\nDrop table 2.\n")
        u2 = self.loop("next", "--run", rid3, expected_rc=0)[1]
        self.write_reply(u2["jobs"][0], reply_json(disp={"P1-1": {"status": "still_open"}}))
        nd3 = self.ingest(rid3, 20)
        self.assertEqual((nd3["action"], nd3["gate"]), ("NEEDS_DECISION", "PLAN_RISK_UNRESOLVED"))
        self.loop("finish-run", "--run", rid3, "--abort", expected_rc=0)

    # 6. TIER2_MAX_ROUNDS_EXCEEDED (roles.json defaults, cap=4, Blocker never self-waived -> STOPPED_WITH_EVIDENCE)
    def test_p1_06_roles_defaults_cap4_and_blocker_stops_with_evidence(self) -> None:
        rpol = json.loads((SKILL_DIR / "roles.json").read_text(encoding="utf-8"))["review_policy"]
        self.assertEqual(rpol["normal_max_code_review_rounds"], 2)
        self.assertEqual(rpol["max_code_review_rounds"], 3)
        self.assertEqual(rpol["max_auto_blocker_rounds"], 4)
        self.assertEqual(rpol["p2_default_reviewers"], 0)
        self.assertEqual(rpol["p2_high_risk_reviewers"], 1)
        self.assertEqual(rpol["p4_default_reviewers"], 1)
        self.assertEqual(rpol["p4_high_risk_reviewers"], 2)
        self.assertIs(rpol["normal_council_enabled"], False)

        # policy.p4_auto_round_ok defaults to max_auto_rounds=4
        closed_prev = {"id": "F1-0", "mode": "code", "round": 1, "severity": "blocker", "status": "closed", "closed_in_code_round": 3}
        blocker = {"id": "F1-1", "mode": "code", "round": 1, "severity": "blocker", "status": "open"}
        self.assertTrue(policy.p4_auto_round_ok([closed_prev, blocker], 3, {"2": 2, "3": 1}, base_rounds=3, auto_rounds_used=0)[0])
        self.assertEqual(policy.p4_auto_round_ok([closed_prev, blocker], 4, {"2": 2, "3": 1, "4": 1}, base_rounds=3, auto_rounds_used=1),
                         (False, "auto_round_cap_reached"))

        # Normal-risk Blocker at round cap (2) -> STOPPED_WITH_EVIDENCE, never self-waived
        tdir = self.create_task("12-04-p1-cap-blocker")
        run_id = self.start(tdir)["run_id"]
        self.code_round(run_id, "v = 1\n", reply_json([F("Blocker", "app.py", "correctness", line=1)]))
        self.assertEqual(self.ingest(run_id)["action"], "REWORK")
        self.code_round(run_id, "v = 2\n", reply_json(disp={"F1-1": {"status": "still_open", "evidence": "still broken"}}))
        stop = self.ingest(run_id, 0)
        self.assertEqual((stop["action"], stop["reason"]), ("STOPPED_WITH_EVIDENCE", "max_rounds_exceeded_with_open_findings"))
        self.assertEqual(self.finding(run_id, "F1-1")["status"], "open")
        self.loop("finish-run", "--run", run_id, expected_rc=0)
        run_git(self.repo, "checkout", "--", "app.py")
        shutil.rmtree(self.repo / tdir)

        # High-risk fresh non-critical Important at round cap (3) opens council
        tdir2 = self.create_task("12-04-p1-cap-hi", with_design=True, accept=True)
        r1 = self.start(tdir2, "--risk", "high")
        rid2 = r1["run_id"]
        self.write_reply(r1["jobs"][0], PASS)
        self.ingest(rid2)
        self.code_round(rid2, "h = 1\n", reply_json([F("Important", "app.py", "correctness", line=1)]), PASS)
        self.assertEqual(self.ingest(rid2)["action"], "REWORK")
        self.code_round(rid2, "h = 2\n", reply_json(disp={"F1-1": {"status": "still_open"}}))
        self.assertEqual(self.ingest(rid2)["action"], "REWORK")
        self.code_round(rid2, "h = 3\n", reply_json(disp={"F1-1": {"status": "still_open"}}))
        council = self.ingest(rid2, 0)
        self.assertEqual((council["action"], council["mode"]), ("REVIEW", "council"))
        self.loop("finish-run", "--run", rid2, "--abort", expected_rc=0)

    # 7. UNRESOLVED_LIVE_FINDINGS (deferred_to_p4 -> p4_still_open REWORK; other live state -> STOPPED_WITH_EVIDENCE)
    def test_p1_07_unresolved_live_findings_deferred_and_invariant_stop(self) -> None:
        tdir = self.create_task("12-04-p1-live")
        run_id = self.start(tdir)["run_id"]
        self.code_round(run_id, "x = 1\n", PASS)
        self.assertEqual(self.ingest(run_id)["action"], "FINISH_TASK")

        # (a) deferred_to_p4 auto-transitions via p4_still_open -> REWORK
        st = self.state(run_id)
        st["task"]["findings"].append({
            "id": "P1-9", "mode": "plan", "slot": "ghost", "round": 1,
            "severity": "important", "class": "untestable_acceptance",
            "file": "prd.md", "line": "", "summary": "s", "failure_scenario": "f",
            "status": "deferred_to_p4", "verify_by": "pytest", "dispute_count": 0,
        })
        self.state_path(run_id).write_text(json.dumps(st), encoding="utf-8")
        rw = self.loop("next", "--run", run_id, expected_rc=0)[1]
        self.assertEqual(rw["action"], "REWORK")
        self.assertEqual(self.finding(run_id, "P1-9")["status"], "open")

        # (b) Other stuck live status (e.g. disputed owned by ghost slot not in reviewer_names) -> STOPPED_WITH_EVIDENCE
        st2 = self.state(run_id)
        st2["task"]["findings"][0]["status"] = "disputed"
        self.state_path(run_id).write_text(json.dumps(st2), encoding="utf-8")
        stop = self.loop("next", "--run", run_id, expected_rc=0)[1]
        self.assertEqual((stop["action"], stop["reason"]), ("STOPPED_WITH_EVIDENCE", "unresolved_live_findings_invariant"))
        self.loop("finish-run", "--run", run_id, expected_rc=0)

    # 8. TIER2_HOOK_MODIFIED_TREE (1st time auto-reset --mixed + FIX_CHECKS; 2nd time non-idempotent -> STOPPED_WITH_EVIDENCE)
    def test_p1_08_hook_modified_tree_auto_reset_once_and_non_idempotent_stop(self) -> None:
        hook = self.repo / ".git" / "hooks" / "pre-commit"
        # (a) Idempotent formatter hook: formats app.py once -> auto-reset -> re-snapshot even at round == max_r -> PASS
        hook.write_text(
            "#!/bin/sh\n"
            "if ! grep -q '# formatted' app.py; then\n"
            "  printf '# formatted\\n' >> app.py\n"
            "  git add app.py\n"
            "fi\n",
            encoding="utf-8",
        )
        hook.chmod(0o755)
        try:
            tdir = self.create_task("12-04-p1-hook-ok")
            run_id = self.start(tdir, "--config", self.cfg_file(normal_max_code_review_rounds=1))["run_id"]
            base_sha = self.state(run_id)["task"]["base_sha"]
            self.code_round(run_id, "ok = 1\n", PASS)
            self.assertEqual(self.ingest(run_id)["action"], "FINISH_TASK")

            hk = self.loop("finish-task", "--run", run_id, "--title", "feat: hook", "--summary", "s", expected_rc=0)[1]
            self.assertEqual((hk["action"], hk["reason"], hk["hook_recoveries"]), ("FIX_CHECKS", "HOOK_MODIFIED_TREE_REVERIFY", 1))
            self.assertEqual(run_git(self.repo, "rev-parse", "HEAD").stdout.strip(), base_sha)
            self.assertIn("# formatted", (self.repo / "app.py").read_text(encoding="utf-8"))
            st = self.state(run_id)["task"]
            self.assertIsNone(st["finish"]["stage"])
            self.assertIsNone(st["finish"]["work_sha"])
            self.assertTrue(any(e.get("kind") == "hook_modified_tree_auto_reset" for e in self._events(run_id)))

            # Calling `next` before re-snapshot also prompts FIX_CHECKS (never prematurely FINISH_TASK)
            nxt = self.loop("next", "--run", run_id, expected_rc=0)[1]
            self.assertEqual((nxt["action"], nxt["reason"]), ("FIX_CHECKS", "HOOK_MODIFIED_TREE_REVERIFY"))

            # Re-snapshot succeeds cleanly even though round was already at normal_max_code_review_rounds=1
            sn2 = self.snapshot(run_id)
            self.assertEqual(sn2["action"], "REVIEW")
            for j in sn2["jobs"]:
                self.write_reply(j, PASS)
            self.assertEqual(self.ingest(run_id)["action"], "FINISH_TASK")
            done = self.loop("finish-task", "--run", run_id, "--title", "feat: hook", "--summary", "s", expected_rc=0)[1]
            self.assertEqual(done["action"], "FINISH_RUN")
            self.assertIn("# formatted", run_git(self.repo, "show", f"{done['work_sha']}:app.py").stdout)
            self.loop("finish-run", "--run", run_id, expected_rc=0)

            # (b) Non-idempotent hook mutating on every commit -> 2nd time hits STOPPED_WITH_EVIDENCE
            hook.write_text(
                "#!/bin/sh\n"
                "printf '# mut\\n' >> app.py\n"
                "git add app.py\n",
                encoding="utf-8",
            )
            hook.chmod(0o755)
            tdir2 = self.create_task("12-04-p1-hook-bad")
            rid2 = self.start(tdir2)["run_id"]
            self.code_round(rid2, "ok = 2\n", PASS)
            self.assertEqual(self.ingest(rid2)["action"], "FINISH_TASK")
            hk1 = self.loop("finish-task", "--run", rid2, "--title", "feat: bad", "--summary", "s", expected_rc=0)[1]
            self.assertEqual((hk1["action"], hk1["reason"]), ("FIX_CHECKS", "HOOK_MODIFIED_TREE_REVERIFY"))
            sn_b = self.snapshot(rid2)
            for j in sn_b["jobs"]:
                self.write_reply(j, PASS)
            self.assertEqual(self.ingest(rid2)["action"], "FINISH_TASK")
            stop = self.loop("finish-task", "--run", rid2, "--title", "feat: bad", "--summary", "s", expected_rc=0)[1]
            self.assertEqual((stop["action"], stop["reason"]), ("STOPPED_WITH_EVIDENCE", "non_idempotent_commit_hook"))
            self.loop("finish-run", "--run", rid2, expected_rc=0)
        finally:
            hook.unlink(missing_ok=True)

    # 9. TIER2_SENSITIVE split (soft sensitive_globs -> audit notice + 2nd reviewer, never halt; protected_globs -> NEEDS_DECISION)
    #    + preserved TIER2_HARNESS_DRIFT and TIER2_SUPPRESSION hard stops
    def test_p1_09_sensitive_split_and_preserved_hard_stops(self) -> None:
        self.commit({
            ".devloop/manifest.json": json.dumps({"schema": 1, "protect": ["core/secret.py"]}),
            "core/secret.py": "SECRET = 1\n",
            "conftest.py": "import pytest\n",
        })
        # (a) Soft sensitive hit (auth/session.py) -> escalates P4 1->2, records sensitive_audit_notice, never halts
        tdir = self.create_task("12-04-p1-soft-sens")
        run_id = self.start(tdir)["run_id"]
        self.assertEqual(self.state(run_id)["task"]["p4_slots"], ["reviewer_1"])
        snap = self.code_round(run_id, "s = 1\n", PASS, PASS, extra_files={"auth/session.py": "tok = 1\n"})
        self.assertEqual([j["slot"] for j in snap["jobs"]], ["reviewer_1", "reviewer_2"])
        self.assertTrue(any(e.get("kind") == "p4_escalated_second_reviewer" for e in self._events(run_id)))
        self.assertEqual(self.ingest(run_id, 0)["action"], "FINISH_TASK")
        done = self.loop("finish-task", "--run", run_id, "--title", "feat: soft", "--summary", "s", expected_rc=0)[1]
        ev = json.loads(Path(done["evidence_path"]).read_text(encoding="utf-8"))
        self.assertEqual(ev["sensitive_audit_notice"], ["auth/session.py"])
        msg = run_git(self.repo, "show", "-s", "--format=%B", done["work_sha"]).stdout
        self.assertIn("Dev-Loop-Sensitive-Audit: auth/session.py", msg)
        self.loop("finish-run", "--run", run_id, expected_rc=0)

        # (b) Protected path hit (core/secret.py) -> PRESERVED NEEDS_DECISION TIER2_SENSITIVE
        tdir2 = self.create_task("12-04-p1-prot-sens")
        rid2 = self.start(tdir2)["run_id"]
        self.code_round(rid2, "s = 2\n", PASS, PASS, extra_files={"core/secret.py": "SECRET = 2\n"})
        nd = self.ingest(rid2, 20)
        self.assertEqual((nd["action"], nd["gate"], nd["sensitive_hits"]), ("NEEDS_DECISION", "TIER2_SENSITIVE", ["core/secret.py"]))
        self.loop("finish-run", "--run", rid2, "--abort", expected_rc=0)
        run_git(self.repo, "checkout", "--", "app.py", "core/secret.py")
        shutil.rmtree(self.repo / tdir2)

        # (c) Preserved TIER2_HARNESS_DRIFT & TIER2_SUPPRESSION hard stops
        tdir3 = self.create_task("12-04-p1-hard-stops")
        rid3 = self.start(tdir3)["run_id"]
        (self.repo / "app.py").write_text("import os  # noqa: F401\n")
        nd_sup = self.snapshot(rid3, "--request-approval", expected_rc=20)
        self.assertEqual((nd_sup["action"], nd_sup["gate"]), ("NEEDS_DECISION", "TIER2_SUPPRESSION"))
        run_git(self.repo, "checkout", "--", "app.py")
        (self.repo / "conftest.py").write_text("import pytest\nDRIFT = 1\n")
        (self.repo / "app.py").write_text("clean = 1\n")
        nd_har = self.snapshot(rid3, "--request-approval", expected_rc=20)
        self.assertEqual((nd_har["action"], nd_har["gate"]), ("NEEDS_DECISION", "TIER2_HARNESS_DRIFT"))
        self.loop("finish-run", "--run", rid3, "--abort", expected_rc=0)

    # 10. Slim P2 skip/exceptions + P4 1->2 auto-escalation on all 3 impact triggers + normal_council_enabled=false
    def test_p1_10_slim_p2_rules_and_p4_impact_escalation_triggers(self) -> None:
        # (a) Normal risk + design.md + executable acceptance -> skips P2!
        t_skip = self.create_task("12-04-p1-p2-skip", with_design=True, accept=True)
        r_skip = self.start(t_skip)
        self.assertEqual(r_skip["action"], "IMPLEMENT")
        self.assertFalse(self.state(r_skip["run_id"])["task"]["needs_p2"])
        self.loop("finish-run", "--run", r_skip["run_id"], "--abort", expected_rc=0)
        shutil.rmtree(self.repo / t_skip)

        # (b) Normal risk + design.md + NO executable acceptance -> triggers P2 (1 reviewer)
        t_noacc = self.create_task("12-04-p1-p2-noacc", with_design=True, accept=False)
        r_noacc = self.start(t_noacc)
        self.assertEqual((r_noacc["action"], r_noacc["mode"], len(r_noacc["jobs"])), ("REVIEW", "plan", 1))
        self.loop("finish-run", "--run", r_noacc["run_id"], "--abort", expected_rc=0)
        shutil.rmtree(self.repo / t_noacc)

        # (c) Normal risk + design.md + executable acceptance + --sensitive-scope -> triggers P2 (1 reviewer)
        t_cli = self.create_task("12-04-p1-p2-cli", with_design=True, accept=True)
        r_cli = self.start(t_cli, "--sensitive-scope", "auth/login.py")
        self.assertEqual((r_cli["action"], r_cli["mode"], len(r_cli["jobs"])), ("REVIEW", "plan", 1))
        self.loop("finish-run", "--run", r_cli["run_id"], "--abort", expected_rc=0)
        shutil.rmtree(self.repo / t_cli)

        # (d) Normal risk + prd.md sensitive_scope fence + executable acceptance -> triggers P2 (1 reviewer)
        t_prd = self.create_task("12-04-p1-p2-prd", accept=True)
        with open(self.repo / t_prd / "prd.md", "a", encoding="utf-8") as fh:
            fh.write("\n```sensitive_scope\n- auth/login.py\n```\n")
        r_prd = self.start(t_prd)
        self.assertEqual((r_prd["action"], r_prd["mode"], len(r_prd["jobs"])), ("REVIEW", "plan", 1))
        self.loop("finish-run", "--run", r_prd["run_id"], "--abort", expected_rc=0)
        shutil.rmtree(self.repo / t_prd)

        # (e) Normal risk P4 starts with 1 slot; escalates 1->2 on rule_or_test_hits and line_delta > 120
        for label, body, extra in (
            ("rule-test", "x = 1\n", {"tests/test_app.py": "def test_ok():\n    assert True\n"}),
            ("big-diff", "".join(f"line_{i} = {i}\n" for i in range(130)), None),
        ):
            td = self.create_task(f"12-04-p1-esc-{label}")
            rid = self.start(td)["run_id"]
            st0 = self.state(rid)
            self.assertEqual(st0["reviewer_names"], ["reviewer_1", "reviewer_2"])
            self.assertEqual(st0["task"]["p4_slots"], ["reviewer_1"])
            sn = self.code_round(rid, body, PASS, PASS, extra_files=extra)
            self.assertEqual([j["slot"] for j in sn["jobs"]], ["reviewer_1", "reviewer_2"], label)
            self.assertTrue(any(e.get("kind") == "p4_escalated_second_reviewer" for e in self._events(rid)), label)
            self.loop("finish-run", "--run", rid, "--abort", expected_rc=0)
            run_git(self.repo, "checkout", "--", "app.py")
            if extra:
                for p in extra:
                    (self.repo / p).unlink(missing_ok=True)
            shutil.rmtree(self.repo / td)

    # 11. Auto correct_summary in cmd_finish_run (reuses compute_correct_report, best-effort)
    def test_p1_11_finish_run_auto_correct_summary(self) -> None:
        # Clean repo with no repeated clusters -> correct_summary omitted
        t0 = self.create_task("12-04-p1-cr-empty")
        rid0 = self.start(t0)["run_id"]
        done0 = self.loop("finish-run", "--run", rid0, "--abort", expected_rc=0)[1]
        self.assertNotIn("correct_summary", done0)
        shutil.rmtree(self.repo / t0)

        # Seed two tasks whose findings get withdrawn with the same cluster signature -> correct_summary populated
        for idx in (1, 2):
            td = self.create_task(f"12-04-p1-cr-{idx}")
            rid = self.start(td)["run_id"]
            self.code_round(rid, f"v = {idx}\n", reply_json([F("Important", "app.py", "correctness", line=1)]))
            self.assertEqual(self.ingest(rid)["action"], "REWORK")
            rc = self.loop("dispute", "--run", rid, "--id", "F1-1", "--evidence", "false positive", "--cite", "app.py:1", expected_rc=0)[1]
            self.write_reply(rc["jobs"][0], reply_json(disp={"F1-1": {"status": "withdrawn", "evidence": "agreed"}}))
            self.assertEqual(self.ingest(rid)["action"], "FINISH_TASK")
            self.loop("finish-task", "--run", rid, "--title", f"feat: cr {idx}", "--summary", "s", expected_rc=0)
            done = self.loop("finish-run", "--run", rid, expected_rc=0)[1]
            if idx == 2:
                self.assertIn("correct_summary", done)
                cs = done["correct_summary"]
                self.assertGreaterEqual(cs["clusters_count"], 1)
                self.assertLessEqual(len(cs["top_clusters"]), 5)
                # Cross-check against standalone compute_correct_report helper
                loop_mod = load_loop_module()
                direct = loop_mod.compute_correct_report([str(self.rt())], min_count=2)
                self.assertEqual(cs["clusters_count"], len(direct["clusters"]))
                self.assertEqual(cs["top_clusters"], direct["clusters"][:5])

    # 12. v3 untouched + cmd_replay reflects Phase 1 rules (stopped_with_evidence_after, irreversible-only P2 halts)
    def test_p1_12_v3_untouched_and_replay_phase1_accounting(self) -> None:
        # v3 keeps legacy TIER2_PLAN_UNRESOLVED untouched
        v3_cfg = self.base_cfg()
        v3_cfg["schema_version"] = 3
        v3_cfg["review_policy"]["p2_default_reviewers"] = 1
        v3_path = Path(self._tmp.name) / "v3-p1.json"
        v3_path.write_text(json.dumps(v3_cfg), encoding="utf-8")
        t_v3 = self.create_task("12-04-p1-v3", with_design=True)
        r_v3 = self.start(t_v3, "--config", str(v3_path))
        rid_v3 = r_v3["run_id"]
        self.write_reply(r_v3["jobs"][0], '{"new": [{"file": "design.md", "summary": "missing rollback"}]}')
        self.assertEqual(self.ingest(rid_v3)["action"], "REVISE_PLAN")
        (self.repo / t_v3 / "implement.md").write_text("# Revised\n")
        d_v3 = self.loop("next", "--run", rid_v3, expected_rc=0)[1]
        self.write_reply(d_v3["jobs"][0], '{"dispositions": {"P1-1": {"status": "still_open"}}}')
        halt_v3 = self.ingest(rid_v3, 20)
        self.assertEqual(halt_v3["action"], "TIER2_PLAN_UNRESOLVED")
        self.loop("finish-run", "--run", rid_v3, "--abort", expected_rc=0)
        shutil.rmtree(self.repo / t_v3)

        # Replay on a v4 normal-risk P2 task with non-irreversible Blocker untestable_acceptance -> p2_r2_halts.after == 0, stopped_with_evidence_after >= 1
        t_rep = self.create_task("12-04-p1-rep", with_design=True)
        r1 = self.start(t_rep)
        rid = r1["run_id"]
        self.write_reply(r1["jobs"][0], reply_json([F("Blocker", "prd.md", "untestable_acceptance", line=1)]))
        self.ingest(rid)
        (self.repo / t_rep / "prd.md").write_text("# PRD\nRev 2.\n")
        r2 = self.loop("next", "--run", rid, expected_rc=0)[1]
        self.write_reply(r2["jobs"][0], reply_json(disp={"P1-1": {"status": "still_open"}}))
        self.ingest(rid)
        self.loop("finish-run", "--run", rid, expected_rc=0)

        rep = self.loop("replay", "--runtime-dir", str(self.rt()), "--summary-only", expected_rc=0)[1]
        self.assertEqual(rep["p2_r2_halts"]["after"], 0)
        self.assertGreaterEqual(rep["p2_r2_halts"]["stopped_with_evidence_after"], 1)
        self.assertEqual(rep["p4_r3_halts"]["after"], 0)


if __name__ == "__main__":
    unittest.main()
