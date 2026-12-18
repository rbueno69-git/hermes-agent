"""Durable, typed authority for Kanban needs-input gates (not GitHub issue approvals)."""

from __future__ import annotations

import hashlib
import html
import json
import re
import sqlite3
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_connect import connect

_TASK = re.compile(r"t_[0-9a-f]{8}\Z")
_HEX = re.compile(r"[0-9a-f]+\Z")


@dataclass(frozen=True)
class Gate:
    task_id: str
    question: str
    choices: tuple[str, ...]
    chat_id: str
    user_id: str
    destination_id: str
    executor: str
    expires_at: float
    scope: str
    board: str = "default"
    item_key: str | None = None
    head_sha: str | None = None
    digest: str | None = None
    thread_id: str | None = None

    def key(self) -> str:
        if not _TASK.fullmatch(self.task_id):
            raise ValueError("canonical Kanban task id required")
        if not all(isinstance(v, str) and v.strip() for v in (
            self.question, self.chat_id, self.user_id, self.destination_id,
            self.executor, self.scope, self.board,
        )):
            raise ValueError("question, destination, executor and scope required")
        if len(html.escape(self.question).encode("utf-16-le")) > 2048:
            raise ValueError("question too long for an untruncated native decision card")
        if self.choices != ("Approve", "Decline"):
            raise ValueError("choices must be the typed Approve/Decline decision, in that order")
        for value, length in ((self.head_sha, 40), (self.digest, 64)):
            if value is not None and (len(value) != length or not _HEX.fullmatch(value)):
                raise ValueError("invalid head/digest")
        if self.item_key is not None and not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#[1-9][0-9]*", self.item_key):
            raise ValueError("invalid item identity")
        if not self.expires_at > 0:
            raise ValueError("expiry required")
        material = asdict(self)
        return hashlib.sha256(json.dumps(material, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class GateStore:
    """Board-local outbox. Unknown sends require operator reconciliation, never blind replay."""

    def __init__(self, board_path: Path, *, owner: str, lease_seconds: float = 30,
                 board_slug: str | None = None):
        self.path = Path(board_path)
        self.board_slug = board_slug
        self.owner = owner
        self.lease_seconds = lease_seconds
        if not owner:
            raise ValueError("owner required")
        with connect(self.path) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS kanban_gate_outbox (
                    gate_key TEXT PRIMARY KEY, task_id TEXT NOT NULL, scope TEXT NOT NULL,
                    envelope TEXT NOT NULL, state TEXT NOT NULL, owner TEXT, lease_until REAL,
                    message_id TEXT, callback_bound INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT, continuation_task_id TEXT, decided_index INTEGER,
                    created_at REAL NOT NULL, updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS kanban_gate_work ON kanban_gate_outbox(state,updated_at);
            """)

    def get(self, key: str) -> dict | None:
        with connect(self.path) as db:
            row = db.execute("SELECT * FROM kanban_gate_outbox WHERE gate_key=?", (key,)).fetchone()
            return dict(row) if row else None

    def pending(self, *, destination_id: str, limit: int = 16) -> list[dict]:
        with connect(self.path) as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM kanban_gate_outbox WHERE state='pending' AND json_extract(envelope,'$.destination_id')=? "
                "ORDER BY created_at LIMIT ?", (destination_id, limit))]

    def by_callback(self, clarify_id: str) -> dict | None:
        if not re.fullmatch(r"kg-[0-9a-f]{24}", clarify_id):
            return None
        with connect(self.path) as db:
            rows = db.execute("SELECT * FROM kanban_gate_outbox WHERE substr(gate_key,1,24)=?",
                              (clarify_id[3:],)).fetchall()
        return dict(rows[0]) if len(rows) == 1 else None

    def recover_sending(self, *, now: float | None = None) -> int:
        now = time.time() if now is None else now
        with connect(self.path) as db:
            return db.execute("UPDATE kanban_gate_outbox SET state='unknown',last_error='send interrupted; "
                              "operator reconciliation required',owner=NULL,lease_until=NULL,updated_at=? "
                              "WHERE state='sending' AND lease_until<=?", (now, now)).rowcount

    def active(self, *, destination_id: str) -> list[dict]:
        with connect(self.path) as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM kanban_gate_outbox WHERE state='active' AND json_extract(envelope,'$.destination_id')=?",
                (destination_id,))]

    def submit_checked(self, gate: Gate, *, live_item: dict, issue_ledger: Path,
                       now: float | None = None) -> str:
        """Producer preflight: issue authority is prerequisite, never Workshop authority."""
        self.check_authority(gate, live_item=live_item, issue_ledger=issue_ledger)
        return self._submit(gate, now=now)

    @staticmethod
    def check_authority(gate: Gate, *, live_item: dict, issue_ledger: Path) -> None:
        """Validate linked issue authority before any block or outbox write."""
        if not gate.item_key or not gate.head_sha or not gate.digest:
            raise ValueError("item, head and digest required for a GitHub-linked gate")
        if (live_item.get("item_key"), live_item.get("head_sha"), live_item.get("digest")) != (
            gate.item_key, gate.head_sha, gate.digest
        ):
            raise ValueError("live item differs from typed gate")
        # Fail closed if the issue ledger is absent, malformed or not terminal-approved.
        approved = False
        with Path(issue_ledger).open(encoding="utf-8-sig") as source:
            for line in source:
                if not line.strip():
                    continue
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise ValueError("invalid issue approval ledger")
                if ((row.get("work_item"), row.get("head_sha"), row.get("contract_digest_sha256")) ==
                    (gate.item_key, gate.head_sha, gate.digest) and row.get("status") in
                    {"approved_terminal", "approved_terminal_successor_contract"}):
                    approved = True
        if not approved:
            raise ValueError("issue authority not reconciled for live item")

    def submit(self, gate: Gate, *, now: float | None = None) -> str:
        if gate.item_key is not None:
            raise ValueError("GitHub-linked gate requires checked producer submission")
        return self._submit(gate, now=now)

    def _submit(self, gate: Gate, *, now: float | None = None) -> str:
        now = time.time() if now is None else now
        key = gate.key()
        if self.board_slug is not None and gate.board != self.board_slug:
            raise ValueError("gate board identity differs from outbox board")
        if gate.expires_at <= now:
            raise ValueError("expired gate")
        with connect(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            task = kb.get_task(db, gate.task_id)
            if task is None or task.status != "blocked" or task.block_kind != "needs_input":
                raise ValueError("gate requires a live blocked needs_input task")
            if gate.executor != task.assignee or gate.scope.startswith("issue:"):
                raise ValueError("gate cannot change the task executor or reuse GitHub issue authority")
            current = db.execute("SELECT state,envelope FROM kanban_gate_outbox WHERE gate_key=?", (key,)).fetchone()
            if current:
                if current["envelope"] != json.dumps(asdict(gate), sort_keys=True):
                    raise ValueError("gate binding conflict")
                return str(current["state"])
            db.execute("UPDATE kanban_gate_outbox SET state='superseded',updated_at=? "
                       "WHERE task_id=? AND scope=? AND state IN ('pending','sending','active')",
                       (now, gate.task_id, gate.scope))
            db.execute("INSERT INTO kanban_gate_outbox(gate_key,task_id,scope,envelope,state,created_at,updated_at) "
                       "VALUES(?,?,?,?,'pending',?,?)",
                       (key, gate.task_id, gate.scope, json.dumps(asdict(gate), sort_keys=True), now, now))
        return "pending"

    def claim(self, key: str, *, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        with connect(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM kanban_gate_outbox WHERE gate_key=?", (key,)).fetchone()
            if not row or row["state"] != "pending" or (row["owner"] and row["lease_until"] > now):
                return False
            gate = Gate(**json.loads(row["envelope"]))
            task = kb.get_task(db, gate.task_id)
            if task is None or task.status != "blocked" or task.block_kind != "needs_input":
                db.execute("UPDATE kanban_gate_outbox SET state='superseded',updated_at=? WHERE gate_key=?", (now, key))
                return False
            if gate.expires_at <= now:
                db.execute("UPDATE kanban_gate_outbox SET state='expired',updated_at=? WHERE gate_key=?", (now, key))
                return False
            db.execute("UPDATE kanban_gate_outbox SET state='sending',owner=?,lease_until=?,updated_at=? WHERE gate_key=?",
                       (self.owner, now + self.lease_seconds, now, key))
            return True

    def delivery(self, key: str, *, success: bool, now: float | None = None,
                 message_id: str | None = None, bound: bool = False,
                 destination_id: str | None = None, error: str | None = None) -> str:
        now = time.time() if now is None else now
        with connect(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM kanban_gate_outbox WHERE gate_key=?", (key,)).fetchone()
            if not row or row["owner"] != self.owner:
                return "unknown"
            if row["state"] == "superseded":
                if success and message_id:
                    db.execute("UPDATE kanban_gate_outbox SET message_id=?,callback_bound=0,updated_at=? "
                               "WHERE gate_key=?", (str(message_id), now, key))
                return "superseded"
            if row["state"] != "sending":
                return "unknown"
            gate = Gate(**json.loads(row["envelope"]))
            state = ("active" if success and message_id and bound and destination_id == gate.destination_id
                     else "unknown" if success else "pending")
            db.execute("UPDATE kanban_gate_outbox SET state=?,owner=NULL,lease_until=NULL,message_id=?,"
                       "callback_bound=?,last_error=?,updated_at=? WHERE gate_key=?",
                       (state, str(message_id) if message_id else None, int(state == "active"),
                        error or ("receipt or binding missing" if state == "unknown" else None), now, key))
            if state == "unknown":
                kb.add_comment(db, gate.task_id, "kanban-gate",
                               f"gate delivery_unknown: {key}; operator must reconcile receipt before retry")
            return state

    def resolve(self, key: str, choice: int, *, user_id: str, chat_id: str, message_id: str,
                destination_id: str, now: float | None = None, thread_id: str | None = None) -> str | None:
        now = time.time() if now is None else now
        with connect(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM kanban_gate_outbox WHERE gate_key=?", (key,)).fetchone()
            if not row:
                return None
            gate = Gate(**json.loads(row["envelope"]))
            if self.board_slug is not None and gate.board != self.board_slug:
                return None
            if (type(choice) is not int or not 0 <= choice < len(gate.choices) or
                (user_id, chat_id, thread_id, message_id, destination_id) !=
                (gate.user_id, gate.chat_id, gate.thread_id, row["message_id"], gate.destination_id)):
                return None
            if row["state"] == "decided":
                return (str(row["continuation_task_id"])
                        if row["decided_index"] == choice and row["continuation_task_id"] else None)
            if row["state"] != "active":
                return None
            task = kb.get_task(db, gate.task_id)
            if (gate.expires_at <= now or task is None or task.status != "blocked" or
                task.block_kind != "needs_input" or task.assignee != gate.executor):
                db.execute("UPDATE kanban_gate_outbox SET state='expired',callback_bound=0,updated_at=? WHERE gate_key=?",
                           (now, key))
                return None
            # A denial is recorded but does not authorize execution.
            continuation = None
            if choice == 0:
                if gate.scope == "incident-loop" or gate.scope.startswith("incident-loop:"):
                    # Decision and admission commit together: replay cannot unblock
                    # again or create a second executor for the canonical task.
                    if not kb.unblock_task(db, gate.task_id, allow_nested=True, by_owner=True):
                        raise RuntimeError("canonical gate task could not be resumed")
                    continuation = gate.task_id
                else:
                    # Other gate consumers retain their child-continuation contract.
                    continuation = kb.create_task(
                        db, title=f"Continue gate {gate.scope} for {gate.task_id}",
                        body=f"Authorized typed gate {key} for {gate.task_id}; scope {gate.scope}. "
                             f"Reconcile original task and live item before executing. Decision: {gate.choices[choice]}",
                        assignee=gate.executor, created_by="kanban-gate", creator_task_id=gate.task_id,
                        idempotency_key="kanban-gate:" + key, workspace_kind="scratch", board=gate.board)
                    assert kb.get_task(db, continuation) is not None
            db.execute("UPDATE kanban_gate_outbox SET state='decided',decided_index=?,continuation_task_id=?,"
                       "callback_bound=0,updated_at=? WHERE gate_key=?", (choice, continuation, now, key))
            return continuation
