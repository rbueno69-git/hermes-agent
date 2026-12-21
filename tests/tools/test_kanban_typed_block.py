"""A blocked incident must have an explicit, deliverable typed decision."""
import json
import time

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_connect import connect
from hermes_cli.kanban_db_notify import add_notify_sub
from hermes_cli.kanban_gate import GateStore
from tools.kanban_tools import _handle_block


def test_typed_block_queues_once_and_resumes_same_task(tmp_path, monkeypatch):
    path = tmp_path / 'board.db'
    monkeypatch.setenv('HERMES_KANBAN_DB', str(path))
    with connect(path) as db:
        child = kb.create_task(db, title='incident #21', assignee='coder')
        parent = kb.create_task(db, title='incident parent', assignee='coder', parents=[child])
        add_notify_sub(db, task_id=child, platform='telegram', chat_id='42', user_id='7', notifier_profile='default')
    decision = {'question': 'Resume incident?', 'scope': 'incident-loop:resume',
                'destination_id': 'telegram-bot:9', 'expires_at': time.time() + 3600}
    result = json.loads(_handle_block({'task_id': child, 'reason': 'waiting for decision',
                                       'kind': 'needs_input', 'decision': decision}))
    assert result.get('gate_key'), result
    key = result['gate_key']
    assert GateStore(path, owner='reader').get(key)['state'] == 'pending'
    with connect(path) as db:
        assert kb.get_task(db, parent).status == 'todo'
        assert kb.get_task(db, child).status == 'blocked'
    store = GateStore(path, owner='gateway')
    assert store.claim(key)
    assert store.delivery(key, success=True, message_id='88', bound=True, destination_id='telegram-bot:9') == 'active'
    assert store.resolve(key, 0, user_id='7', chat_id='42', message_id='88', destination_id='telegram-bot:9') == child
    with connect(path) as db:
        assert kb.get_task(db, child).status == 'ready'
        assert kb.get_task(db, parent).status == 'todo'
        assert kb.claim_task(db, child, claimer='first', expect_assignee='coder') is not None
        assert kb.claim_task(db, child, claimer='second', expect_assignee='coder') is None


def test_typed_block_without_authenticated_sub_does_not_block(tmp_path, monkeypatch):
    path = tmp_path / 'board.db'
    monkeypatch.setenv('HERMES_KANBAN_DB', str(path))
    with connect(path) as db:
        task = kb.create_task(db, title='incident', assignee='coder')
    decision = {'question': 'Resume?', 'scope': 'incident-loop',
                'destination_id': 'telegram-bot:9', 'expires_at': time.time() + 3600}
    result = json.loads(_handle_block({'task_id': task, 'reason': 'input',
                                       'kind': 'needs_input', 'decision': decision}))
    assert 'authenticated' in str(result).lower(), result
    with connect(path) as db:
        assert kb.get_task(db, task).status != 'blocked'


def test_ambiguous_subscriptions_refuse_decision_before_block(tmp_path, monkeypatch):
    path = tmp_path / 'board.db'
    monkeypatch.setenv('HERMES_KANBAN_DB', str(path))
    with connect(path) as db:
        task = kb.create_task(db, title='incident', assignee='coder')
        add_notify_sub(db, task_id=task, platform='telegram', chat_id='42', user_id='7', notifier_profile='default')
        add_notify_sub(db, task_id=task, platform='telegram', chat_id='43', user_id='8', notifier_profile='default')
    result = json.loads(_handle_block({'task_id': task, 'reason': 'input', 'kind': 'needs_input',
                                       'decision': {'question': 'Resume?', 'scope': 'incident-loop',
                                                    'destination_id': 'telegram-bot:9',
                                                    'expires_at': time.time() + 3600}}))
    assert 'exactly one' in str(result).lower()
    with connect(path) as db:
        assert kb.get_task(db, task).status != 'blocked'


