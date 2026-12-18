"""A receipt that arrives late must not kill the worker nor apply its write twice."""
import pytest

from tests.persistence_sqlite.workers._runtime_worker import setup_store


def _messages(holder):
    return holder._read_one("SELECT COUNT(*) FROM messages WHERE session_id = 'owned'", ())[0]


def test_a_lost_receipt_is_replayed_once_and_applied_once(backend, scope_a, tmp_path):
    holder, store, _scope = setup_store(backend.open(scope_a), tmp_path)
    try:
        before, real, sent = _messages(holder), store.rpc, []

        def lost_once(method, **params):
            result = real(method, **params)
            sent.append(params['sequence'])
            if len(sent) == 1:
                raise TimeoutError('worker_receipt_timeout')
            return result
        store.rpc = lost_once
        store.append_messages_batch('owned', [{'role': 'assistant', 'content': 'done', 'finish_reason': 'stop'}])
        assert sent == [sent[0]] * 2
        assert _messages(holder) == before + 1
        assert store.failure is None and store.journal['pending'] == []
        assert store.finish()['status'] == 'terminal'
    finally:
        store.close()


def test_a_second_timeout_still_fails(backend, scope_a, tmp_path):
    _holder, store, _scope = setup_store(backend.open(scope_a), tmp_path)
    calls = []
    real = store.rpc

    def never(method, **params):
        calls.append(method)
        raise TimeoutError('worker_receipt_timeout')
    store.rpc = never
    with pytest.raises(TimeoutError):
        store.append_messages_batch('owned', [{'role': 'assistant', 'content': 'x', 'finish_reason': 'stop'}])
    assert len(calls) == 2
    store.rpc = real
    store.retry_pending()
    store.close()
