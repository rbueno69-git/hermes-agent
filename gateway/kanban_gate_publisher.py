"""Foreground adapter delivery of board-local typed gates."""

from __future__ import annotations

import json
import logging
from typing import Any

from hermes_cli.kanban_gate import Gate, GateStore

logger = logging.getLogger(__name__)


def gate_boards() -> list[tuple[str, Any]]:
    """Enumerate existing board databases without creating a board from a callback."""
    import sqlite3
    from pathlib import Path
    from hermes_cli import kanban_db as kb
    from gateway.kanban_watchers_common import _list_boards

    result = []
    seen = set()
    with kb.pin_first_board_resolution():
        for meta in _list_boards(kb):
            slug = meta.get("slug") or kb.DEFAULT_BOARD
            path = Path(meta.get("db_path") or kb.kanban_db_path(slug))
            if not path.is_file() or str(path.resolve()) in seen:
                continue
            seen.add(str(path.resolve()))
            try:
                with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as db:
                    db.execute("SELECT 1").fetchone()
            except sqlite3.Error:
                logger.exception("Kanban gate board inspection failed")
                continue
            result.append((slug, path))
    return result


async def publish_gate_tick(runner: Any) -> None:
    """Run on the foreground Gateway notifier even for boards without subscriptions."""
    from hermes_cli.kanban_gate_reconciliation import reconcile_gates
    for slug, path in gate_boards():
        reconcile_gates(path, board=slug)
        store = GateStore(path, owner=f"gateway:{id(runner)}", board_slug=slug)
        if store.recover_sending():
            logger.warning("Kanban gate send interrupted; operator reconciliation needed on %s", path)
        # A destination identifies the exact Telegram bot, never a synthetic GitHub actor.
        # This watcher runs in the launch profile's scope. Secondary-profile adapters
        # require their own runtime scope; do not borrow launch credentials for them.
        adapters = list(getattr(runner, "adapters", {}).values())
        for adapter in adapters:
            connected = getattr(adapter, "is_connected", False)
            if str(getattr(adapter, "name", "")).lower() != "telegram" or not (
                connected() if callable(connected) else connected
            ):
                continue
            destination = adapter.approval_destination_identity()
            if not destination:
                continue
            for row in store.active(destination_id=destination):
                gate = Gate(**json.loads(row["envelope"]))
                restore = getattr(adapter, "recover_approval_callback", None)
                if callable(restore):
                    restore("kg-" + row["gate_key"][:24], f"kanban:{gate.task_id}", gate.chat_id,
                            str(row["message_id"]), gate.thread_id)
            await publish_pending(store, adapter)


def resolve_telegram_callback(clarify_id: str, choice: int, *, user_id: str, chat_id: str,
                              message_id: str, destination_id: str, thread_id: str | None = None) -> str | None:
    """Durable callback-to-executor transaction, independent of the GitHub broker."""
    matches = []
    for slug, path in gate_boards():
        store = GateStore(path, owner="telegram-callback", board_slug=slug)
        row = store.by_callback(clarify_id)
        if row is not None:
            matches.append((store, row))
    if len(matches) != 1:
        return None
    store, row = matches[0]
    return store.resolve(row["gate_key"], choice, user_id=user_id, chat_id=chat_id,
                         message_id=message_id, destination_id=destination_id, thread_id=thread_id)


async def publish_pending(store: GateStore, adapter: Any, *, limit: int = 16) -> list[str]:
    """Only a connected native adapter may claim; ambiguous delivery is never retried."""
    destination = adapter.approval_destination_identity()
    if not destination:
        return []
    outcomes = []
    for row in store.pending(destination_id=destination, limit=limit):
        key = row["gate_key"]
        if not store.claim(key):
            continue
        gate = Gate(**json.loads(row["envelope"]))
        clarify_id = "kg-" + key[:24]
        try:
            result = await adapter.send_clarify(
                chat_id=gate.chat_id, question=gate.question, choices=list(gate.choices),
                clarify_id=clarify_id, session_key=f"kanban:{gate.task_id}",
                metadata={"is_approval_prompt": True, "thread_id": gate.thread_id,
                          "authorized_user_id": gate.user_id, "kanban_gate": True})
            state = store.delivery(
                key, success=bool(result.success) or not bool(getattr(result, "definitely_not_sent", False)),
                message_id=result.message_id,
                bound=adapter.approval_callback_binding(
                    clarify_id, f"kanban:{gate.task_id}", str(result.message_id))
                if result.success and result.message_id else False,
                destination_id=adapter.approval_destination_identity(clarify_id),
                error=getattr(result, "error", None))
        except Exception:
            logger.exception("kanban gate delivery ambiguous; gate %s requires reconciliation", key)
            state = store.delivery(key, success=True, error="ambiguous send exception")
        if state != "active":
            logger.warning("kanban gate delivery requires attention: %s (%s)", key, state)
        outcomes.append(state)
    return outcomes
