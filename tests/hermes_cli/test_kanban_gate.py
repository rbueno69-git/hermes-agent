"""Typed Kanban gates remain independent of free-form block reasons and GitHub issue approval."""

from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_connect import connect
from hermes_cli.kanban_gate import Gate, GateStore


@pytest.fixture
def board(tmp_path):
    db = tmp_path / "board.db"
    with connect(db) as conn:
        parent = kb.create_task(conn, title="Workshop #21", assignee="coder")
        kb.block_task(conn, parent, reason="needs input", kind="needs_input")
        child = kb.create_task(conn, title="Native decision #21", assignee="coder", parents=[parent])
    return db, parent, child


def gate(parent):
    return Gate(task_id=parent, head_sha="a" * 40,
                digest="b" * 64, scope="workshop:publish", question="Publish workshop?",
                choices=("Approve", "Decline"), chat_id="42", user_id="7",
                destination_id="telegram-bot:9", executor="coder", expires_at=2000)


def linked_gate(parent):
    return Gate(**{**gate(parent).__dict__, "item_key": "org/repo#21"})


def test_incident_loop_approval_resumes_canonical_task_once(board):
    db, parent, _ = board
    g = Gate(**{**gate(parent).__dict__, "scope": "incident-loop:resume"})
    store = GateStore(db, owner="gateway")
    store.submit(g, now=1000)
    assert store.claim(g.key(), now=1001)
    assert store.delivery(g.key(), success=True, now=1002, message_id="88", bound=True,
                          destination_id=g.destination_id) == "active"
    args = dict(user_id=g.user_id, chat_id=g.chat_id, message_id="88",
                destination_id=g.destination_id)
    with connect(db) as conn:
        before = conn.execute("SELECT count(*) FROM tasks").fetchone()[0]
    assert store.resolve(g.key(), 0, now=1003, **args) == parent
    restarted = GateStore(db, owner="restarted")
    assert restarted.resolve(g.key(), 0, now=1004, **args) == parent
    assert restarted.resolve(g.key(), 1, now=1004, **args) is None
    with connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == before
        task = kb.get_task(conn, parent)
        assert task is not None
        assert task.assignee == g.executor and task.status == "ready"
        assert conn.execute("SELECT count(*) FROM task_events WHERE task_id=? AND kind='unblocked'",
                            (parent,)).fetchone()[0] == 1
    decision = restarted.get(g.key())
    assert decision is not None and decision["continuation_task_id"] == parent


def test_incident_loop_decline_never_resumes_or_creates_executor(board):
    db, parent, _ = board
    g = Gate(**{**gate(parent).__dict__, "scope": "incident-loop:resume"})
    store = GateStore(db, owner="gateway")
    store.submit(g, now=1000)
    assert store.claim(g.key(), now=1001)
    store.delivery(g.key(), success=True, now=1002, message_id="88", bound=True,
                   destination_id=g.destination_id)
    args = dict(user_id=g.user_id, chat_id=g.chat_id, message_id="88",
                destination_id=g.destination_id)
    with connect(db) as conn:
        before = conn.execute("SELECT count(*) FROM tasks").fetchone()[0]
    assert store.resolve(g.key(), 1, now=1003, **args) is None
    assert store.resolve(g.key(), 1, now=1004, **args) is None
    assert store.resolve(g.key(), 0, now=1004, **args) is None
    with connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == before
        task = kb.get_task(conn, parent)
        assert task is not None and task.status == "blocked"


def test_incident_loop_rejects_wrong_identity_and_changed_assignee(board):
    db, parent, _ = board
    g = Gate(**{**gate(parent).__dict__, "scope": "incident-loop"})
    store = GateStore(db, owner="gateway")
    store.submit(g, now=1000)
    assert store.claim(g.key(), now=1001)
    store.delivery(g.key(), success=True, now=1002, message_id="88", bound=True,
                   destination_id=g.destination_id)
    args = dict(user_id=g.user_id, chat_id=g.chat_id, message_id="88",
                destination_id=g.destination_id)
    with connect(db) as conn:
        before = conn.execute("SELECT count(*) FROM tasks").fetchone()[0]
    assert store.resolve(g.key(), 0, now=1003, **{**args, "user_id": "other"}) is None
    with connect(db) as conn:
        conn.execute("UPDATE tasks SET assignee='other' WHERE id=?", (parent,))
    assert store.resolve(g.key(), 0, now=1003, **args) is None
    with connect(db) as conn:
        task = kb.get_task(conn, parent)
        assert task is not None and task.status == "blocked"
        assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == before