def test_linked_block_requires_exact_approved_material_before_transition(tmp_path, monkeypatch):
    path = tmp_path / 'board.db'
    monkeypatch.setenv('HERMES_KANBAN_DB', str(path))
    with connect(path) as db:
        task = kb.create_task(db, title='incident #21', assignee='coder')
        add_notify_sub(db, task_id=task, platform='telegram', chat_id='42', user_id='7', notifier_profile='default')
    ledger = tmp_path / 'approvals.jsonl'
    ledger.write_text(json.dumps({'work_item': 'org/repo#21', 'head_sha': 'a' * 40,
                                  'contract_digest_sha256': 'b' * 64, 'status': 'approved_terminal'}) + '\n')
    decision = {'question': 'Approve distinct incident action?', 'scope': 'incident-loop:action',
                'destination_id': 'telegram-bot:9', 'expires_at': time.time() + 3600,
                'item_key': 'org/repo#21', 'head_sha': 'a' * 40, 'digest': 'b' * 64,
                'live_item': {'item_key': 'org/repo#21', 'head_sha': 'c' * 40, 'digest': 'b' * 64},
                'issue_ledger': str(ledger)}
    args = {'task_id': task, 'reason': 'requires incident action', 'kind': 'needs_input',
            'decision': decision}
    assert 'live item' in str(json.loads(_handle_block(args))).lower()
    with connect(path) as db:
        assert kb.get_task(db, task).status != 'blocked'
    decision['live_item']['head_sha'] = 'a' * 40
    result = json.loads(_handle_block(args))
    assert result.get('gate_state') == 'pending', result
    assert GateStore(path, owner='reader').get(result['gate_key'])['state'] == 'pending'


def test_plain_needs_input_never_infers_decision_from_reason(tmp_path, monkeypatch):
    path = tmp_path / 'board.db'
    monkeypatch.setenv('HERMES_KANBAN_DB', str(path))
    with connect(path) as db:
        task = kb.create_task(db, title='external predicate', assignee='coder')
    result = json.loads(_handle_block({'task_id': task, 'reason': 'already authorized; wait for access',
                                       'kind': 'needs_input'}))
    assert result.get('ok'), result
    with connect(path) as db:
        assert db.execute("SELECT 1 FROM sqlite_master WHERE name='kanban_gate_outbox'").fetchone() is None


def _block_with_chat(path, chat_id):
    with connect(path) as db:
        task = kb.create_task(db, title='intake contract', assignee='coder')
        # The GitHub intake records the chat only, never the user.
        add_notify_sub(db, task_id=task, platform='telegram', chat_id=chat_id, notifier_profile='default')
    return task, json.loads(_handle_block({
        'task_id': task, 'reason': 'input', 'kind': 'needs_input',
        'decision': {'question': 'Resume?', 'scope': 'incident-loop', 'destination_id': 'telegram-bot:9',
                     'expires_at': time.time() + 3600}}))


def test_private_chat_without_user_id_is_answerable_only_by_its_owner(tmp_path, monkeypatch):
    path = tmp_path / 'board.db'
    monkeypatch.setenv('HERMES_KANBAN_DB', str(path))
    task, result = _block_with_chat(path, '42')
    key = result.get('gate_key')
    assert key, result
    store = GateStore(path, owner='gateway')
    assert store.claim(key)
    store.delivery(key, success=True, message_id='88', bound=True, destination_id='telegram-bot:9')
    assert store.resolve(key, 0, user_id='7', chat_id='42', message_id='88', destination_id='telegram-bot:9') is None
    with connect(path) as db:
        assert kb.get_task(db, task).status == 'blocked'
    assert store.resolve(key, 0, user_id='42', chat_id='42', message_id='88', destination_id='telegram-bot:9') == task


@pytest.mark.parametrize('chat_id', ['-42', '-1001234', '@canal', '0'])
def test_shared_chat_without_user_id_never_names_a_decider(tmp_path, monkeypatch, chat_id):
    path = tmp_path / 'board.db'
    monkeypatch.setenv('HERMES_KANBAN_DB', str(path))
    task, result = _block_with_chat(path, chat_id)
    assert 'exactly one' in str(result).lower(), result
    with connect(path) as db:
        assert kb.get_task(db, task).status != 'blocked'
