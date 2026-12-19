"""A task that keeps blocking on one cause is released only by something new."""
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_loop_hold as hold
from hermes_cli import kanban_specify


@pytest.fixture
def looped(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="needs access", body="contract", assignee="default")
        assert kb.block_task(conn, tid, reason="no access", kind="capability")
        assert kb.unblock_task(conn, tid)  # the first retry stays free
        assert kb.block_task(conn, tid, reason="no access", kind="capability")
        assert kb.get_task(conn, tid).status == "triage"
        yield conn, tid


def _reblock(conn, tid):
    assert kb.block_task(conn, tid, reason="still no access", kind="capability")
    assert kb.get_task(conn, tid).status == "triage"


def test_a_looped_task_is_not_reopened_without_a_new_fact(looped):
    conn, tid = looped
    with pytest.raises(hold.LoopHoldError, match="new-fact"):
        kb.specify_triage_task(conn, tid, body="a reworded plan", author="watchdog")
    task = kb.get_task(conn, tid)
    assert (task.status, task.body) == ("triage", "contract")
    assert "held" in kanban_specify._load_triage_task(tid)[1]


def test_a_new_fact_releases_once_and_is_audited(looped):
    conn, tid = looped
    assert kb.specify_triage_task(conn, tid, new_fact="access granted, receipt 42")
    assert kb.get_task(conn, tid).status == "ready"
    assert [e.payload["new_fact"] for e in kb.list_events(conn, tid) if e.kind == hold.RELEASED_EVENT] == [
        "access granted, receipt 42"]
    _reblock(conn, tid)
    with pytest.raises(hold.LoopHoldError, match="already released it once"):
        kb.specify_triage_task(conn, tid, new_fact="Access  GRANTED, receipt 42")
    with pytest.raises(hold.LoopHoldError, match="last 24h"):
        kb.specify_triage_task(conn, tid, new_fact="another claim")


def test_the_cooldown_expires_and_the_owner_is_never_held(looped):
    conn, tid = looped
    assert kb.specify_triage_task(conn, tid, new_fact="first")
    _reblock(conn, tid)
    conn.execute("UPDATE task_events SET created_at = created_at - ? WHERE kind = ?",
                 (hold.RELEASE_COOLDOWN_SECONDS + 1, hold.RELEASED_EVENT))
    conn.commit()
    assert kb.specify_triage_task(conn, tid, new_fact="second")
    _reblock(conn, tid)
    assert kb.specify_triage_task(conn, tid, by_owner=True)


def test_a_blocked_task_past_the_limit_is_held_for_unblock_and_promote(looped):
    conn, tid = looped
    conn.execute("UPDATE tasks SET status = 'blocked' WHERE id = ?", (tid,))
    conn.commit()
    with pytest.raises(hold.LoopHoldError):
        kb.unblock_task(conn, tid)
    ok, reason = kb.promote_task(conn, tid, actor="watchdog")
    assert not ok and "held" in reason
    assert kb.get_task(conn, tid).status == "blocked"
    assert kb.unblock_task(conn, tid, by_owner=True)


def _telegram(home, text, *, after=60, platform_id="77", kind=None, source="telegram", chat="dm"):
    import sqlite3
    import time
    with sqlite3.connect(home / "state.db") as db:
        db.execute("CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, source TEXT, chat_type TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, "
                   "content TEXT, timestamp REAL, platform_message_id TEXT, display_kind TEXT)")
        db.execute("DELETE FROM messages")
        db.execute("INSERT OR REPLACE INTO sessions VALUES ('s', ?, ?)", (source, chat))
        db.execute("INSERT INTO messages (session_id, role, content, timestamp, platform_message_id, display_kind) "
                   "VALUES ('s', 'user', ?, ?, ?, ?)", (text, time.time() + after, platform_id, kind))


def test_the_owners_telegram_reply_releases_inside_the_cooldown(looped, tmp_path, capsys):
    from hermes_cli.kanban import _release
    conn, tid = looped
    assert kb.specify_triage_task(conn, tid, new_fact="first")
    _reblock(conn, tid)
    assert not _release(conn, tid, "another claim")
    for text in (f"{tid}: pode seguir, autorizo", f"`{tid}: resolvido`", f'[Replying to: "1. x"]\n\n{tid}: Pode seguir'):
        _telegram(kb.kanban_home(), text)
        assert hold.owner_reply(conn, tid, kb.kanban_home())
    assert _release(conn, tid, None)
    assert kb.get_task(conn, tid).status == "ready"


@pytest.mark.parametrize("text, options", [
    ("{t}: encerrar", {}), ("{t}: deixar parada", {}), ("{t}: pode seguir?", {}), ("t_0: pode seguir", {}),
    ("nao disse {t}: pode seguir", {}), ('[Replying to: "\n{t}: pode seguir"]\n\nnao', {}),
    ("{t}: pode seguir", {"after": -60}), ("{t}: pode seguir", {"platform_id": None}),
    ("{t}: pode seguir", {"kind": "internal_notification"}), ("{t}: pode seguir", {"source": "cli"}),
    ("{t}: pode seguir", {"chat": "group"})])
def test_nothing_else_counts_as_the_owners_reply(looped, text, options):
    conn, tid = looped
    _telegram(kb.kanban_home(), text.format(t=tid), **options)
    assert hold.owner_reply(conn, tid, kb.kanban_home()) is None