def test_parent_todo_behind_blocked_child_and_typed_gate_survives_restart(board):
    db, parent, child = board
    store = GateStore(db, owner="gateway-1")
    envelope = gate(parent)
    # The child is todo because its parent is blocked; only an explicit envelope is authority.
    with connect(db) as conn:
        assert kb.get_task(conn, child).status == "todo"
    assert store.submit(envelope, now=1000) == "pending"
    assert GateStore(db, owner="gateway-2").get(envelope.key())["state"] == "pending"
    assert store.submit(envelope, now=1001) == "pending"


def test_explicit_failure_retries_but_ambiguous_send_never_reissues(board):
    db, parent, _ = board
    store = GateStore(db, owner="g")
    g = gate(parent)
    store.submit(g, now=1000)
    assert store.claim(g.key(), now=1001)
    store.delivery(g.key(), success=False, now=1002, error="rejected")
    assert store.claim(g.key(), now=1003)
    store.delivery(g.key(), success=True, now=1004, message_id=None, bound=False)
    assert store.get(g.key())["state"] == "unknown"
    assert not GateStore(db, owner="other").claim(g.key(), now=1100)


def test_receipt_callback_binding_expiration_and_unique_continuation(board):
    db, parent, _ = board
    g = gate(parent)
    store = GateStore(db, owner="g")
    store.submit(g, now=1000)
    assert store.claim(g.key(), now=1001)
    store.delivery(g.key(), success=True, now=1002, message_id="88", bound=True,
                   destination_id="telegram-bot:9")
    assert store.get(g.key())["state"] == "active"
    assert store.resolve(g.key(), 0, user_id="8", chat_id="42", message_id="88",
                         destination_id="telegram-bot:9", now=1003) is None
    assert store.resolve(g.key(), 0, user_id="7", chat_id="42", message_id="89",
                         destination_id="telegram-bot:9", now=1003) is None
    result = store.resolve(g.key(), 0, user_id="7", chat_id="42", message_id="88",
                           destination_id="telegram-bot:9", now=1003)
    assert result is not None
    restarted = GateStore(db, owner="restart")
    assert result == restarted.resolve(
        g.key(), 0, user_id="7", chat_id="42", message_id="88",
        destination_id="telegram-bot:9", now=1004)
    assert restarted.resolve(g.key(), 1, user_id="7", chat_id="42", message_id="88",
                             destination_id="telegram-bot:9", now=1004) is None
    assert restarted.submit(g, now=1005) == "decided"
    assert restarted.pending(destination_id="telegram-bot:9") == []
    with connect(db) as conn:
        task = kb.get_task(conn, result)
        assert task is not None and task.assignee == "coder"
        assert conn.execute("SELECT count(*) FROM tasks WHERE idempotency_key=?",
                            ("kanban-gate:" + g.key(),)).fetchone()[0] == 1


def test_expiry_and_scope_supersession_fail_closed(board):
    db, parent, _ = board
    store = GateStore(db, owner="g")
    first = gate(parent)
    store.submit(first, now=1000)
    changed = Gate(**{**first.__dict__, "digest": "c" * 64})
    store.submit(changed, now=1001)
    assert store.get(first.key())["state"] == "superseded"
    assert store.claim(changed.key(), now=1002)
    store.delivery(changed.key(), success=True, now=1003, message_id="99", bound=True,
                   destination_id="telegram-bot:9")
    assert store.resolve(changed.key(), 0, user_id="7", chat_id="42", message_id="99",
                         destination_id="telegram-bot:9", now=2001) is None
    assert store.get(changed.key())["state"] == "expired"


def test_gate_rejects_reversed_authority_labels(board):
    db, parent, _ = board
    reversed_gate = Gate(**{**gate(parent).__dict__, "choices": ("Deny", "Approve")})
    with pytest.raises(ValueError, match="choices"):
        GateStore(db, owner="g").submit(reversed_gate, now=1000)


