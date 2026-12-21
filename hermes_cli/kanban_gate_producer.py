"""Explicit producer for typed Kanban decisions, anchored to a real gateway subscriber."""

from __future__ import annotations

from pathlib import Path
import time

from hermes_cli.kanban_db_connect import connect
from hermes_cli.kanban_gate import Gate, GateStore


def _subscription_owner(row) -> str | None:
    """Return who may answer; a private Telegram chat id IS its user's id.

    GitHub-intake subscriptions record only the chat. Groups and channels have
    negative ids (or @names) and never name a person, so they stay rejected.
    """
    user_id = str(row["user_id"] or "").strip()
    if user_id:
        return user_id
    chat_id = str(row["chat_id"] or "").strip()
    return chat_id if chat_id.isascii() and chat_id.isdigit() and int(chat_id) > 0 else None


def prepare_block_decision(conn, *, task, board: str, decision: dict) -> tuple[Gate, dict | None, Path | None]:
    """Resolve one authenticated task subscription; reject ambiguity before blocking."""
    if not isinstance(decision, dict):
        raise ValueError("decision must be a typed object")
    required = {"question", "scope", "destination_id", "expires_at"}
    optional = {"item_key", "head_sha", "digest", "live_item", "issue_ledger"}
    if not required <= decision.keys() or decision.keys() - required - optional:
        raise ValueError("invalid typed decision fields")
    if not decision["scope"].startswith("incident-loop:") and decision["scope"] != "incident-loop":
        raise ValueError("block decision requires incident-loop scope for same-task continuation")
    rows = [(row, owner) for row in conn.execute(
        "SELECT chat_id,thread_id,user_id FROM kanban_notify_subs WHERE task_id=? "
        "AND platform='telegram' AND COALESCE(notifier_profile,'default')='default'", (task.id,),
    ).fetchall() if (owner := _subscription_owner(row))]
    if len(rows) != 1:
        raise ValueError("exactly one authenticated Telegram task subscription required")
    row, owner = rows[0]
    gate = Gate(task_id=task.id, question=decision["question"], choices=("Approve", "Decline"),
                chat_id=row["chat_id"], thread_id=row["thread_id"] or None,
                user_id=owner, destination_id=decision["destination_id"],
                executor=task.assignee, expires_at=decision["expires_at"], scope=decision["scope"],
                board=board, item_key=decision.get("item_key"), head_sha=decision.get("head_sha"),
                digest=decision.get("digest"))
    gate.key()
    if gate.expires_at <= time.time():
        raise ValueError("expired gate")
    live_item = decision.get("live_item")
    ledger = Path(decision["issue_ledger"]) if decision.get("issue_ledger") else None
    if gate.item_key:
        if not isinstance(live_item, dict) or ledger is None:
            raise ValueError("linked gate needs live item and issue ledger")
        GateStore.check_authority(gate, live_item=live_item, issue_ledger=ledger)
    elif live_item is not None or ledger is not None or gate.head_sha or gate.digest:
        raise ValueError("GitHub material requires a linked item")
    return gate, live_item, ledger



def produce_gate(board_path: Path, gate: Gate, *, live_item: dict | None = None,
                 issue_ledger: Path | None = None, now: float | None = None) -> str:
    """Queue an exact decision only when its recipient already subscribed in the board.

    This is an explicit producer, never an inference from free-form block reasons.
    A linked GitHub gate additionally requires independent issue-ledger preflight.
    """
    gate.key()
    with connect(board_path) as db:
        target = any(_subscription_owner(row) == gate.user_id for row in db.execute(
            "SELECT chat_id,user_id FROM kanban_notify_subs WHERE task_id=? AND platform='telegram' "
            "AND chat_id=? AND COALESCE(thread_id,'')=? "
            "AND COALESCE(notifier_profile,'default')='default'",
            (gate.task_id, gate.chat_id, gate.thread_id or ''),
        ).fetchall())
    if not target:
        raise ValueError("authenticated Telegram subscription missing for typed gate")
    store = GateStore(board_path, owner="explicit-producer", board_slug=gate.board)
    if gate.item_key is not None:
        if live_item is None or issue_ledger is None:
            raise ValueError("linked gate needs live item and issue ledger")
        return store.submit_checked(gate, live_item=live_item, issue_ledger=issue_ledger, now=now)
    return store.submit(gate, now=now)
