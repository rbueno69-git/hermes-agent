"""Replay committed block events into the existing remediation cron job.

The Gateway's notifier tick owns this outbox consumer. A failed trigger leaves
the board cursor unchanged for replay; the worker never runs an agent inline.
"""

from __future__ import annotations

import json
import time
from typing import Any, Callable

from hermes_cli.kanban_db_connect import write_txn

REMEDIATION_JOB_ID = "83ed176406f4"


def wake_board(conn, trigger: Callable[..., Any]) -> list[dict]:
    """Trigger once per committed block batch, then acknowledge its exact IDs.

    A first install baselines legacy events; thereafter cursor and receipts
    survive Gateway restarts. The write lock serializes competing consumers.
    """
    with write_txn(conn):
        conn.execute("""CREATE TABLE IF NOT EXISTS kanban_block_wake_cursor (
            singleton INTEGER PRIMARY KEY CHECK (singleton=1), event_id INTEGER NOT NULL)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS kanban_block_wake_receipts (
            event_id INTEGER PRIMARY KEY, task_id TEXT NOT NULL, kind TEXT NOT NULL,
            job_id TEXT NOT NULL, triggered_at INTEGER NOT NULL)""")
        row = conn.execute("SELECT event_id FROM kanban_block_wake_cursor WHERE singleton=1").fetchone()
        if row is None:
            baseline = conn.execute("SELECT COALESCE(MAX(id),0) FROM task_events").fetchone()[0]
            conn.execute("INSERT INTO kanban_block_wake_cursor VALUES (1,?)", (baseline,))
            return []
        cursor = row[0]
        highwater = conn.execute("SELECT COALESCE(MAX(id),0) FROM task_events").fetchone()[0]
        events = conn.execute(
            "SELECT id,task_id,kind FROM task_events WHERE id>? AND id<=? "
            "AND (kind IN ('blocked','block_loop_detected','gave_up') "
            "OR (kind='status' AND json_extract(payload,'$.status') IN ('blocked','triage'))) "
            "ORDER BY id LIMIT 64", (cursor, highwater),
        ).fetchall()
        if not events:
            # Never advance over an event arriving after the high-water read.
            conn.execute("UPDATE kanban_block_wake_cursor SET event_id=? "
                         "WHERE singleton=1 AND event_id<?", (highwater, highwater))
            return []
        batch = [{"event_id": row[0], "task_id": row[1], "kind": row[2]} for row in events]
        prompt = "Kanban blocked events (committed): " + json.dumps(batch, separators=(",", ":"))
        receipt = trigger(REMEDIATION_JOB_ID, extra_prompt=prompt)
        if not receipt or receipt.get("id") != REMEDIATION_JOB_ID:
            raise RuntimeError("remediation cron did not acknowledge block wake")
        for event in batch:
            conn.execute(
                "INSERT OR IGNORE INTO kanban_block_wake_receipts "
                "(event_id,task_id,kind,job_id,triggered_at) VALUES (?,?,?,?,?)",
                (event["event_id"], event["task_id"], event["kind"], REMEDIATION_JOB_ID, int(time.time())),
            )
        conn.execute("UPDATE kanban_block_wake_cursor SET event_id=? "
                     "WHERE singleton=1 AND event_id<?", (batch[-1]["event_id"], batch[-1]["event_id"]))
        return batch


def wake_boards() -> list[dict]:
    """Gateway-owned default cron store; pinned board resolution for all slugs."""
    from cron.jobs import trigger_job
    from cron.scheduler_provider import _profile_cron_scope
    from gateway.kanban_watchers_common import _board_slugs
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from hermes_constants import get_routing_process_hermes_home

    all_events = []
    with _profile_cron_scope(get_routing_process_hermes_home()):
        with kb.pin_first_board_resolution():
            for board in _board_slugs(kb):
                with kbc.connect_closing(board=board) as conn:
                    all_events.extend(wake_board(conn, trigger_job))
    return all_events
