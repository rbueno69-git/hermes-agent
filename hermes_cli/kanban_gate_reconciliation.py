"""Fail-closed reconciliation of preexisting needs-input blocks.

A block reason is diagnostic text, never an authority source. Only an explicit
TypedGateSource may be admitted; unresolved gates retain a durable operational
receipt and a single visible comment for the current block episode.
"""
from __future__ import annotations

from dataclasses import dataclass
import logging
from pathlib import Path
import time

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_connect import connect
from hermes_cli.kanban_gate import Gate, GateStore
from hermes_cli.kanban_gate_producer import produce_gate

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TypedGateSource:
    gate: Gate
    live_item: dict | None = None
    issue_ledger: Path | None = None


def _receipt(db, task_id: str, episode: int, state: str) -> None:
    # The PK fences duplicate ticks, while a later block episode gets a fresh
    # operational receipt. Nothing in this table constitutes an approval.
    with connect(db) as conn:
        conn.execute("BEGIN IMMEDIATE")
        previous = conn.execute(
            "SELECT state FROM kanban_gate_reconciliation WHERE task_id=? AND episode=?",
            (task_id, episode),
        ).fetchone()
        if previous is None:
            conn.execute(
                "INSERT INTO kanban_gate_reconciliation(task_id,episode,state,updated_at) VALUES(?,?,?,?)",
                (task_id, episode, state, time.time()),
            )
            if state not in {"pending", "active", "decided", "already_authorized"}:
                kb.add_comment(conn, task_id, "kanban-gate-reconciliation",
                               f"gate operational_failure={state}; typed authority/route required; "
                               "retain this blocked task as durable continuation (no approval requested)")
        elif previous["state"] != state:
            conn.execute(
                "UPDATE kanban_gate_reconciliation SET state=?,updated_at=? WHERE task_id=? AND episode=?",
                (state, time.time(), task_id, episode),
            )


def reconcile_gates(board_path: Path, *, sources: dict[str, TypedGateSource] | None = None,
                    board: str = "default") -> dict[str, str]:
    """Reconcile only live blocked gates; no inference from title, reason or status.

    ``sources`` is an explicit typed authority feed supplied by a trusted caller
    after independent material and live-item checks. The absence of that feed
    is reported, not converted into a human approval request.
    """
    board_path = Path(board_path)
    sources = sources or {}
    with connect(board_path) as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS kanban_gate_reconciliation (
            task_id TEXT NOT NULL, episode INTEGER NOT NULL, state TEXT NOT NULL,
            updated_at REAL NOT NULL, PRIMARY KEY(task_id,episode))""")
        tasks = [kb.get_task(conn, row["id"]) for row in conn.execute(
            "SELECT id FROM tasks WHERE status='blocked' AND block_kind='needs_input'")]
    result = {}
    for task in tasks:
        if task is None:
            continue
        state = "missing_source"
        with connect(board_path) as conn:
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name='kanban_gate_outbox'").fetchone():
                existing = conn.execute(
                    "SELECT state FROM kanban_gate_outbox WHERE task_id=? ORDER BY created_at DESC LIMIT 1",
                    (task.id,),
                ).fetchone()
                if existing and existing["state"] in {"pending", "sending", "active", "decided", "unknown"}:
                    state = existing["state"]
        source = sources.get(task.id)
        if source is None and state == "missing_source":
            with connect(board_path) as conn:
                routes = conn.execute(
                    "SELECT user_id FROM kanban_notify_subs WHERE task_id=? AND platform='telegram' "
                    "AND COALESCE(notifier_profile,'default')='default'",
                    (task.id,),
                ).fetchall()
            if len(routes) != 1 or not routes[0]["user_id"] or not str(routes[0]["user_id"]).strip():
                state = "missing_source_and_route"
        if source is not None and state == "missing_source":
            gate = source.gate
            try:
                if (gate.task_id != task.id or gate.board != board or gate.executor != task.assignee
                    or (gate.scope != "incident-loop" and not gate.scope.startswith("incident-loop:"))):
                    state = "invalid_source"
                else:
                    gate.key()
                    if gate.expires_at <= time.time():
                        state = "invalid_source"
                    else:
                        with connect(board_path) as conn:
                            rows = conn.execute(
                                "SELECT chat_id,thread_id,user_id FROM kanban_notify_subs "
                                "WHERE task_id=? AND platform='telegram' "
                                "AND COALESCE(notifier_profile,'default')='default'",
                                (task.id,),
                            ).fetchall()
                        if not rows or any(not row["user_id"] or not str(row["user_id"]).strip()
                                           for row in rows):
                            state = "missing_route"
                        elif len(rows) != 1:
                            state = "ambiguous_route"
                        elif (gate.chat_id, gate.thread_id or '', gate.user_id) != (
                            rows[0]["chat_id"], rows[0]["thread_id"], rows[0]["user_id"]
                        ):
                            state = "invalid_route"
                        elif gate.item_key and (not source.live_item or not source.issue_ledger):
                            state = "invalid_source"
                        elif gate.item_key:
                            # The exact issue head/digest is already approved. A
                            # distinct action needs its OWN typed material; this
                            # issue approval cannot be recycled into a new card.
                            assert source.live_item is not None and source.issue_ledger is not None
                            GateStore.check_authority(gate, live_item=source.live_item,
                                                      issue_ledger=source.issue_ledger)
                            state = "already_authorized"
                        elif source.live_item or source.issue_ledger or gate.head_sha or gate.digest:
                            state = "invalid_source"
                        else:
                            state = produce_gate(board_path, gate)
            except (ValueError, OSError, TypeError) as exc:
                logger.warning("Kanban gate typed-source preflight failed for %s: %s", task.id, type(exc).__name__)
                state = "invalid_source"
            except Exception:
                logger.exception("Kanban gate reconciliation failed for %s", task.id)
                state = "producer_failure"
        _receipt(board_path, task.id, task.block_recurrences or 1, state)
        result[task.id] = state
    return result
