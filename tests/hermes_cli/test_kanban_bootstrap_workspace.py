"""Dispatcher admission refuses a Hermes source checkout lacking its own PM selection."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


@pytest.mark.parametrize("lane", ["ready", "review"])
@pytest.mark.parametrize("project_linked", [False, True])
def test_invalid_hermes_worktree_routes_same_card_to_scratch_without_retry(
    tmp_path, monkeypatch, all_assignees_spawnable, lane, project_linked,
):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    repo = tmp_path / "hermes-source"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.invalid")
    (repo / "pyproject.toml").write_text("[project]\nname='hermes-agent'\nversion='0.1'\n")
    _git(repo, "add", "pyproject.toml")
    _git(repo, "commit", "-m", "seed")
    candidate = tmp_path / "candidate"
    _git(repo, "worktree", "add", "-b", "candidate", str(candidate))
    monkeypatch.setattr(kbd, "project_root_str", lambda: str(repo))
    kb.init_db()
    calls = []

    def spawn(task, workspace):
        calls.append((task.id, workspace))
        return 4242

    with kbc.connect() as conn:
        bad = kb.create_task(conn, title="bad", assignee="default", workspace_kind="worktree",
                             workspace_path=str(candidate), branch_name="candidate")
        if lane == "review":
            conn.execute("UPDATE tasks SET status='review' WHERE id=?", (bad,))
        if project_linked:
            conn.execute("UPDATE tasks SET project_id='linked-project' WHERE id=?", (bad,))
        good = kb.create_task(conn, title="independent", assignee="default")
        first = kbd.dispatch_once(conn, spawn_fn=spawn, failure_limit=1)
        changed = kb.get_task(conn, bad)
        assert changed is not None
        assert changed.workspace_kind == ("worktree" if project_linked else "scratch")
        assert changed.consecutive_failures == 0
        assert changed.status == ("blocked" if project_linked else lane)
        assert conn.execute("SELECT COUNT(*) FROM task_runs WHERE task_id=?", (bad,)).fetchone()[0] == 0
        assert "workspace" in (changed.last_failure_error or "").lower()
        assert any(t == good for t, _ in calls)
        assert all(t != bad for t, _ in calls)
        second = kbd.dispatch_once(conn, spawn_fn=spawn, failure_limit=1)
        final = kb.get_task(conn, bad)
        assert final is not None
        if project_linked:
            assert final.status == "blocked"
            assert all(t != bad for t, _ in calls)
        else:
            assert final.status == "running"
            assert final.workspace_path == str(kb.workspaces_root() / bad)
            assert [t for t, _ in calls].count(bad) == 1
        assert len(conn.execute("SELECT id FROM tasks WHERE id=?", (bad,)).fetchall()) == 1
        assert not first.auto_blocked and not second.auto_blocked


def test_unrelated_worktree_remains_spawnable(tmp_path, monkeypatch, all_assignees_spawnable):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    repo = tmp_path / "other-repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.invalid")
    (repo / "hello").write_text("hello")
    _git(repo, "add", "hello")
    _git(repo, "commit", "-m", "seed")
    monkeypatch.setattr(kbd, "project_root_str", lambda: str(tmp_path / "hermes-source"))
    kb.init_db()
    calls = []
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="other", assignee="default", workspace_kind="worktree",
                             workspace_path=str(repo))
        result = kbd.dispatch_once(conn, spawn_fn=lambda t, w: calls.append((t.id, w)) or 4242)
        assert kb.get_task(conn, tid).workspace_kind == "worktree"
        assert [t for t, _ in calls] == [tid]
        assert len(result.spawned) == 1
