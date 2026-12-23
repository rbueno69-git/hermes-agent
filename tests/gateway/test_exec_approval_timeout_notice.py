"""When a messaging-platform approval prompt times out, the chat must say so.

``_await_gateway_decision`` fires ``entry.settle("timeout")`` when nobody answers within
``approvals.timeout``; only the TUI server registered a settle hook, so on Telegram / Slack /
WhatsApp the card kept live buttons and the user never learned the command did NOT run.
These tests drive the real ``TurnRunner._approval_notify_sync`` with a fake adapter.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, List

import pytest

import gateway.run as gateway_run
from gateway.platforms.base import SendResult
from tools import approval as _approval
from tools.approval_gateway_wait import _ApprovalEntry

SESSION = "agent:main:telegram:dm:1"
APPROVAL = {"command": "rm -rf /tmp/x", "description": "recursive delete", "pattern_key": "k"}


class _ButtonAdapter:
    """Renders native buttons and remembers the posted card id; records edits and sends."""

    typed_command_prefix = "/"
    supports_exec_approval_reminders = True

    def __init__(self, *, editable: bool = True) -> None:
        self.sends: list[str] = []
        self.edits: list[tuple] = []
        self.edit_options: list[dict] = []
        self.card_metadata: list[Any] = []
        self.card_request_ids: list[Any] = []
        self.send_metadata: list[Any] = []
        self._editable = editable

    def max_message_length_for_chat(self, chat_id: str) -> int:
        return 4096

    def message_len_fn_for_chat(self, chat_id: str):
        return len

    def pause_typing_for_chat(self, chat_id: str) -> None:
        return None

    async def send_exec_approval(self, *a: Any, **k: Any) -> SendResult:
        self.card_metadata.append(k.get("metadata"))
        self.card_request_ids.append(k.get("request_id"))
        return SendResult(success=True, message_id=f"card-{len(self.card_request_ids)}")

    async def send(self, chat_id: str, message: str, **k: Any) -> SendResult:
        self.sends.append(message)
        self.send_metadata.append(k.get("metadata"))
        return SendResult(success=True, message_id="m2")

    async def edit_message(self, chat_id: str, message_id: str, content: str, **k: Any) -> SendResult:
        self.edits.append((message_id, content))
        self.edit_options.append(k)
        return SendResult(success=self._editable, error=None if self._editable else "cannot edit")


class _PlainAdapter(_ButtonAdapter):
    """No native buttons (``send_exec_approval is None`` per-class): plain-text fallback."""

    send_exec_approval = None


def _runner(adapter):
    from gateway.run_turn_runner import TurnRunner

    runner = object.__new__(TurnRunner)
    runner._ctx = SimpleNamespace(
        _status_adapter=adapter, _status_chat_id="C1", _status_thread_metadata={"thread_id": "t1"},
        session_key=SESSION, source=SimpleNamespace(chat_id="C1", platform="telegram", session_key=SESSION),
    )

    class _Fut:
        def __init__(self, result): self._r = result
        def result(self, timeout=None): return self._r

    runner._schedule = lambda coro, _label: _Fut(asyncio.run(coro))
    runner._close_native_stream_boundary = lambda _why: None
    return runner


def test_ack_without_callback_reminds_with_native_buttons_and_same_request(pending_entry):
    adapter = _ButtonAdapter()
    runner = _runner(adapter)
    timer = []
    runner._ctx._loop_for_step = SimpleNamespace(
        call_soon_threadsafe=lambda fn: fn(),
        call_later=lambda delay, fn: timer.append((delay, fn)) or SimpleNamespace(cancel=lambda: None),
    )
    runner._approval_notify_sync(dict(pending_entry.data, timeout_s=300))
    assert len(timer) == 1 and timer[0][0] == 150
    timer[0][1]()
    assert adapter.card_request_ids == [pending_entry.data["request_id"]] * 2
    assert adapter.card_metadata == [{"thread_id": "t1"}] * 2
    pending_entry.settle("timeout")
    assert [mid for mid, _ in adapter.edits] == ["card-1", "card-2"]
    assert all("NOT run" in text for _, text in adapter.edits)
    assert adapter.edit_options == [{"finalize": True}] * 2


def test_callback_before_reminder_cancels_pending_prompt(pending_entry):
    adapter = _ButtonAdapter()
    runner = _runner(adapter)
    timer = []
    runner._ctx._loop_for_step = SimpleNamespace(
        call_soon_threadsafe=lambda fn: fn(),
        call_later=lambda delay, fn: timer.append(fn) or SimpleNamespace(cancel=lambda: None),
    )
    runner._approval_notify_sync(dict(pending_entry.data, timeout_s=300))
    pending_entry.settle("answered")
    timer[0]()  # a callback already queued on the loop must not create another card
    assert len(adapter.card_request_ids) == 1


def test_callback_after_reminder_retires_both_cards(pending_entry):
    adapter = _ButtonAdapter()
    runner = _runner(adapter)
    timer = []
    runner._ctx._loop_for_step = SimpleNamespace(
        call_soon_threadsafe=lambda fn: fn(),
        call_later=lambda delay, fn: timer.append(fn) or SimpleNamespace(cancel=lambda: None),
    )
    runner._approval_notify_sync(dict(pending_entry.data, timeout_s=300))
    timer[0]()
    pending_entry.settle("answered")
    assert len(adapter.edits) == 2
    assert all("resolved" in text.lower() for _, text in adapter.edits)


def test_failed_reminder_preserves_original_until_timeout(pending_entry):
    class FailedReminder(_ButtonAdapter):
        async def send_exec_approval(self, *a, **k):
            if self.card_request_ids:
                raise RuntimeError("offline")
            return await super().send_exec_approval(*a, **k)

    adapter = FailedReminder()
    runner = _runner(adapter)
    timer = []
    runner._ctx._loop_for_step = SimpleNamespace(
        call_soon_threadsafe=lambda fn: fn(),
        call_later=lambda delay, fn: timer.append(fn) or SimpleNamespace(cancel=lambda: None),
    )
    runner._approval_notify_sync(dict(pending_entry.data, timeout_s=300))
    timer[0]()
    assert adapter.card_request_ids == [pending_entry.data["request_id"]]
    pending_entry.settle("timeout")
    assert [mid for mid, _ in adapter.edits] == ["card-1"]


@pytest.fixture
def pending_entry(monkeypatch):
    """A queued approval entry exactly as ``_await_gateway_decision`` registers it."""
    monkeypatch.setattr("gateway.platforms.base_exec_approval.approval_timeout_seconds", lambda: 300)
    entry = _ApprovalEntry(dict(APPROVAL))
    with _approval._lock:
        _approval._gateway_queues[SESSION] = [entry]
    yield entry
    with _approval._lock:
        _approval._gateway_queues.pop(SESSION, None)


@pytest.mark.parametrize("warning_notifications", [True, False])
def test_timeout_edits_the_card_to_say_the_command_did_not_run(pending_entry, tmp_path, monkeypatch, warning_notifications):
    (tmp_path / "config.yaml").write_text(f"display: {{suppress_warning_notifications: {str(not warning_notifications).lower()}}}")
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    adapter = _ButtonAdapter()
    _runner(adapter)._approval_notify_sync(dict(pending_entry.data))  # what notify_cb receives

    assert pending_entry.settle is not None, "settle hook must be registered for the request_id"
    pending_entry.settle("timeout")

    assert len(adapter.edits) == 1
    message_id, content = adapter.edits[0]
    assert message_id == "card-1"
    assert "NOT run" in content and "5 minutes" in content
    assert adapter.sends == [], "an editable card needs no extra message"
    # ``notify`` is A2A's turn-final marker; an approval card must not carry it (#132516).
    assert adapter.card_metadata == [{"thread_id": "t1"}]  # no notify: A2A's turn-final marker


def test_prompt_carries_request_identity(pending_entry):
    adapter = _ButtonAdapter()
    data = dict(pending_entry.data, timeout_s=3600)
    _runner(adapter)._approval_notify_sync(data)

    assert adapter.card_request_ids == [pending_entry.data["request_id"]]
    # Platform metadata stays the thread routing only: the relay forwards it verbatim.
    assert adapter.card_metadata == [{"thread_id": "t1"}]


@pytest.mark.parametrize("text_fallback", [False, True])
def test_timeout_falls_back_to_a_new_message_when_the_card_cannot_be_edited(pending_entry, text_fallback):
    adapter = _PlainAdapter() if text_fallback else _ButtonAdapter(editable=False)
    _runner(adapter)._approval_notify_sync(dict(pending_entry.data))  # what notify_cb receives
    if text_fallback:
        # The plain-text prompt is an interim approval prompt (Telegram pushes it, WeCom routes it
        # via the control lane), never ``notify``: A2A resolves the caller's task on that marker.
        assert adapter.send_metadata == [{"thread_id": "t1", "is_approval_prompt": True, "_interim_send": True}]

    pending_entry.settle("timeout")

    assert len(adapter.sends) == 1 + text_fallback
    assert "NOT run" in adapter.sends[-1]


@pytest.mark.parametrize("reason", ["resolved", "interrupted", "notify_failed"])
def test_other_settle_reasons_retire_button_without_claiming_timeout(pending_entry, reason):
    adapter = _ButtonAdapter()
    _runner(adapter)._approval_notify_sync(dict(pending_entry.data))

    pending_entry.settle(reason)

    assert [mid for mid, _ in adapter.edits] == ["card-1"]
    assert "cannot authorize" in adapter.edits[0][1]
    assert adapter.sends == []


def test_reminder_uses_pending_request_and_never_arms_after_resolution(pending_entry):
    adapter = _ButtonAdapter()
    runner = _runner(adapter)
    timer = []
    runner._ctx._loop_for_step = SimpleNamespace(
        call_soon_threadsafe=lambda fn: fn(),
        call_later=lambda delay, fn: timer.append(fn) or SimpleNamespace(cancel=lambda: None),
    )
    runner._approval_notify_sync(dict(pending_entry.data, timeout_s=300))
    pending_entry.result = "once"  # callback commits under the approval lock before wait settles
    timer[0]()
    assert adapter.card_request_ids == [pending_entry.data["request_id"]]


def test_reminder_ack_racing_resolution_retires_late_card(pending_entry):
    adapter = _ButtonAdapter()
    runner = _runner(adapter)
    timer = []
    runner._ctx._loop_for_step = SimpleNamespace(
        call_soon_threadsafe=lambda fn: fn(),
        call_later=lambda delay, fn: timer.append(fn) or SimpleNamespace(cancel=lambda: None),
    )
    original = adapter.send_exec_approval

    async def resolve_during_send(*args, **kwargs):
        result = await original(*args, **kwargs)
        if len(adapter.card_request_ids) == 2:
            pending_entry.result = "once"  # callback commits while Telegram ACK is in flight
        return result

    adapter.send_exec_approval = resolve_during_send
    runner._approval_notify_sync(dict(pending_entry.data, timeout_s=300))
    timer[0]()
    pending_entry.settle("resolved")
    assert adapter.card_request_ids == [pending_entry.data["request_id"]] * 2
    assert [mid for mid, _ in adapter.edits] == ["card-2", "card-1"]
