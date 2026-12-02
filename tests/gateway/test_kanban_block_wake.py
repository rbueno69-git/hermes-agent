"""Persisted Kanban block events wake the existing remediation job exactly once."""

from pathlib import Path
import json
import os
import subprocess
import sys

import pytest
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


def test_wake_replays_blocks_but_not_dependency_wait(tmp_path, monkeypatch):
    from gateway import kanban_block_wake as wake

    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    receipts = []
    def trigger(job, extra_prompt=None):
        receipts.append((job, extra_prompt))
        return {"id": job, "manual_run_prompt": extra_prompt}

    with kbc.connect_closing() as conn:
        parent = kb.create_task(conn, title="parent", assignee="worker")
        child = kb.create_task(conn, title="child", assignee="worker", parents=[parent])
        assert wake.wake_board(conn, trigger) == []
        assert not receipts
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (parent,))
        assert kb.block_task(conn, parent, reason="repair", kind="capability")
        events = wake.wake_board(conn, trigger)
        assert len(events) == 1 and events[0]["task_id"] == parent
        assert events[0]["kind"] == "blocked"
        assert receipts[0][0] == wake.REMEDIATION_JOB_ID
        assert str(events[0]["event_id"]) in receipts[0][1]
        assert wake.wake_board(conn, trigger) == []
        assert len(receipts) == 1
        # A fresh connection represents a Gateway restart: the receipt persists.
    with kbc.connect_closing() as conn:
        assert wake.wake_board(conn, trigger) == []
        assert len(receipts) == 1
        kb.unblock_task(conn, parent)
        assert kb.block_task(conn, parent, reason="repair", kind="capability")
        loop = wake.wake_board(conn, trigger)
        assert len(loop) == 1 and loop[0]["kind"] == "block_loop_detected"
        assert kb.get_task(conn, parent).status == "triage"
        assert kb.get_task(conn, child).status == "todo"
        # A dispatcher breaker and a dashboard drag-to-block are committed
        # events too; status=ready and dependency_wait cannot wake.
        with kb.write_txn(conn):
            kb._append_event(conn, child, "gave_up", {"failures": 2})
            kb._append_event(conn, child, "status", {"status": "blocked"})
            kb._append_event(conn, child, "status", {"status": "ready"})
        routed = wake.wake_board(conn, trigger)
        assert [e["kind"] for e in routed] == ["gave_up", "status"]
        assert wake.wake_board(conn, trigger) == []


def test_failed_trigger_is_replayed_without_ack(tmp_path, monkeypatch):
    from gateway import kanban_block_wake as wake

    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    with kbc.connect_closing() as conn:
        assert wake.wake_board(conn, lambda *a, **k: pytest.fail("baseline must not trigger")) == []
        tid = kb.create_task(conn, title="retry", assignee="worker")
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (tid,))
        kb.block_task(conn, tid, reason="retry", kind="transient")
        with pytest.raises(RuntimeError):
            wake.wake_board(conn, lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline")))
        seen = wake.wake_board(conn, lambda job, extra_prompt: {"id": job, "manual_run_prompt": extra_prompt})
        assert len(seen) == 1
        assert wake.wake_board(conn, lambda *a, **k: pytest.fail("duplicate")) == []


def test_monitor_sees_event_even_after_card_leaves_blocked(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    script = Path(__file__).resolve().parents[2] / "scripts/github-kanban-blocked-monitor.py"
    db_path = home / "kanban.db"

    def monitor():
        output = subprocess.check_output(
            [sys.executable, str(script)],
            env={**os.environ, "HERMES_KANBAN_DB": str(db_path)}, text=True,
        )
        return json.loads(output)

    before = monitor()
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="quick recovery", assignee="worker")
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (tid,))
        kb.block_task(conn, tid, reason="repair", kind="transient")
        block = conn.execute("SELECT MAX(id) FROM task_events WHERE kind='blocked'").fetchone()[0]
        kb.unblock_task(conn, tid)
    after = monitor()
    assert before != after
    assert {"last_block_event_id": block} in after
