"""Oversized native GitHub approvals must show complete authority before buttons."""
import hashlib
import html
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.config import PlatformConfig
from gateway.github_approval_broker import ApprovalProposal, GitHubApprovalBroker
from gateway.platforms.base import utf16_len
from gateway.platforms.webhook import _github_approval_question
from plugins.platforms.telegram.adapter import TelegramAdapter


def _telegram(*, fail_at=None):
    adapter = TelegramAdapter(PlatformConfig(enabled=True, token="test-token", extra={}))
    calls = []

    async def send_message(**kwargs):
        calls.append(kwargs)
        if fail_at == len(calls):
            raise RuntimeError("delivery refused")
        return SimpleNamespace(message_id=len(calls), chat_id=42, message_thread_id=None)

    adapter._bot = SimpleNamespace(id=501, send_message=send_message)
    return adapter, calls


def _question(number, long_text):
    proposal = ApprovalProposal(f"owner/repo#{number}", "a" * 40, "b" * 64)
    payload = {"risk": "high", "scope": ["verify only", "no merge"],
               "limits": {"negative": long_text}}
    return proposal, _github_approval_question(payload, proposal), payload


@pytest.mark.parametrize("number", [649, 650])
@pytest.mark.asyncio
async def test_long_authority_is_complete_and_bound_to_native_button(tmp_path, number):
    negative = ("⛔ <never> & no deploy " * 220) + " NEVER_DELETE_PRODUCTION"
    proposal, question, payload = _question(number, negative)
    adapter, calls = _telegram()
    broker = GitHubApprovalBroker(tmp_path / "approvals.db", instance_id="sender")
    outcome = await broker.request(proposal, adapter=adapter, chat_id="42", question=question,
                                   session_key="webhook:1", authorized_user_id="7", thread_id="9")
    assert outcome.action == "sent" and len(calls) > 2
    assert all(utf16_len(call["text"]) <= 4096 for call in calls)
    assert all("reply_markup" not in call for call in calls[:-1])
    assert calls[-1]["reply_markup"] is not None
    assert all(call.get("message_thread_id") == 9 for call in calls)
    parts = []
    for index, call in enumerate(calls[:-1], 1):
        text = html.unescape(call["text"])
        prefix = f"GitHub authority {hashlib.sha256(question.encode()).hexdigest()[:16]} ({index}/{len(calls)-1})\n"
        assert text.startswith(prefix)
        parts.append(text[len(prefix):])
    assert "".join(parts) == question
    assert json.dumps(payload["limits"], sort_keys=True, separators=(",", ":"), ensure_ascii=False) in question
    assert "NEVER_DELETE_PRODUCTION" in "".join(parts)
    assert hashlib.sha256(question.encode()).hexdigest() in html.unescape(calls[-1]["text"])
    assert outcome.message_id == str(len(calls))
    assert broker.observe(proposal)["question"] == question


@pytest.mark.asyncio
async def test_part_failure_never_publishes_buttons_and_remains_retryable(tmp_path):
    proposal, question, _ = _question(649, "limit " * 1500)
    adapter, calls = _telegram(fail_at=2)
    broker = GitHubApprovalBroker(tmp_path / "approvals.db", instance_id="sender")
    outcome = await broker.request(proposal, adapter=adapter, chat_id="42", question=question,
                                   session_key="webhook:1", authorized_user_id="7")
    assert outcome.action == "pending_retry"
    assert len(calls) == 2 and all("reply_markup" not in call for call in calls)
    assert broker.observe(proposal)["state"] == "pending_notification"


@pytest.mark.asyncio
async def test_compact_card_failure_is_not_answerable(tmp_path):
    proposal, question, _ = _question(650, "limit " * 1000)
    adapter, calls = _telegram()
    adapter._bot.send_message = _fail_card = AsyncMock(side_effect=lambda **kw:
        (_ for _ in ()).throw(RuntimeError("card refused")) if "reply_markup" in kw
        else SimpleNamespace(message_id=len(calls) + 1, chat_id=42, message_thread_id=None))
    broker = GitHubApprovalBroker(tmp_path / "approvals.db", instance_id="sender")
    outcome = await broker.request(proposal, adapter=adapter, chat_id="42", question=question,
                                   session_key="webhook:1", authorized_user_id="7")
    assert outcome.action == "pending_retry"
    assert broker.observe(proposal)["state"] == "pending_notification"
    assert not adapter._approval_clarify_state


@pytest.mark.asyncio
async def test_unrepresentably_large_authority_fails_closed_before_send(tmp_path):
    _, question, _ = _question(649, "x" * 300000)
    adapter, calls = _telegram()
    result = await adapter.send_clarify("42", question, ["Approve", "Do not approve"],
                                        "cid", "session", {"is_approval_prompt": True})
    assert not result.success and not calls and not adapter._approval_clarify_state