def test_replacement_supersedes_inflight_send_before_its_receipt(board):
    db, parent, _ = board
    store = GateStore(db, owner="g")
    first = gate(parent)
    store.submit(first, now=1000)
    assert store.claim(first.key(), now=1001)
    replacement = Gate(**{**first.__dict__, "digest": "c" * 64})
    store.submit(replacement, now=1002)
    assert store.delivery(first.key(), success=True, now=1003, message_id="88", bound=True,
                          destination_id="telegram-bot:9") != "active"
    assert store.get(first.key())["state"] == "superseded"
    assert store.resolve(first.key(), 0, user_id="7", chat_id="42", message_id="88",
                         destination_id="telegram-bot:9", now=1004) is None


def test_unblocked_task_does_not_render_pending_card(board):
    db, parent, _ = board
    store = GateStore(db, owner="g")
    g = gate(parent)
    store.submit(g, now=1000)
    with connect(db) as conn:
        assert kb.unblock_task(conn, parent)
    assert not store.claim(g.key(), now=1001)
    assert store.get(g.key())["state"] == "superseded"


def test_producer_checks_live_item_and_issue_ledger_without_inheriting_issue_authority(board, tmp_path):
    db, parent, _ = board
    store = GateStore(db, owner="producer")
    g = linked_gate(parent)
    ledger = tmp_path / "approvals.jsonl"
    ledger.write_text('{"work_item":"org/repo#21","status":"approved_terminal",'
                      '"head_sha":"' + "a" * 40 + '","contract_digest_sha256":"' + "b" * 64 + '"}\n')
    live = {"item_key": "org/repo#21", "head_sha": "a" * 40, "digest": "b" * 64}
    with pytest.raises(ValueError, match="live item"):
        store.submit_checked(g, live_item={**live, "head_sha": "c" * 40},
                             issue_ledger=ledger, now=1000)
    assert store.get(g.key()) is None
    ledger.write_text('{"work_item":"org/repo#21","status":"denied_terminal"}\n')
    with pytest.raises(ValueError, match="issue authority"):
        store.submit_checked(g, live_item=live, issue_ledger=ledger, now=1000)
    ledger.write_text('{"work_item":"org/repo#21","status":"approved_terminal",'
                      '"head_sha":"' + "a" * 40 + '","contract_digest_sha256":"' + "b" * 64 + '"}\n')
    assert store.submit_checked(g, live_item=live, issue_ledger=ledger, now=1000) == "pending"
    assert store.get(g.key())["state"] == "pending"


def test_successor_ledger_authorizes_exact_live_material(board, tmp_path):
    db, parent, _ = board
    g = linked_gate(parent)
    ledger = tmp_path / "approvals.jsonl"
    ledger.write_text('{"work_item":"org/repo#21","status":"approved_terminal_successor_contract",'
                      '"head_sha":"' + "a" * 40 + '","contract_digest_sha256":"' + "b" * 64 + '"}\n')
    store = GateStore(db, owner="producer")
    assert store.submit_checked(g, live_item={"item_key": g.item_key, "head_sha": g.head_sha,
                                                   "digest": g.digest}, issue_ledger=ledger, now=1000) == "pending"


def test_linked_gate_cannot_bypass_live_issue_reconciliation(board):
    db, parent, _ = board
    with pytest.raises(ValueError, match="checked"):
        GateStore(db, owner="producer").submit(linked_gate(parent), now=1000)


def test_callback_refuses_changed_block_kind_or_executor(board):
    db, parent, _ = board
    store = GateStore(db, owner="gateway")
    g = Gate(**{**gate(parent).__dict__, "item_key": None, "head_sha": None, "digest": None})
    store.submit(g, now=1000)
    assert store.claim(g.key(), now=1001)
    store.delivery(g.key(), success=True, now=1002, message_id="88", bound=True,
                   destination_id=g.destination_id)
    with connect(db) as conn:
        conn.execute("UPDATE tasks SET block_kind='capability' WHERE id=?", (parent,))
    assert store.resolve(g.key(), 0, user_id=g.user_id, chat_id=g.chat_id, message_id="88",
                         destination_id=g.destination_id, now=1003) is None
    with connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM tasks WHERE idempotency_key=?",
                            ("kanban-gate:" + g.key(),)).fetchone()[0] == 0


