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


class KernelError(ValueError):
    pass


def budget_left(task: dict[str, Any], name: str, limit: int | None = None) -> int:
    cap = BUDGETS[name] if limit is None else min(int(limit), BUDGETS[name])
    return max(0, cap - int((task.get("budgets") or {}).get(name, 0)))


def step(task: dict[str, Any], event: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    et = event["type"]
    if et == "consume":
        name = event["budget"]
        if budget_left(task, name, event.get("limit")) <= 0:
            raise KernelError(f"budget {name} exhausted")
        b = task.setdefault("budgets", {})
        b[name] = int(b.get(name, 0)) + 1
        return task, [{"event": "budget_consumed", "budget": name, "used": b[name]}]
    if et == "terminal":
        if event["state"] not in TERMINAL_STATES:
            raise KernelError(f"unknown terminal state {event['state']}")
        task["terminal_state"] = event["state"]
        return task, [{"event": "terminal", "terminal_state": event["state"], "reason": event.get("reason")}]
    if et not in TRANSITIONS:
        raise KernelError(f"unknown event {et}")
    src, dst = TRANSITIONS[et]
    f = next((x for x in task.get("findings", []) if x["id"] == event["id"]), None)
    if f is None or f["status"] not in src:
        raise KernelError(f"{et}: {event['id']} not in {sorted(src)} (is {f and f['status']})")
    if et in ("defer", "auto_defer") and f.get("class") == "irreversible":
        raise KernelError(f"{event['id']}: irreversible findings cannot be deferred")
    prev = f["status"]
    f["status"] = dst
    for k in ("verify_by", "close_evidence", "dispute_evidence", "council_outcome"):
        if k in event:
            f[k] = event[k]
    return task, [{"event": "transition", "type": et, "id": f["id"], "from": prev, "to": dst}]
