#!/usr/bin/env python3
"""Wake Kanban remediation for stalled work, including old unchanged items.

Read-only monitor. A changed snapshot wakes the existing Hermes cron agent;
its hourly bucket rechecks unresolved work even when no DB row changes.
"""
import json
import os
import sqlite3
import time
from pathlib import Path

DB = Path(os.environ.get("HERMES_KANBAN_DB", Path.home() / ".hermes" / "kanban.db"))


def snapshot(db: sqlite3.Connection, now: int) -> list[dict]:
    db.row_factory = sqlite3.Row
    rows = db.execute(
        """SELECT t.id,t.title,t.status,t.assignee,t.block_kind,
                  t.block_recurrences,t.consecutive_failures,t.idempotency_key,
                  t.created_at,t.last_heartbeat_at,t.worker_pid,t.claim_expires,
                  (SELECT r.id FROM task_runs r WHERE r.task_id=t.id ORDER BY r.id DESC LIMIT 1) AS run_id,
                  (SELECT r.outcome FROM task_runs r WHERE r.task_id=t.id ORDER BY r.id DESC LIMIT 1) AS outcome,
                  (SELECT r.summary FROM task_runs r WHERE r.task_id=t.id ORDER BY r.id DESC LIMIT 1) AS summary,
                  (SELECT r.error FROM task_runs r WHERE r.task_id=t.id ORDER BY r.id DESC LIMIT 1) AS error,
                  (SELECT COUNT(*) FROM task_links l JOIN tasks p ON p.id=l.parent_id
                    WHERE l.child_id=t.id AND p.status NOT IN ('done','archived')) AS pending_parents,
                  (SELECT group_concat(p.id) FROM task_links l JOIN tasks p ON p.id=l.parent_id
                    WHERE l.child_id=t.id AND p.status='blocked') AS pending_gate_parent_ids
             FROM tasks t
            WHERE t.status IN ('blocked','triage','ready','todo','running')
            ORDER BY t.created_at,t.id"""
    ).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        parent_ids = item.pop("pending_gate_parent_ids")
        item["pending_gate_parents"] = sorted(parent_ids.split(",")) if parent_ids else []
        status = item["status"]
        age = now - int(item["last_heartbeat_at"] or item["created_at"] or now)
        if status in ("blocked", "triage"):
            pass  # Human gates are rechecked too; a prior approval may now exist.
        elif status in ("ready", "todo"):
            if age < 300 or (item["pending_parents"] and not item["pending_gate_parents"]):
                continue
        elif status == "running":
            if age < 900 and item["claim_expires"] and item["claim_expires"] > now:
                continue
        else:
            continue
        for key in ("summary", "error"):
            if item[key] and len(item[key]) > 2000:
                item[key] = item[key][:2000]
        # Do not include a changing now/age: wake at most once per hour for an
        # unchanged stall, while true task/run changes wake immediately.
        item["recheck_hour"] = now // 3600
        # A capability block is an internal remediation exception. Recheck it
        # after a missed/no-action wake, not only on the next hourly bucket.
        if status in ("blocked", "triage") and item["block_kind"] == "capability":
            item["capability_recheck_quarter"] = now // 900
        out.append(item)
    return out


def main() -> None:
    with sqlite3.connect(f"file:{DB}?mode=ro", uri=True) as db:
        items = snapshot(db, int(time.time()))
        # A committed block can leave the blocked column before this monitor
        # runs. Carry its event ID independently of the current task snapshot,
        # so a manual cron trigger cannot be swallowed by `no_change`.
        last = db.execute("SELECT MAX(id) FROM task_events "
                          "WHERE kind IN ('blocked','block_loop_detected','gave_up') "
                          "OR (kind='status' AND json_extract(payload,'$.status') "
                          "IN ('blocked','triage'))").fetchone()[0]
        if last is not None:
            items.append({"last_block_event_id": last})
        print(json.dumps(items, ensure_ascii=False,
                         sort_keys=True, separators=(",", ":")))


if __name__ == "__main__":
    main()