def test_callback_refuses_changed_executor(board):
    db, parent, _ = board
    store = GateStore(db, owner="gateway")
    g = gate(parent)
    store.submit(g, now=1000)
    assert store.claim(g.key(), now=1001)
    store.delivery(g.key(), success=True, now=1002, message_id="88", bound=True,
                   destination_id=g.destination_id)
    with connect(db) as conn:
        conn.execute("UPDATE tasks SET assignee='other' WHERE id=?", (parent,))
    assert store.resolve(g.key(), 0, user_id=g.user_id, chat_id=g.chat_id, message_id="88",
                         destination_id=g.destination_id, now=1003) is None
    row = store.get(g.key())
    assert row is not None and row["state"] == "expired"


def test_long_question_cannot_hide_approval_labels(board):
    db, parent, _ = board
    g = Gate(**{**gate(parent).__dict__, "question": "q" * 4096})
    with pytest.raises(ValueError, match="question"):
        GateStore(db, owner="producer").submit(g, now=1000)


def test_producer_requires_authenticated_subscription_before_queueing(board, tmp_path):
    from hermes_cli.kanban_gate_producer import produce_gate
    from hermes_cli.kanban_db_notify import add_notify_sub

    db, parent, _ = board
    g = linked_gate(parent)
    ledger = tmp_path / "approvals.jsonl"
    ledger.write_text('{"work_item":"org/repo#21","status":"approved_terminal",'
                      '"head_sha":"' + "a" * 40 + '","contract_digest_sha256":"' + "b" * 64 + '"}\n')
    live = {"item_key": g.item_key, "head_sha": g.head_sha, "digest": g.digest}
    with pytest.raises(ValueError, match="authenticated Telegram subscription"):
        produce_gate(db, g, live_item=live, issue_ledger=ledger, now=1000)
    with connect(db) as conn:
        add_notify_sub(conn, task_id=parent, platform="telegram", chat_id="42", user_id="7",
                       notifier_profile="default")
    assert produce_gate(db, g, live_item=live, issue_ledger=ledger, now=1000) == "pending"
    assert produce_gate(db, g, live_item=live, issue_ledger=ledger, now=1001) == "pending"
    assert GateStore(db, owner="reader").get(g.key())["state"] == "pending"


def test_cli_producer_accepts_exact_manifest_without_free_text_inference(board, tmp_path, monkeypatch):
    import json
    from dataclasses import asdict
    from argparse import Namespace
    from hermes_cli import kanban
    from hermes_cli.kanban_db_notify import add_notify_sub

    db, parent, _ = board
    g = Gate(**{**linked_gate(parent).__dict__, "expires_at": 9999999999})
    with connect(db) as conn:
        add_notify_sub(conn, task_id=parent, platform="telegram", chat_id="42", user_id="7",
                       notifier_profile="default")
    ledger = tmp_path / "approvals.jsonl"
    ledger.write_text('{"work_item":"org/repo#21","status":"approved_terminal",'
                      '"head_sha":"' + "a" * 40 + '","contract_digest_sha256":"' + "b" * 64 + '"}\n')
    manifest = tmp_path / "request.json"
    manifest.write_text(json.dumps({"gate": asdict(g), "live_item": {
        "item_key": g.item_key, "head_sha": g.head_sha, "digest": g.digest}}))
    monkeypatch.setattr(kanban.kb, "kanban_db_path", lambda *a, **k: db)
    args = Namespace(manifest=str(manifest), issue_ledger=str(ledger))
    assert kanban._cmd_gate_submit(args) == 0
    assert GateStore(db, owner="reader").get(g.key())["state"] == "pending"
    manifest.write_text(json.dumps({"gate": {**asdict(g), "board": "other"}, "live_item": {
        "item_key": g.item_key, "head_sha": g.head_sha, "digest": g.digest}}))
    with pytest.raises(ValueError, match="selected Kanban board"):
        kanban._cmd_gate_submit(args)
