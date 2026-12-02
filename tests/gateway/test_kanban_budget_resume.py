"""A budget continuation restores the previous attempt's exact task history (#754)."""
import json
from pathlib import Path
from types import SimpleNamespace

from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, kanban_db_dispatch as kbd
from gateway import session_kanban
from gateway import kanban_watchers_notifier as notifier


def test_budget_notification_names_checkpoint_and_fourth_block_not_failure():
    n = SimpleNamespace(head='Kanban t-budget', task_id='t-budget')
    checkpoint = SimpleNamespace(payload={'budget_used': 150, 'budget_max': 150,
                                         'budget_continuations': 1})
    stopped = SimpleNamespace(payload={'budget_used': 150, 'budget_max': 150,
                                      'budget_continuations': 4,
                                      'progress_summary': 'rollback prepared',
                                      'error': 'iteration budget'})
    resumed_text = notifier._fmt_timed_out(checkpoint, n)[0].lower()
    blocked_text = notifier._fmt_gave_up(stopped, n)[0].lower()
    assert '150' in resumed_text and ('continu' in resumed_text or 'retom' in resumed_text)
    assert '150' in blocked_text and 'rollback prepared' in blocked_text
    assert 'fail' not in blocked_text and 'falh' not in blocked_text


def test_next_run_resumes_previous_transcript_and_progress(tmp_path, monkeypatch):
    home = tmp_path / '.hermes'
    home.mkdir()
    monkeypatch.setenv('HERMES_HOME', str(home))
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    kb.init_db()
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title='deploy with rollback', assignee='default')
        assert kb.claim_task(conn, tid)
        old_run = conn.execute('SELECT current_run_id FROM tasks WHERE id=?', (tid,)).fetchone()[0]
        with kb.write_txn(conn):
            kb._append_event(conn, tid, 'owner_admitted',
                             {'session_id': 'local-prior-session', 'db': str(home / 'state.db')}, run_id=old_run)
        assert not kbd._record_task_failure(conn, tid, 'budget', outcome='timed_out',
            release_claim=True, end_run=True,
            event_payload_extra={'budget_used': 150, 'budget_max': 150,
                                 'progress_summary': 'rollback prepared'})
        assert kb.claim_task(conn, tid)
        current_run = conn.execute('SELECT current_run_id FROM tasks WHERE id=?', (tid,)).fetchone()[0]
        old_history = [{'role': 'user', 'content': 'early transcript ' + 'x' * (4 * 1024 * 1024)},
                       {'role': 'assistant', 'content': 'old step finished'},
                       {'role': 'user', 'content': 'prepare rollback'},
                       {'role': 'assistant', 'content': 'rollback prepared'}]
        class Store:
            scope = object()
            messages = None
            def __init__(self):
                self.messages = self
            def read_conversation(self, sid):
                assert sid == 'local-prior-session'
                return [type('Msg', (), {'as_openai_message': lambda self, row=row: row})()
                        for row in old_history]
        context = {'task_id': tid, 'run_id': current_run, 'db': str(home / 'kanban.db')}
        history, progress = session_kanban._budget_continuation(Store(), home / 'state.db', context)
        assert history == old_history[-2:]
        assert 'rollback prepared' in progress
        assert tid in progress


def test_third_run_retains_work_from_both_prior_budget_runs(tmp_path, monkeypatch):
    home = tmp_path / '.hermes'
    home.mkdir()
    monkeypatch.setenv('HERMES_HOME', str(home))
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    kb.init_db()
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title='three-run job', assignee='default')
        histories = {}
        for step in ('created backup', 'validated candidate'):
            assert kb.claim_task(conn, tid)
            run = conn.execute('SELECT current_run_id FROM tasks WHERE id=?', (tid,)).fetchone()[0]
            sid = f'local-run-{run}'
            with kb.write_txn(conn):
                kb._append_event(conn, tid, 'owner_admitted',
                    {'session_id': sid, 'db': str(home / 'state.db')}, run_id=run)
            histories[sid] = [{'role': 'user', 'content': step},
                              {'role': 'assistant', 'content': f'{step} done'}]
            assert not kbd._record_task_failure(conn, tid, 'budget', outcome='timed_out',
                release_claim=True, end_run=True,
                event_payload_extra={'budget_used': 150, 'budget_max': 150,
                                     'progress_summary': step})
        assert kb.claim_task(conn, tid)
        current_run = conn.execute('SELECT current_run_id FROM tasks WHERE id=?', (tid,)).fetchone()[0]
        class Store:
            def __init__(self):
                self.messages = self
            def read_conversation(self, sid):
                return [type('Msg', (), {'as_openai_message': lambda self, row=row: row})()
                        for row in histories[sid]]
        history, progress = session_kanban._budget_continuation(Store(), home / 'state.db',
            {'task_id': tid, 'run_id': current_run, 'db': str(home / 'kanban.db')})
        assert history == [row for rows in histories.values() for row in rows]
        assert 'validated candidate' in progress
