"""Preexisting block reconciliation requires an independent typed source."""
import json
import time

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_connect import connect
from hermes_cli.kanban_db_notify import add_notify_sub
from hermes_cli.kanban_gate import Gate, GateStore
from hermes_cli.kanban_gate_reconciliation import reconcile_gates, TypedGateSource


def _blocked(db, *, parent=False, subscriber=True):
    with connect(db) as conn:
        child = kb.create_task(conn, title='incident', assignee='coder')
        if subscriber:
            add_notify_sub(conn, task_id=child, platform='telegram', chat_id='42', user_id='7',
                           notifier_profile='default')
        parent_id = kb.create_task(conn, title='dependent', assignee='coder', parents=[child]) if parent else None
        kb.block_task(conn, child, reason='free text: approve me', kind='needs_input')
    return child, parent_id


def _source(task, *, expires=None, item=None):
    return TypedGateSource(Gate(task_id=task, question='Approve distinct incident action?',
                                choices=('Approve', 'Decline'), chat_id='42', user_id='7',
                                destination_id='telegram-bot:9', executor='coder',
                                expires_at=expires or time.time()+3600,
                                scope='incident-loop:distinct-action', item_key=item,
                                head_sha='a'*40 if item else None,
                                digest='b'*64 if item else None),
                           live_item={'item_key': item, 'head_sha': 'a'*40, 'digest': 'b'*64} if item else None)


def test_plain_block_is_durable_operational_failure_not_approval(tmp_path):
    db = tmp_path/'board.db'
    child, parent = _blocked(db, parent=True)
    assert reconcile_gates(db) == {child: 'missing_source'}
    assert reconcile_gates(db) == {child: 'missing_source'}
    with connect(db) as conn:
        assert kb.get_task(conn, child).status == 'blocked'
        assert kb.get_task(conn, parent).status == 'todo'
        assert conn.execute('select count(*) from kanban_gate_reconciliation where task_id=?', (child,)).fetchone()[0] == 1
        assert conn.execute('select count(*) from task_comments where task_id=? and author=?',
                            (child, 'kanban-gate-reconciliation')).fetchone()[0] == 1
        assert conn.execute("select count(*) from sqlite_master where name='kanban_gate_outbox'").fetchone()[0] == 0


def test_exact_typed_evidence_queues_once_then_callback_claims_once(tmp_path):
    db = tmp_path/'board.db'
    child, parent = _blocked(db, parent=True)
    src = _source(child)
    assert reconcile_gates(db, sources={child: src}) == {child: 'pending'}
    assert reconcile_gates(db, sources={child: src}) == {child: 'pending'}
    store = GateStore(db, owner='gateway')
    key = src.gate.key()
    assert store.claim(key)
    assert not store.claim(key)
    assert store.delivery(key, success=True, message_id='88', bound=True, destination_id='telegram-bot:9') == 'active'
    assert store.resolve(key, 0, user_id='7', chat_id='42', message_id='88', destination_id='telegram-bot:9') == child
    assert store.resolve(key, 0, user_id='7', chat_id='42', message_id='88', destination_id='telegram-bot:9') == child
    with connect(db) as conn:
        assert kb.get_task(conn, parent).status == 'todo'
        assert kb.claim_task(conn, child, claimer='first', expect_assignee='coder') is not None
        assert kb.claim_task(conn, child, claimer='second', expect_assignee='coder') is None
        assert conn.execute('select count(*) from kanban_gate_outbox').fetchone()[0] == 1


def test_missing_route_and_ambiguous_route_fail_closed(tmp_path):
    db = tmp_path/'board.db'
    no_sub, _ = _blocked(db, subscriber=False)
    ambiguous, _ = _blocked(db)
    with connect(db) as conn:
        add_notify_sub(conn, task_id=ambiguous, platform='telegram', chat_id='43', user_id='8',
                       notifier_profile='default')
    assert reconcile_gates(db, sources={no_sub: _source(no_sub), ambiguous: _source(ambiguous)}) == {
        no_sub: 'missing_route', ambiguous: 'ambiguous_route'}
    with connect(db) as conn:
        assert conn.execute("select count(*) from sqlite_master where name='kanban_gate_outbox'").fetchone()[0] == 0


def test_terminal_historical_issue_and_approved_material_never_queued(tmp_path):
    db = tmp_path/'board.db'
    historical, _ = _blocked(db)
    with connect(db) as conn:
        kb.complete_task(conn, historical, summary='settled')
        archived = kb.create_task(conn, title='archived #21', assignee='coder')
        kb.archive_task(conn, archived)
    current, _ = _blocked(db)
    ledger = tmp_path/'approvals.jsonl'
    ledger.write_text(json.dumps({'work_item':'org/repo#21','head_sha':'a'*40,
                                  'contract_digest_sha256':'b'*64,'status':'approved_terminal'})+'\n')
    source = _source(current, item='org/repo#21')
    assert reconcile_gates(db, sources={historical:_source(historical), archived:_source(archived),
                                        current:TypedGateSource(source.gate, source.live_item, ledger)}) == {
        current:'already_authorized'}
    with connect(db) as conn:
        assert conn.execute("select count(*) from sqlite_master where name='kanban_gate_outbox'").fetchone()[0] == 0


def test_existing_pending_gate_does_not_create_failure_or_duplicate(tmp_path):
    db = tmp_path/'board.db'
    child, _ = _blocked(db)
    source = _source(child)
    assert reconcile_gates(db, sources={child:source}) == {child:'pending'}
    assert reconcile_gates(db) == {child:'pending'}
    with connect(db) as conn:
        assert conn.execute('select count(*) from kanban_gate_outbox').fetchone()[0] == 1
        assert conn.execute('select count(*) from task_comments where author=?',
                            ('kanban-gate-reconciliation',)).fetchone()[0] == 0


def test_unauthenticated_subscription_cannot_be_promoted_to_route(tmp_path):
    db = tmp_path/'board.db'
    child, _ = _blocked(db, subscriber=False)
    with connect(db) as conn:
        add_notify_sub(conn, task_id=child, platform='telegram', chat_id='42',
                       notifier_profile='default')
    assert reconcile_gates(db, sources={child:_source(child)}) == {child:'missing_route'}


def test_linked_material_must_match_live_item_and_ledger(tmp_path):
    db = tmp_path/'board.db'
    child, _ = _blocked(db)
    ledger = tmp_path/'approvals.jsonl'
    ledger.write_text(json.dumps({'work_item':'org/repo#21','head_sha':'a'*40,
                                  'contract_digest_sha256':'b'*64,'status':'approved_terminal'})+'\n')
    source = _source(child, item='org/repo#21')
    stale = dict(source.live_item, head_sha='c'*40)
    assert reconcile_gates(db, sources={child:TypedGateSource(source.gate, stale, ledger)}) == {
        child:'invalid_source'}
    with connect(db) as conn:
        assert conn.execute("select count(*) from sqlite_master where name='kanban_gate_outbox'").fetchone()[0] == 0


def test_expired_evidence_and_unrenderable_question_fail_closed(tmp_path):
    db = tmp_path/'board.db'
    expired, _ = _blocked(db)
    invalid, _ = _blocked(db)
    source = _source(invalid)
    from dataclasses import replace
    long = TypedGateSource(replace(source.gate, question='x'*3000))
    assert reconcile_gates(db, sources={expired:_source(expired, expires=time.time()-10), invalid:long}) == {
        expired:'invalid_source', invalid:'invalid_source'}
