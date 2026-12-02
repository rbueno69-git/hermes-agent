"""Budget exhaustion continues one card, without spending its real-error breaker (#754)."""
import json
from pathlib import Path

import pytest
from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, kanban_db_dispatch as kbd


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = tmp_path / '.hermes'
    home.mkdir()
    monkeypatch.setenv('HERMES_HOME', str(home))
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    kb.init_db()
    with kbc.connect() as conn:
        yield conn


def test_fourth_budget_exhaustion_blocks_without_spending_real_failure_budget(board):
    tid = kb.create_task(board, title='long-running', assignee='default')
    for number in range(1, 5):
        assert kb.claim_task(board, tid) is not None
        assert kbd._record_task_failure(
            board, tid, 'iteration budget exhausted', outcome='timed_out',
            failure_limit=1, release_claim=True, end_run=True,
            event_payload_extra={'budget_used': 150, 'budget_max': 150,
                                 'progress_summary': f'finished step {number}'},
        ) is (number == 4)
        row = board.execute('SELECT status, consecutive_failures FROM tasks WHERE id=?', (tid,)).fetchone()
        assert row['consecutive_failures'] == 0
        assert row['status'] == ('blocked' if number == 4 else 'ready')
        meta = json.loads(board.execute('SELECT metadata FROM task_runs WHERE task_id=? ORDER BY id DESC LIMIT 1', (tid,)).fetchone()[0])
        assert meta['budget_continuations'] == number
        assert meta['progress_summary'] == f'finished step {number}'
    event = board.execute("SELECT payload FROM task_events WHERE task_id=? AND kind='gave_up' ORDER BY id DESC LIMIT 1", (tid,)).fetchone()
    assert 'finished step 4' in json.loads(event[0])['error']
    assert json.loads(event[0])['sticky'] is True
    assert not kbd._record_task_failure(board, tid, 'budget replay', outcome='timed_out',
        release_claim=True, end_run=True,
        event_payload_extra={'budget_used': 150, 'budget_max': 150})
    assert board.execute("SELECT count(*) FROM task_events WHERE task_id=? AND kind='gave_up'", (tid,)).fetchone()[0] == 1
    kb.recompute_ready(board)
    assert board.execute('SELECT status FROM tasks WHERE id=?', (tid,)).fetchone()[0] == 'blocked'


def test_real_failure_after_budget_still_spends_breaker(board):
    tid = kb.create_task(board, title='real-error', assignee='default')
    assert kb.claim_task(board, tid)
    kbd._record_task_failure(board, tid, 'budget', outcome='timed_out', failure_limit=2,
                             release_claim=True, end_run=True,
                             event_payload_extra={'budget_used': 150, 'budget_max': 150})
    assert kb.claim_task(board, tid)
    assert not kbd._record_task_failure(board, tid, 'real crash', outcome='crashed',
                                         failure_limit=2, release_claim=True, end_run=True)
    assert board.execute('SELECT consecutive_failures FROM tasks WHERE id=?', (tid,)).fetchone()[0] == 1


def test_stale_budget_owner_cannot_close_successor_run(board):
    tid = kb.create_task(board, title='stale-owner', assignee='default')
    assert kb.claim_task(board, tid)
    old_run, old_claim = board.execute('SELECT current_run_id, claim_lock FROM tasks WHERE id=?', (tid,)).fetchone()
    assert not kbd._record_task_failure(board, tid, 'budget', outcome='timed_out',
        release_claim=True, end_run=True, expected_run_id=old_run,
        expected_claim_lock=old_claim,
        event_payload_extra={'budget_used': 150, 'budget_max': 150})
    assert kb.claim_task(board, tid)
    new_run, new_claim = board.execute('SELECT current_run_id, claim_lock FROM tasks WHERE id=?', (tid,)).fetchone()
    assert not kbd._record_task_failure(board, tid, 'old budget replay', outcome='timed_out',
        release_claim=True, end_run=True, expected_run_id=old_run,
        expected_claim_lock=old_claim,
        event_payload_extra={'budget_used': 150, 'budget_max': 150})
    row = board.execute('SELECT status, claim_lock, current_run_id FROM tasks WHERE id=?', (tid,)).fetchone()
    assert tuple(row) == ('running', new_claim, new_run)
