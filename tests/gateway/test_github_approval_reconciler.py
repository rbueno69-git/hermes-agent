"""Regression coverage for durable GitHub approval projection."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
from pathlib import Path

import pytest

from gateway.github_approval_broker import ApprovalProposal, GitHubApprovalBroker
from gateway.github_approval_reconciler import (
    ApprovalDecisionReconciler,
    ApprovalWatchdog,
    ContractRejected,
    IntakeScriptLiveReader,
    LiveContract,
)
from hermes_cli.kanban_db_connect import connect as connect_kanban


ITEM = "rbueno69-git/tutordigital-dashboard#519"
HEAD = "6283863c38a54b880d78dfc62591f2a71b71c343"
DIGEST = "66efb62cd86ab3d2c193571cc63421723fde5b79c005228e4011a4f812ab7ddc"


def _seed_decision(path: Path, *, response: str = "Approve") -> str:
    broker = GitHubApprovalBroker(path, instance_id="test")
    proposal_key = "5a58c9c3eb18111bc0447af6670dd297ef2cca653ca80620e8868d29460e3a50"
    now = 1_794_591_143.0
    with broker._connect() as db:
        db.execute(
            """INSERT INTO github_approval_proposals(
                proposal_key,item_key,head_sha,contract_digest_sha256,executor,state,clarify_id,
                session_key,chat_id,authorized_user_id,destination_id,question,message_id,
                callback_bound,response,approver,created_at,updated_at)
                VALUES(?,?,?,?,?,'answered',?,?,?,?,?,?,?,0,?,?,?,?)""",
            (
                proposal_key, ITEM, HEAD, DIGEST, "hermes", "gha-519", "github:519", "42", "7",
                "telegram-bot:test", "Approve bounded #519 contract?", "9069", response,
                "telegram:7", now, now,
            ),
        )
        db.execute(
            """INSERT INTO github_approval_decisions(
                proposal_key,response,approver,state,decided_at)
                VALUES(?,?,?,'pending',?)""",
            (proposal_key, response, "telegram:7", now),
        )
    return proposal_key


def _live(*, state: str = "open", head: str = HEAD, digest: str = DIGEST) -> LiveContract:
    return LiveContract(
        item_key=ITEM,
        state=state,
        head_sha=head,
        contract_digest_sha256=digest,
        accepted=state == "open",
        title="Preview school notices without sending email",
    )


def _reconciler(tmp_path: Path, live: LiveContract) -> ApprovalDecisionReconciler:
    broker_path = tmp_path / "broker.db"
    _seed_decision(broker_path)
    kanban_path = tmp_path / "kanban.db"
    conn = connect_kanban(kanban_path)
    conn.close()
    return ApprovalDecisionReconciler(
        broker_path=broker_path,
        ledger_path=tmp_path / "approvals.jsonl",
        kanban_path=kanban_path,
        live_reader=lambda _item: live,
        assignee="default",
    )


def _ledger_rows(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _task_rows(path: Path) -> list[sqlite3.Row]:
    conn = connect_kanban(path)
    try:
        return conn.execute(
            "SELECT id,title,status,assignee,idempotency_key,completion_contract,body FROM tasks"
        ).fetchall()
    finally:
        conn.close()


def test_approved_pending_decision_projects_one_ledger_row_and_one_local_task(tmp_path):
    reconciler = _reconciler(tmp_path, _live())

    first = reconciler.reconcile()
    second = reconciler.reconcile()

    assert [result.outcome for result in first] == ["approved"]
    assert second == []
    ledger = _ledger_rows(tmp_path / "approvals.jsonl")
    assert len(ledger) == 1
    assert ledger[0]["status"] == "approved_terminal"
    assert ledger[0]["work_item"] == ITEM
    assert ledger[0]["head_sha"] == HEAD
    assert ledger[0]["contract_digest_sha256"] == DIGEST
    assert ledger[0]["decision_message_id"] == "9069"
    tasks = _task_rows(tmp_path / "kanban.db")
    assert len(tasks) == 1
    assert tasks[0]["assignee"] == "default"
    assert tasks[0]["completion_contract"] == "local-only"
    assert tasks[0]["status"] == "ready"
    assert ITEM in tasks[0]["body"]
    assert HEAD in tasks[0]["body"]
    assert DIGEST in tasks[0]["body"]


def test_issue_contract_unchanged_after_default_branch_moves_keeps_approval(tmp_path):
    live = LiveContract(ITEM, "open", "7" * 40, DIGEST, True,
                        kind="issue")
    reconciler = _reconciler(tmp_path, live)
    result = reconciler.reconcile()
    assert [entry.outcome for entry in result] == ["approved"]
    assert len(_ledger_rows(tmp_path / "approvals.jsonl")) == 1
    assert len(_task_rows(tmp_path / "kanban.db")) == 1


def test_pull_request_head_drift_remains_stale(tmp_path):
    reconciler = _reconciler(tmp_path, LiveContract(
        ITEM, "open", "7" * 40, DIGEST, True, kind="pull_request"))
    assert [entry.reason for entry in reconciler.reconcile()] == ["head_drift"]
    assert _task_rows(tmp_path / "kanban.db") == []


def test_inherited_successor_reuses_canonical_task_and_records_lineage(tmp_path):
    reconciler = _reconciler(tmp_path, _live())
    first = reconciler.reconcile()
    canonical_task = first[0].task_id
    successor_head = "7" * 40
    successor = ApprovalProposal(ITEM, successor_head, DIGEST)
    predecessor_key = "5a58c9c3eb18111bc0447af6670dd297ef2cca653ca80620e8868d29460e3a50"
    # The broker already verified same authority text, active task and descendant ancestry.
    with reconciler._connect() as db:
        now = 1_794_591_244.0
        key = successor.canonical_key()
        db.execute(
            """INSERT INTO github_approval_proposals(
                proposal_key,item_key,head_sha,contract_digest_sha256,executor,state,clarify_id,
                session_key,chat_id,authorized_user_id,destination_id,question,message_id,
                callback_bound,response,approver,created_at,updated_at)
                VALUES(?,?,?,?,?,'answered',?,?,?,?,?,?,NULL,0,'Approve',?,?,?)""",
            (key, ITEM, successor_head, DIGEST, "hermes", "gha-successor", "github:successor",
             "42", "7", "telegram-bot:test", "Approve bounded #519 contract?",
             "telegram:7", now, now),
        )
        db.execute(
            """INSERT INTO github_approval_decisions(
                proposal_key,response,approver,state,decided_at)
                VALUES(?,'Approve','telegram:7','pending',?) RETURNING decision_id""",
            (key, now),
        ).fetchone()[0]
        db.execute(
            "INSERT INTO github_approval_inheritances VALUES(?,?,?,?)",
            (key, predecessor_key, canonical_task, now),
        )
    reconciler.live_reader = lambda _item: _live(head=successor_head)

    inherited = reconciler.reconcile()

    assert inherited[0].task_id == canonical_task
    assert len(_task_rows(tmp_path / "kanban.db")) == 1
    ledger = _ledger_rows(tmp_path / "approvals.jsonl")
    assert ledger[-1]["status"] == "approved_terminal_successor_contract"
    assert ledger[-1]["predecessor_proposal_key"] == predecessor_key
    assert ledger[-1]["inherited_task_id"] == canonical_task


@pytest.mark.parametrize("parked_status", ["todo", "scheduled", "blocked"])
def test_issue_outcome_descendant_inherits_parked_canonical_task(tmp_path, parked_status):
    reconciler = _reconciler(tmp_path, _live())
    original = f"Approve final outcome\nHead: {HEAD}\nRisk: bounded"
    with reconciler._connect() as db:
        db.execute("UPDATE github_approval_proposals SET question=?", (original,))
    canonical = reconciler.reconcile()[0].task_id
    conn = connect_kanban(tmp_path / "kanban.db")
    try:
        conn.execute("UPDATE tasks SET status=? WHERE id=?", (parked_status, canonical))
        conn.commit()
    finally:
        conn.close()
    successor = ApprovalProposal(ITEM, "7" * 40, DIGEST)
    broker = GitHubApprovalBroker(tmp_path / "broker.db", instance_id="test")
    outcome = broker.try_inherit_successor(
        successor, question=original.replace(HEAD, successor.head_sha),
        session_key="github:new", chat_id="42", authorized_user_id="7",
        destination_id="telegram-bot:test", thread_id=None,
        kanban_path=tmp_path / "kanban.db",
        ancestry_checker=lambda item, old, new: (item, old, new) ==
        (ITEM, HEAD, successor.head_sha),
    )
    assert outcome is not None and outcome.action == "inherited"
    reconciler.live_reader = lambda _item: _live(head=successor.head_sha)
    assert reconciler.reconcile()[0].task_id == canonical
    assert len(_task_rows(tmp_path / "kanban.db")) == 1
    assert _task_rows(tmp_path / "kanban.db")[0]["status"] == parked_status
    assert broker.observe(successor)["state"] == "answered"
    next_head = "8" * 40
    newest = ApprovalProposal(ITEM, next_head, DIGEST)
    repeated = broker.try_inherit_successor(
        newest, question=original.replace(HEAD, next_head), session_key="github:next",
        chat_id="42", authorized_user_id="7", destination_id="telegram-bot:test",
        thread_id=None, kanban_path=tmp_path / "kanban.db",
        ancestry_checker=lambda item, old, new: item == ITEM and new == next_head
        and old in {HEAD, successor.head_sha},
    )
    assert repeated is not None and repeated.action == "inherited"
    reconciler.live_reader = lambda _item: _live(head=next_head)
    assert reconciler.reconcile()[0].task_id == canonical
    assert len(_task_rows(tmp_path / "kanban.db")) == 1


def test_first_issue_approval_binds_canonical_outcome_through_terminal_completion(tmp_path):
    """One issue approval remains the authority from its first card to the canonical final result."""
    from gateway.platforms.base import SendResult
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_notify import add_notify_sub
    from hermes_cli.kanban_gate import Gate
    from hermes_cli.kanban_gate_reconciliation import TypedGateSource, reconcile_gates

    class TelegramDestination:
        def __init__(self):
            self.sent = []
            self._clarify_state = {}

        @staticmethod
        def approval_destination_identity(_clarify_id=None):
            return "telegram-bot:test"

        async def send_clarify(self, **kwargs):
            self.sent.append(kwargs)
            self._clarify_state[kwargs["clarify_id"]] = kwargs["session_key"]
            return SendResult(success=True, message_id="9069")

    broker_path = tmp_path / "broker.db"
    kanban_path = tmp_path / "kanban.db"
    ledger_path = tmp_path / "approvals.jsonl"
    connect_kanban(kanban_path).close()
    broker = GitHubApprovalBroker(broker_path, instance_id="first-issue-approval")
    destination = TelegramDestination()
    first = ApprovalProposal(ITEM, HEAD, DIGEST)
    question = (
        f"Approve issue outcome\nItem: {ITEM}\nHead: {HEAD}\nDigest: {DIGEST}\n"
        "Risk: bounded\nScope: local\nLimits: no new effects"
    )

    sent = asyncio.run(broker.request(
        first, adapter=destination, chat_id="42", question=question,
        session_key="github:first", authorized_user_id="7",
    ))
    decision = broker.resolve_callback(
        sent.clarify_id, 0, approver="telegram:7", user_id="7", chat_id="42",
        thread_id=None, message_id="9069", destination_id="telegram-bot:test",
    )
    assert decision is not None
    reconciler = ApprovalDecisionReconciler(
        broker_path=broker_path, ledger_path=ledger_path, kanban_path=kanban_path,
        live_reader=lambda _item: LiveContract(ITEM, "open", HEAD, DIGEST, True, kind="issue"),
    )
    first_task = reconciler.reconcile()[0].task_id

    with connect_kanban(kanban_path) as board:
        canonical_task = kb.create_task(
            board, title="canonical issue outcome",
            body=f"Single canonical continuation for {ITEM}, approved issue head {HEAD} and contract digest {DIGEST}.",
            assignee="default", created_by="test", initial_status="running",
            idempotency_key=(
                f"github-approved:{ITEM}:{HEAD}:{DIGEST}:isolated-model-access:{'a' * 64}"
            ), completion_contract="local-only",
        )
        board.execute("UPDATE tasks SET status='done' WHERE id=?", (first_task,))
        board.execute(
            """INSERT INTO task_runs(task_id,status,started_at,ended_at,outcome,metadata)
               VALUES(?,'done',1,2,'completed',?)""",
            (first_task, json.dumps({
                "duplicate_of": canonical_task, "canonical_continuation": canonical_task,
                "approved_head": HEAD, "contract_digest": DIGEST,
                "effects_performed": [], "external_effects_performed": False,
            })),
        )

    successor = ApprovalProposal(ITEM, "7" * 40, DIGEST)
    inherited = broker.try_inherit_successor(
        successor, question=question.replace(HEAD, successor.head_sha),
        session_key="github:successor", chat_id="42", authorized_user_id="7",
        destination_id="telegram-bot:test", thread_id=None, kanban_path=kanban_path,
        ancestry_checker=lambda item, old, new: (item, old, new) == (ITEM, HEAD, successor.head_sha),
        issue_outcome=True,
    )
    assert inherited is not None and inherited.action == "inherited"
    reconciler.live_reader = lambda _item: LiveContract(
        ITEM, "open", successor.head_sha, DIGEST, True, kind="issue")
    assert reconciler.reconcile()[0].task_id == canonical_task

    with connect_kanban(kanban_path) as board:
        add_notify_sub(
            board, task_id=canonical_task, platform="telegram", chat_id="42", user_id="7",
            notifier_profile="default",
        )
        assert kb.block_task(
            board, canonical_task, reason="same approved issue outcome", kind="needs_input")
    gate = Gate(
        task_id=canonical_task, question="Approve the already-approved issue outcome?",
        choices=("Approve", "Decline"), chat_id="42", user_id="7",
        destination_id="telegram-bot:test", executor="default", expires_at=time.time() + 3600,
        scope="incident-loop:issue-outcome", item_key=ITEM,
        head_sha=successor.head_sha, digest=DIGEST,
    )
    source = TypedGateSource(
        gate, {"item_key": ITEM, "head_sha": successor.head_sha, "digest": DIGEST}, ledger_path)
    assert reconcile_gates(kanban_path, sources={canonical_task: source}) == {
        canonical_task: "already_authorized"
    }

    with connect_kanban(kanban_path) as board:
        assert board.execute(
            "SELECT count(*) FROM sqlite_master WHERE name='kanban_gate_outbox'"
        ).fetchone()[0] == 0
        assert kb.unblock_task(board, canonical_task, allow_nested=True)
        assert kb.complete_task(
            board, canonical_task, result="terminal issue outcome",
            metadata={"item_key": ITEM, "contract_digest": DIGEST},
        )
        terminal = board.execute(
            "SELECT status,result FROM tasks WHERE id=?", (canonical_task,)
        ).fetchone()
    assert tuple(terminal) == ("done", "terminal issue outcome")

    with broker._connect() as authority:
        binding = authority.execute(
            "SELECT predecessor_proposal_key,canonical_task_id FROM github_approval_issue_outcomes "
            "WHERE item_key=?", (ITEM,),
        ).fetchone()
        reconciled_tasks = authority.execute(
            "SELECT task_id FROM github_approval_reconciliations ORDER BY decision_id"
        ).fetchall()
        cards = authority.execute(
            "SELECT count(*) FROM github_approval_proposals WHERE message_id IS NOT NULL"
        ).fetchone()[0]
    assert tuple(binding) == (first.canonical_key(), canonical_task)
    assert [row[0] for row in reconciled_tasks] == [first_task, canonical_task]
    assert cards == 1
    assert len(destination.sent) == 1


@pytest.mark.parametrize("alteration", ["scope", "digest", "ancestry", "closed", "binding"])
def test_parked_outcome_inheritance_fails_closed_on_changed_authority_or_proof(tmp_path, alteration):
    reconciler = _reconciler(tmp_path, _live())
    original = f"Approve final outcome\nHead: {HEAD}\nRisk: bounded"
    with reconciler._connect() as db:
        db.execute("UPDATE github_approval_proposals SET question=?", (original,))
    canonical = reconciler.reconcile()[0].task_id
    conn = connect_kanban(tmp_path / "kanban.db")
    try:
        conn.execute("UPDATE tasks SET status='scheduled' WHERE id=?", (canonical,))
        if alteration == "binding":
            conn.execute("UPDATE tasks SET idempotency_key='unrelated' WHERE id=?", (canonical,))
        conn.commit()
    finally:
        conn.close()
    if alteration == "closed":
        with reconciler._connect() as db:
            db.execute("UPDATE github_approval_proposals SET origin_status='closed'")
    successor = ApprovalProposal(ITEM, "7" * 40, "9" * 64 if alteration == "digest" else DIGEST)
    broker = GitHubApprovalBroker(tmp_path / "broker.db", instance_id="test")
    question = original.replace(HEAD, successor.head_sha)
    if alteration == "scope":
        question = question.replace("Risk: bounded", "Risk: expanded")
    assert broker.try_inherit_successor(
        successor, question=question, session_key="github:new", chat_id="42",
        authorized_user_id="7", destination_id="telegram-bot:test", thread_id=None,
        kanban_path=tmp_path / "kanban.db",
        ancestry_checker=lambda *_: alteration != "ancestry",
    ) is None
    assert broker.observe(successor) is None
    assert len(_task_rows(tmp_path / "kanban.db")) == 1


@pytest.mark.parametrize("kind", ["continuation", "older-task", "forged"])
@pytest.mark.parametrize("auto", [False, True])
def test_done_latest_approval_reuses_canonical_issue_task_for_two_heads(tmp_path, kind, auto):
    reconciler = _reconciler(tmp_path, _live())
    question = f"Approve issue outcome\nItem: {ITEM}\nHead: {HEAD}\nDigest: {DIGEST}\nRisk: bounded\nScope: local\nLimits: no new effects"
    with reconciler._connect() as db:
        db.execute("UPDATE github_approval_proposals SET question=?", (question,))
    latest_task = reconciler.reconcile()[0].task_id
    broker = GitHubApprovalBroker(tmp_path / "broker.db", instance_id="test")
    predecessor_key = "5a58c9c3eb18111bc0447af6670dd297ef2cca653ca80620e8868d29460e3a50"
    from hermes_cli.kanban_db import create_task
    source_head = "6" * 40 if kind == "older-task" else HEAD
    source_key = "a" * 64 if kind == "older-task" else predecessor_key
    conn = connect_kanban(tmp_path / "kanban.db")
    try:
        conn.execute("UPDATE tasks SET status='done' WHERE id=?", (latest_task,))
        if kind == "older-task":
            body = (f"Item: `{ITEM}`\nContract digest: `{DIGEST}`\n"
                    f"Proposal key: `{source_key}`\nApproved head: `{source_head}`")
            key = f"github-approval:{source_key}"
        else:
            body = f"Single canonical continuation for {ITEM}, approved issue head {HEAD} and contract digest {DIGEST}."
            key = f"github-approved:{ITEM}:{HEAD}:{DIGEST}:isolated-model-access:{'a' * 64}"
        canonical = create_task(conn, title="canonical issue task", body=body,
                                assignee="default", created_by="test", idempotency_key=key,
                                completion_contract="local-only")
        conn.execute("UPDATE tasks SET status=? WHERE id=?", ("todo" if kind == "older-task" else "running", canonical))
        if kind != 'forged':
            conn.execute("""INSERT INTO task_runs(task_id,status,started_at,ended_at,outcome,metadata)
                VALUES(?,'done',1,2,'completed',?)""", (latest_task, json.dumps({
                'duplicate_of': canonical, 'canonical_continuation': canonical,
                'approved_head': HEAD, 'contract_digest': DIGEST, 'effects_performed': [],
                'external_effects_performed': False,
            })))
        conn.commit()
    finally:
        conn.close()
    if kind == "older-task":
        with reconciler._connect() as db:
            db.execute("""INSERT INTO github_approval_proposals(
                proposal_key,item_key,head_sha,contract_digest_sha256,executor,state,clarify_id,
                session_key,chat_id,authorized_user_id,destination_id,question,message_id,
                callback_bound,response,approver,created_at,updated_at)
                VALUES(?,?,?,?,?,'superseded',?,?,?,?,?,?,NULL,0,'Approve','telegram:7',?,?)""",
                (source_key, ITEM, source_head, DIGEST, 'hermes', 'gha-old', 'github:old',
                 '42', '7', 'telegram-bot:test', question.replace(HEAD, source_head),
                 1_794_591_000., 1_794_591_000.))
            decision = db.execute("""INSERT INTO github_approval_decisions(
                proposal_key,response,approver,state,decided_at)
                VALUES(?,'Approve','telegram:7','pending',?) RETURNING decision_id""",
                (source_key, 1_794_591_001.)).fetchone()[0]
            db.execute("""INSERT INTO github_approval_reconciliations(
                decision_id,proposal_key,outcome,task_id,completed_at)
                VALUES(?,?,'approved',?,?)""", (decision, source_key, canonical, 1_794_591_002.))
    if kind == 'forged':
        with pytest.raises(ValueError, match='duplicate receipt'):
            broker.bind_issue_outcome(predecessor_proposal_key=predecessor_key,
                canonical_task_id=canonical, kanban_path=tmp_path / 'kanban.db',
                ancestry_checker=lambda *_: True)
        return
    if not auto:
        broker.bind_issue_outcome(predecessor_proposal_key=predecessor_key,
                                  canonical_task_id=canonical, kanban_path=tmp_path / "kanban.db",
                                  ancestry_checker=lambda *_: True)
    for head in ("7" * 40, "8" * 40):
        successor = ApprovalProposal(ITEM, head, DIGEST)
        if head == '7' * 40:
            assert broker.try_inherit_successor(
                successor, question=question.replace(HEAD, head), session_key=f'github:{head}',
                chat_id='42', authorized_user_id='7', destination_id='telegram-bot:test',
                thread_id=None, kanban_path=tmp_path / 'kanban.db',
                ancestry_checker=lambda *_: True, issue_outcome=False) is None
        outcome = broker.try_inherit_successor(
            successor, question=question.replace(HEAD, head), session_key=f"github:{head}",
            chat_id="42", authorized_user_id="7", destination_id="telegram-bot:test",
            thread_id=None, kanban_path=tmp_path / "kanban.db", ancestry_checker=lambda *_: True,
            issue_outcome=True)
        assert outcome is not None and outcome.action == "inherited"
        reconciler.live_reader = lambda _item, current=head: _live(head=current)
        assert reconciler.reconcile()[0].task_id == canonical
        assert reconciler.reconcile() == []
        assert len(_task_rows(tmp_path / "kanban.db")) == 2
    assert len(_ledger_rows(tmp_path / "approvals.jsonl")) == 3
    for column, value in [('body', 'forged scope'), ('completion_contract', 'OTHER/REPO'),
                          ('idempotency_key', 'forged')]:
        conn = connect_kanban(tmp_path / 'kanban.db')
        try:
            before = conn.execute(f'SELECT {column} FROM tasks WHERE id=?', (canonical,)).fetchone()[0]
            conn.execute(f'UPDATE tasks SET {column}=? WHERE id=?', (value, canonical))
            conn.commit()
            successor = ApprovalProposal(ITEM, '9' * 40, DIGEST)
            assert broker.try_inherit_successor(
                successor, question=question.replace(HEAD, successor.head_sha),
                session_key='github:tamper', chat_id='42', authorized_user_id='7',
                destination_id='telegram-bot:test', thread_id=None,
                kanban_path=tmp_path / 'kanban.db', ancestry_checker=lambda *_: True,
            ) is None
            conn.execute(f'UPDATE tasks SET {column}=? WHERE id=?', (before, canonical))
            conn.commit()
        finally:
            conn.close()


def test_replay_after_ledger_append_without_receipt_creates_no_duplicate(tmp_path):
    reconciler = _reconciler(tmp_path, _live())
    reconciler.reconcile(stop_after="ledger")

    resumed = reconciler.reconcile()
    replay = reconciler.reconcile()

    assert [result.outcome for result in resumed] == ["approved"]
    assert replay == []
    assert len(_ledger_rows(tmp_path / "approvals.jsonl")) == 1
    assert len(_task_rows(tmp_path / "kanban.db")) == 1


def test_reconciler_waits_for_the_canonical_ledger_lock(tmp_path):
    reconciler = _reconciler(tmp_path, _live())
    canonical_lock = Path(f"{tmp_path / 'approvals.jsonl'}.lock")
    reached_live_read = threading.Event()
    completed = threading.Event()
    reconciler.live_reader = lambda _item: (reached_live_read.set(), _live())[1]

    from gateway.github_approval_reconciler import _exclusive_lock

    with _exclusive_lock(canonical_lock):
        worker = threading.Thread(
            target=lambda: (reconciler.reconcile(), completed.set()), daemon=True,
        )
        worker.start()
        assert not reached_live_read.wait(2.0)
        assert not completed.is_set()
    worker.join(timeout=5.0)

    assert completed.is_set()
    assert reached_live_read.is_set()
    assert len(_ledger_rows(tmp_path / "approvals.jsonl")) == 1


def _seed_bindable_cross_item_successor(
        reconciler: ApprovalDecisionReconciler,
        *, successor_item: str = "owner/repo#520") -> tuple[str, str]:
    successor = ApprovalProposal(successor_item, "7" * 40, "8" * 64)
    broker = GitHubApprovalBroker(reconciler.broker_path, instance_id="successor-seed")
    now = 1_794_591_244.0
    with broker._connect() as db:
        key = successor.canonical_key()
        db.execute(
            """INSERT INTO github_approval_proposals(
                proposal_key,item_key,head_sha,contract_digest_sha256,executor,state,clarify_id,
                session_key,chat_id,authorized_user_id,destination_id,question,message_id,
                callback_bound,response,approver,created_at,updated_at)
                VALUES(?,?,?,?,?,'answered',?,?,?,?,?,?,?,0,'Approve','telegram:7',?,?)""",
            (key, successor.item_key, successor.head_sha, successor.contract_digest_sha256,
             "hermes", "gha-successor", "github:successor", "42", "7", "telegram-bot:test",
             "Approve successor?", "9070", now, now),
        )
        decision_id = db.execute(
            """INSERT INTO github_approval_decisions(
                proposal_key,response,approver,state,decided_at)
                VALUES(?,'Approve','telegram:7','pending',?) RETURNING decision_id""",
            (key, now),
        ).fetchone()[0]
    conn = connect_kanban(reconciler.kanban_path)
    try:
        from hermes_cli.kanban_db import create_task
        task_id = create_task(
            conn, title="successor",
            body=f"Predecessor: `{ITEM}`\nSuccessor: `{successor.item_key}`",
            assignee="default", initial_status="running",
        )
    finally:
        conn.close()
    with broker._connect() as db:
        db.execute(
            "INSERT INTO github_approval_reconciliations VALUES(?,?, 'approved',NULL,'successor',?,?)",
            (decision_id, key, task_id, now),
        )
    return successor.item_key, task_id


def test_binding_during_projection_marks_selected_decision_stale_without_task(tmp_path):
    reconciler = _reconciler(tmp_path, _live())
    successor_item, successor_task_id = _seed_bindable_cross_item_successor(reconciler)
    broker = GitHubApprovalBroker(reconciler.broker_path, instance_id="binder")

    def bind_while_row_is_in_flight(_item):
        broker.bind_item_succession(
            predecessor_item_key=ITEM,
            successor_item_key=successor_item,
            successor_task_id=successor_task_id,
            kanban_path=reconciler.kanban_path,
        )
        return _live()

    reconciler.live_reader = bind_while_row_is_in_flight
    result = reconciler.reconcile()

    assert [(item.outcome, item.reason) for item in result] == [("stale", "item_succession")]
    assert not (tmp_path / "approvals.jsonl").exists()
    assert [row["id"] for row in _task_rows(reconciler.kanban_path)] == [successor_task_id]


def test_binding_after_projection_rejects_live_predecessor_task(tmp_path):
    reconciler = _reconciler(tmp_path, _live())
    successor_item, successor_task_id = _seed_bindable_cross_item_successor(reconciler)
    projected = reconciler.reconcile()
    assert projected[0].outcome == "approved"

    broker = GitHubApprovalBroker(reconciler.broker_path, instance_id="binder")
    with pytest.raises(ValueError, match="predecessor.*nonterminal"):
        broker.bind_item_succession(
            predecessor_item_key=ITEM,
            successor_item_key=successor_item,
            successor_task_id=successor_task_id,
            kanban_path=reconciler.kanban_path,
        )


def test_replay_after_task_creation_reuses_existing_task_without_mutation(tmp_path, monkeypatch):
    reconciler = _reconciler(tmp_path, _live())
    reconciler.reconcile(stop_after="ledger")
    with reconciler._connect():
        row = reconciler._pending(1)[0]
    from hermes_cli.kanban_db import create_task

    conn = connect_kanban(tmp_path / "kanban.db")
    try:
        existing_id = create_task(
            conn, title="existing", body="existing", assignee="default",
            idempotency_key=reconciler._idempotency_key(row), completion_contract="local-only",
        )
    finally:
        conn.close()
    import hermes_cli.kanban_db as kanban_db_module
    monkeypatch.setattr(
        kanban_db_module, "create_task",
        lambda *_args, **_kwargs: pytest.fail("existing idempotency key must be read before mutation"),
    )

    result = reconciler.reconcile()

    assert result[0].task_id == existing_id
    assert len(_task_rows(tmp_path / "kanban.db")) == 1


def test_archived_task_does_not_satisfy_approved_execution(tmp_path):
    reconciler = _reconciler(tmp_path, _live())
    reconciler.reconcile(stop_after="ledger")
    row = reconciler._pending(1)[0]
    from hermes_cli.kanban_db import create_task

    conn = connect_kanban(tmp_path / "kanban.db")
    try:
        archived_id = create_task(
            conn, title="archived", body="archived", assignee="default",
            idempotency_key=reconciler._idempotency_key(row), completion_contract="local-only",
        )
        conn.execute("UPDATE tasks SET status='archived' WHERE id=?", (archived_id,))
        conn.commit()
    finally:
        conn.close()

    result = reconciler.reconcile()

    assert result[0].task_id != archived_id
    assert len(_task_rows(tmp_path / "kanban.db")) == 2


def test_negative_decision_records_terminal_receipt_without_task(tmp_path):
    broker_path = tmp_path / "broker.db"
    _seed_decision(broker_path, response="Do not approve")
    kanban_path = tmp_path / "kanban.db"
    connect_kanban(kanban_path).close()
    reconciler = ApprovalDecisionReconciler(
        broker_path=broker_path,
        ledger_path=tmp_path / "approvals.jsonl",
        kanban_path=kanban_path,
        live_reader=lambda _item: pytest.fail("negative decisions must not read GitHub"),
    )

    result = reconciler.reconcile()

    assert [item.outcome for item in result] == ["rejected"]
    assert not (tmp_path / "approvals.jsonl").exists()
    assert _task_rows(kanban_path) == []


def test_live_reader_revalidates_pr_through_the_pinned_intake_contract():
    calls = []

    def github(endpoint):
        calls.append(endpoint)
        if endpoint.endswith("/issues/519"):
            return {
                "number": 519, "state": "open", "title": "Preview notices",
                "pull_request": {"url": "https://api.github.test/pulls/519"},
            }
        if endpoint.endswith("/pulls/519"):
            return {"number": 519, "state": "open", "head": {"sha": HEAD}}
        raise AssertionError(endpoint)

    payloads = []

    def intake(payload):
        payloads.append(payload)
        return {
            "schema": "hermes.github-intake.v2", "item_key": ITEM,
            "head_sha": HEAD, "contract_accepted": True, "digest": DIGEST,
            "scope": ["preview only"], "limits": {"contract": "no send"},
            "risk": "medio", "binding_status": "pending",
        }

    live = IntakeScriptLiveReader(github_reader=github, intake_runner=intake)(ITEM)

    assert live == LiveContract(
        item_key=ITEM, state="open", head_sha=HEAD,
        contract_digest_sha256=DIGEST, accepted=True, title="Preview notices")
    assert calls == [
        "repos/rbueno69-git/tutordigital-dashboard/issues/519",
        "repos/rbueno69-git/tutordigital-dashboard/pulls/519",
    ]
    assert payloads[0]["action"] == "edited"
    assert payloads[0]["pull_request"]["head"]["sha"] == HEAD


def test_live_reader_marks_closed_issue_terminal_without_contract_validation():
    def github(endpoint):
        assert endpoint.endswith("/issues/519")
        return {"number": 519, "state": "closed", "title": "Closed"}

    reader = IntakeScriptLiveReader(
        github_reader=github,
        intake_runner=lambda _payload: pytest.fail("closed item must not validate an executable contract"),
    )

    live = reader(ITEM)

    assert live.state == "closed"
    assert live.accepted is False


def test_live_reader_returns_unaccepted_when_pinned_validator_rejects_contract():
    def github(endpoint):
        if endpoint.endswith("/issues/519"):
            return {"number": 519, "state": "open", "title": "Invalid", "pull_request": {}}
        if endpoint.endswith("/pulls/519"):
            return {"number": 519, "state": "open", "head": {"sha": HEAD}}
        raise AssertionError(endpoint)

    def reject(_payload):
        raise ContractRejected("contract rejected")

    live = IntakeScriptLiveReader(github_reader=github, intake_runner=reject)(ITEM)

    assert live.state == "open"
    assert live.head_sha == HEAD
    assert live.accepted is False


def test_live_reader_revalidates_exact_comment_contract_digest():
    calls = []

    def github(endpoint):
        calls.append(endpoint)
        if endpoint.endswith("/issues/519"):
            return {
                "number": 519, "state": "open", "title": "Comment contract",
                "labels": [{"name": "pink:auto"}], "pull_request": {},
            }
        if endpoint.endswith("/pulls/519"):
            return {"number": 519, "state": "open", "head": {"sha": HEAD}}
        if endpoint.endswith("/issues/519/comments?per_page=100"):
            return [
                {"id": 77, "body": "old note", "user": {"login": "author"}},
                {"id": 88, "body": "exact approved contract", "user": {"login": "author"}},
            ]
        raise AssertionError(endpoint)

    def intake(payload):
        comment = payload.get("comment")
        if not isinstance(comment, dict):
            raise ContractRejected("item body is not the approved comment contract")
        digest = DIGEST if comment.get("id") == 88 else "b" * 64
        return {
            "schema": "hermes.github-intake.v2", "item_key": ITEM,
            "head_sha": HEAD, "contract_accepted": True, "digest": digest,
            "scope": ["comment contract"], "limits": {"contract": "bounded"},
            "risk": "alto", "binding_status": "pending",
        }

    reader = IntakeScriptLiveReader(github_reader=github, intake_runner=intake)

    live = reader.for_digest(ITEM, DIGEST)

    assert live == LiveContract(
        item_key=ITEM, state="open", head_sha=HEAD,
        contract_digest_sha256=DIGEST, accepted=True, title="Comment contract")
    assert calls[-1].endswith("/issues/519/comments?per_page=100")


def test_reconciler_uses_digest_aware_live_reader_for_comment_contract(tmp_path):
    class DigestAwareReader:
        def __call__(self, _item):
            pytest.fail("generic item-body validation must not replace comment provenance")

        def for_digest(self, item, digest):
            assert item == ITEM
            assert digest == DIGEST
            return _live()

    reconciler = _reconciler(tmp_path, _live())
    reconciler.live_reader = DigestAwareReader()

    result = reconciler.reconcile()

    assert [item.outcome for item in result] == ["approved"]
    assert len(_task_rows(tmp_path / "kanban.db")) == 1


def test_live_reader_rejects_malformed_authority_fields():
    def github(endpoint):
        if endpoint.endswith("/issues/519"):
            return {"number": 519, "state": "open", "title": "Malformed", "pull_request": {}}
        return {"number": 519, "state": "open", "head": {"sha": HEAD}}

    def malformed(_payload):
        return {
            "schema": "hermes.github-intake.v2", "item_key": ITEM,
            "head_sha": HEAD, "contract_accepted": True, "digest": DIGEST,
            "scope": "not-a-list", "limits": {}, "risk": "medio",
            "binding_status": "pending",
        }

    with pytest.raises(RuntimeError, match="authority fields"):
        IntakeScriptLiveReader(github_reader=github, intake_runner=malformed)(ITEM)


def test_live_reader_treats_empty_success_from_validator_as_unaccepted(tmp_path):
    script = tmp_path / "intake"
    script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    script.chmod(0o700)

    def github(endpoint):
        if endpoint.endswith("/issues/519"):
            return {"number": 519, "state": "open", "title": "Invalid", "pull_request": {}}
        return {"number": 519, "state": "open", "head": {"sha": HEAD}}

    live = IntakeScriptLiveReader(github_reader=github, intake_script=script)(ITEM)

    assert live.state == "open"
    assert live.accepted is False


def test_watchdog_recovers_missing_open_contract_once(tmp_path):
    broker_path = tmp_path / "broker.db"
    broker = GitHubApprovalBroker(broker_path, instance_id="test")
    sent = []

    class Destination:
        @staticmethod
        def approval_destination_identity(_clarify_id):
            return "telegram-bot:test"

    def sender(item_key, live, action):
        sent.append((item_key, action))
        broker.admit(
            ApprovalProposal(item_key, live.head_sha, live.contract_digest_sha256),
            adapter=Destination(), chat_id="42", question="Recovered contract",
            session_key="watchdog:1", authorized_user_id="7")

    watchdog = ApprovalWatchdog(
        broker_path=broker_path,
        candidate_items=lambda: [ITEM],
        live_reader=lambda _item: _live(),
        event_sender=sender,
    )

    first = watchdog.run()
    second = watchdog.run()

    assert first == [{"item_key": ITEM, "action": "recover"}]
    assert second == []
    assert sent == [(ITEM, "recover")]


def test_watchdog_retires_actionable_card_when_item_is_terminal(tmp_path):
    broker_path = tmp_path / "broker.db"
    _seed_decision(broker_path)
    sent = []
    watchdog = ApprovalWatchdog(
        broker_path=broker_path,
        candidate_items=list,
        live_reader=lambda _item: _live(state="closed"),
        event_sender=lambda item, _live_item, action: sent.append((item, action)),
    )

    result = watchdog.run()

    assert result == [{"item_key": ITEM, "action": "retire"}]
    assert sent == [(ITEM, "retire")]


def test_existing_pretty_printed_ledger_objects_do_not_block_projection(tmp_path):
    broker_path = tmp_path / "broker.db"
    ledger_path = tmp_path / "approvals.jsonl"
    kanban_path = tmp_path / "kanban.db"
    _seed_decision(broker_path)
    ledger_path.write_text(
        json.dumps({"approval_request_id": "older:approval", "status": "approved"}, indent=2)
        + "\n",
        encoding="utf-8",
    )

    reconciler = ApprovalDecisionReconciler(
        broker_path=broker_path,
        ledger_path=ledger_path,
        kanban_path=kanban_path,
        live_reader=lambda _item: _live(),
        assignee="github-worker",
    )

    result = reconciler.reconcile()

    assert result[0].outcome == "approved"
    raw = ledger_path.read_text(encoding="utf-8")
    decoder = json.JSONDecoder()
    values = []
    offset = 0
    while offset < len(raw):
        while offset < len(raw) and raw[offset].isspace():
            offset += 1
        if offset < len(raw):
            value, offset = decoder.raw_decode(raw, offset)
            values.append(value)
    assert [value["approval_request_id"] for value in values] == [
        "older:approval",
        f"hermes:github:{ITEM}:{HEAD[:12]}:{DIGEST[:16]}",
    ]


@pytest.mark.parametrize(
    ("live", "reason"),
    [
        (_live(state="closed"), "terminal_item"),
        (_live(head="a" * 40), "head_drift"),
        (_live(digest="b" * 64), "contract_drift"),
    ],
)
def test_terminal_or_drifted_decision_becomes_stale_without_task(tmp_path, live, reason):
    reconciler = _reconciler(tmp_path, live)

    result = reconciler.reconcile()

    assert [(item.outcome, item.reason) for item in result] == [("stale", reason)]
    assert not (tmp_path / "approvals.jsonl").exists()
    assert _task_rows(tmp_path / "kanban.db") == []
