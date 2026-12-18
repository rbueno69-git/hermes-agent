"""Hold for tasks that keep re-blocking on the same cause.

``block_task`` parks a task in ``triage`` once ``block_recurrences`` reaches the limit, but any
writer could put it straight back (unblock / specify / promote), so one unchanged blocker ran dozens
of identical attempts. Past the limit a release needs a NEW fact: named, not used before, and at most
one per cooldown. An owner decision (native gate, dashboard) is itself the new fact.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Optional

RELEASED_EVENT = "loop_released"
RELEASE_COOLDOWN_SECONDS = 24 * 3600


class LoopHoldError(ValueError):
    """The task is held by the block-loop breaker and this release brings nothing new."""


def _normalized(fact: object) -> str:
    return " ".join(str(fact or "").split()).casefold()


def release_payload(
    conn: sqlite3.Connection, task_id: str, *, limit: int, now: int,
    new_fact: Optional[str] = None, by_owner: bool = False,
) -> Optional[dict]:
    """``None`` when *task_id* is not held; the audit payload to record when the release is admitted.

    Raises :class:`LoopHoldError` otherwise. Call it in the transaction that flips the status.
    """
    row = conn.execute("SELECT status, block_recurrences FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if row is None or row["status"] not in ("blocked", "triage") or int(row["block_recurrences"] or 0) < limit:
        return None
    if by_owner:
        return {"by_owner": True, "recurrences": int(row["block_recurrences"])}
    fact = " ".join(str(new_fact or "").split())
    if not fact:
        raise LoopHoldError(
            f"{task_id} is held: it blocked {row['block_recurrences']} times on the same cause. Reopen it only "
            "with a fact newer than the last block (receipt, owner decision, access granted): "
            f"hermes kanban unblock {task_id} --new-fact \"...\". A new plan or rewording is not a new fact.")
    for event in conn.execute(
            "SELECT payload, created_at FROM task_events WHERE task_id = ? AND kind = ?", (task_id, RELEASED_EVENT)):
        released = json.loads(event["payload"] or "{}")
        if released.get("by_owner"):
            continue
        if _normalized(released.get("new_fact")) == _normalized(fact):
            raise LoopHoldError(f"{task_id} is held: that fact already released it once and it blocked again")
        if int(event["created_at"]) > now - RELEASE_COOLDOWN_SECONDS:
            raise LoopHoldError(
                f"{task_id} is held: already released in the last 24h and it blocked again; the owner must decide")
    return {"new_fact": fact, "recurrences": int(row["block_recurrences"])}
