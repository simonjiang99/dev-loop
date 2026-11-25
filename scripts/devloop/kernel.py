"""Pure obligation state machine: step(task, event) -> (task, effects).

No I/O and no LLM calls. The caller persists the task and appends the returned effects to the event log.
"""

from __future__ import annotations

from typing import Any

TERMINAL_STATES = ("PASS", "STOPPED_WITH_EVIDENCE", "NEEDS_DECISION")
# Statuses that still demand work or a decision before a task can PASS.
LIVE = {"open", "disputed", "recheck_failed", "deferred_to_p4", "council_pending", "ledger_reopened"}
CLOSED = {"closed", "withdrawn", "accepted_dispute", "council_settled", "ledger_settled"}

# event type -> (allowed source statuses, target status)
TRANSITIONS: dict[str, tuple[set[str], str]] = {
    "defer": ({"open"}, "deferred_to_p4"),
    "auto_defer": ({"open"}, "deferred_to_p4"),
    "council_open": ({"open", "disputed"}, "council_pending"),
    "council_uphold": ({"council_pending"}, "open"),
    "council_settle": ({"council_pending"}, "council_settled"),
    "council_withdraw": ({"council_pending"}, "withdrawn"),
    "council_defer": ({"council_pending"}, "deferred_to_p4"),
    "p4_still_open": ({"deferred_to_p4"}, "open"),
    "ledger_reopen_accept": ({"ledger_reopened"}, "open"),
}
# Non-refillable per-task budgets (default limits; review_policy may lower them, never refill them).
BUDGETS = {"council_runs": 2, "council_rework": 1, "p2_reentry": 1}
DEFER_EVENTS = {"defer", "auto_defer", "council_defer"}
# Every event of these types must carry these non-empty fields (checked before any write).
REQUIRES = {
    "defer": ("verify_by",), "auto_defer": ("verify_by",), "council_defer": ("verify_by", "council_outcome"),
    "council_uphold": ("council_outcome",), "council_settle": ("council_outcome",), "council_withdraw": ("council_outcome",),
}
CLOSE_FIELDS = ("close_source", "close_evidence", "council_outcome", "ledger_id")


class KernelError(ValueError):
    pass


def locked(f: dict[str, Any]) -> bool:
    """P2_LOCKED: Blockers and irreversible / contract_conflict findings are never deferred to P4."""
    return f.get("severity") == "blocker" or f.get("class") in ("irreversible", "contract_conflict")


def budget_left(task: dict[str, Any], name: str, limit: int | None = None) -> int:
    cap = BUDGETS[name] if limit is None else min(int(limit), BUDGETS[name])
    return max(0, cap - int((task.get("budgets") or {}).get(name, 0)))


def check_invariants(task: dict[str, Any]) -> list[str]:
    errs: list[str] = []
    fs = task.get("findings") or []
    if task.get("terminal_state") == "PASS" and (live := [f.get("id") for f in fs if f.get("status") in LIVE]):
        errs.append(f"I1: PASS with live findings {live}")
    for f in fs:
        st = f.get("status")
        if st in CLOSED and not any(f.get(k) for k in CLOSE_FIELDS):
            errs.append(f"I2: {f.get('id')} is {st} without a close source")
        if st == "deferred_to_p4" and locked(f):
            errs.append(f"I3: locked {f.get('id')} is deferred_to_p4")
        if st not in LIVE | CLOSED:
            errs.append(f"I5: {f.get('id')} has unknown status {st!r}")
    for k, v in (task.get("budgets") or {}).items():
        if k not in BUDGETS or not 0 <= int(v) <= BUDGETS[k]:
            errs.append(f"I4: budget {k}={v} outside [0, {BUDGETS.get(k)}]")
    return errs


def step(task: dict[str, Any], event: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Validate everything first, then write: a KernelError never leaves `task` modified."""
    et = event["type"]
    if et == "consume":
        name = event["budget"]
        if name not in BUDGETS:
            raise KernelError(f"unknown budget {name}")
        if budget_left(task, name, event.get("limit")) <= 0:
            raise KernelError(f"budget {name} exhausted")
        b = task.setdefault("budgets", {})
        b[name] = int(b.get(name, 0)) + 1
        return task, [{"event": "budget_consumed", "budget": name, "used": b[name]}]
    if et == "terminal":
        if event["state"] not in TERMINAL_STATES:
            raise KernelError(f"unknown terminal state {event['state']}")
        if event["state"] == "PASS" and (live := [f["id"] for f in task.get("findings", []) if f["status"] in LIVE]):
            raise KernelError(f"PASS with live findings {live}")
        task["terminal_state"] = event["state"]
        return task, [{"event": "terminal", "terminal_state": event["state"], "reason": event.get("reason")}]
    if et not in TRANSITIONS:
        raise KernelError(f"unknown event {et}")
    src, dst = TRANSITIONS[et]
    f = next((x for x in task.get("findings", []) if x["id"] == event.get("id")), None)
    if f is None or f["status"] not in src:
        raise KernelError(f"{et}: {event.get('id')} not in {sorted(src)} (is {f and f['status']})")
    if et in DEFER_EVENTS and locked(f):
        raise KernelError(f"{event['id']}: Blocker / irreversible / contract_conflict findings cannot be deferred")
    if missing := [k for k in REQUIRES.get(et, ()) if not str(event.get(k) or "").strip()]:
        raise KernelError(f"{et}: {event['id']} requires {missing}")
    prev = f["status"]
    f["status"] = dst
    for k in ("verify_by", "close_evidence", "dispute_evidence", "council_outcome", "close_source"):
        if k in event:
            f[k] = event[k]
    return task, [{"event": "transition", "type": et, "id": f["id"], "from": prev, "to": dst}]
