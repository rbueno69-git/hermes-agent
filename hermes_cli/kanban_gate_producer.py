"""Explicit producer for typed Kanban decisions, anchored to a real gateway subscriber."""

from __future__ import annotations

from pathlib import Path

from hermes_cli.kanban_db_connect import connect
from hermes_cli.kanban_gate import Gate, GateStore


def produce_gate(board_path: Path, gate: Gate, *, live_item: dict | None = None,
                 issue_ledger: Path | None = None, now: float | None = None) -> str:
    """Queue an exact decision only when its recipient already subscribed in the board.

    This is an explicit producer, never an inference from free-form block reasons.
    A linked GitHub gate additionally requires independent issue-ledger preflight.
    """
    gate.key()
    with connect(board_path) as db:
        target = db.execute(
            "SELECT 1 FROM kanban_notify_subs WHERE task_id=? AND platform='telegram' "
            "AND chat_id=? AND COALESCE(thread_id,'')=? AND user_id=? "
            "AND COALESCE(notifier_profile,'default')='default' LIMIT 1",
            (gate.task_id, gate.chat_id, gate.thread_id or '', gate.user_id),
        ).fetchone()
    if not target:
        raise ValueError("authenticated Telegram subscription missing for typed gate")
    store = GateStore(board_path, owner="explicit-producer", board_slug=gate.board)
    if gate.item_key is not None:
        if live_item is None or issue_ledger is None:
            raise ValueError("linked gate needs live item and issue ledger")
        return store.submit_checked(gate, live_item=live_item, issue_ledger=issue_ledger, now=now)
    return store.submit(gate, now=now)
