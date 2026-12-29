"""One approval follows the later commits of its pull request, even after the first task finished."""

import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from gateway import github_approval_broker as broker_module
from gateway import github_approval_reconciler as reconciler_module
from gateway.github_approval_broker import ApprovalProposal, GitHubApprovalBroker
from gateway.github_approval_reconciler import ApprovalDecisionReconciler, LiveContract
from gateway.platforms.base import SendResult
from gateway.platforms.webhook import WebhookAdapter, _github_approval_question
from hermes_cli.kanban_db import kanban_db_path
from hermes_cli.kanban_db_connect import connect as connect_kanban

ITEM, DIGEST = "owner/repo#949", "d" * 64
HEADS = [f"{n:x}" * 40 for n in range(1, 10)]


class Telegram:
    def __init__(self):
        self.sent, self._clarify_state = [], {}

    def approval_destination_identity(self, clarify_id=None):
        return "telegram-bot:101"

    async def send_clarify(self, **kwargs):
        self.sent.append(kwargs)
        self._clarify_state[kwargs["clarify_id"]] = kwargs["session_key"]
        return SendResult(success=True, message_id=str(100 + len(self.sent)))


class World:
    def __init__(self, tmp_path):
        self.telegram = Telegram()
        self.broker = GitHubApprovalBroker(tmp_path / "broker.db", instance_id="gateway")
        self.kanban, self.ledger = tmp_path / "kanban.db", tmp_path / "approvals.jsonl"
        connect_kanban(self.kanban).close()

    def question(self, head, limits):
        return f"Approve?\nHead: {head}\nLimits: {limits}"

    async def ask(self, head, *, answer=0, limits="sem merge", digest=DIGEST):
        sent = await self.broker.request(
            ApprovalProposal(ITEM, head, digest), adapter=self.telegram, chat_id="42",
            question=self.question(head, limits), session_key=f"s:{head}", authorized_user_id="7")
        self.broker.resolve_callback(
            sent.clarify_id, answer, approver="telegram:7", user_id="7", chat_id="42", thread_id=None,
            message_id=str(100 + len(self.telegram.sent)), destination_id="telegram-bot:101")
        return self.project(head, digest=digest)

    def push(self, head, *, limits="sem merge", digest=DIGEST, descendant=True, carry=True):
        return self.broker.try_inherit_successor(
            ApprovalProposal(ITEM, head, digest), question=self.question(head, limits),
            session_key=f"s:{head}", chat_id="42", authorized_user_id="7",
            destination_id="telegram-bot:101", thread_id=None, kanban_path=self.kanban,
            ancestry_checker=lambda *_: descendant, carry_finished=carry)

    def project(self, head, *, digest=DIGEST):
        results = ApprovalDecisionReconciler(
            broker_path=self.broker.path, ledger_path=self.ledger, kanban_path=self.kanban,
            live_reader=lambda _item: LiveContract(ITEM, "open", head, digest, True),
            assignee="default").reconcile()
        return results[-1].task_id if results else None

    def sql(self, statement, *args):
        with sqlite3.connect(self.kanban) as db:
            return db.execute(statement, args).fetchall()

    def finish(self, task_id, status="done"):
        self.sql("UPDATE tasks SET status=? WHERE id=?", status, task_id)


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


@pytest.mark.asyncio
async def test_commits_after_a_finished_task_run_without_a_new_card(world):
    tasks = [await world.ask(HEADS[0])]
    for head in HEADS[1:4]:
        world.finish(tasks[-1])
        assert world.push(head).action == "inherited"
        tasks.append(world.project(head))

    assert len(set(tasks)) == 4 and len(world.telegram.sent) == 1
    status, body = world.sql("SELECT status,body FROM tasks WHERE id=?", tasks[-1])[0]
    assert status == "ready" and f"Approved head: `{HEADS[3]}`" in body
    assert "Every other limit still binds" in body
    last = json.loads(world.ledger.read_text().splitlines()[-1])
    assert last["status"] == "approved_terminal_successor_contract" and last["head_sha"] == HEADS[3]


@pytest.mark.asyncio
async def test_commit_during_a_live_task_reuses_it_and_the_next_one_opens_a_task(world):
    first = await world.ask(HEADS[0])
    assert world.push(HEADS[1]).action == "inherited"
    assert world.project(HEADS[1]) == first
    world.finish(first)
    assert world.push(HEADS[2]).action == "inherited"
    assert world.project(HEADS[2]) not in {None, first}


@pytest.mark.asyncio
async def test_task_that_finishes_before_projection_does_not_strand_the_commit(world):
    first = await world.ask(HEADS[0])
    world.push(HEADS[1])
    assert world.project(HEADS[1]) == first
    world.push(HEADS[2])
    world.finish(first)
    assert world.project(HEADS[2]) not in {None, first}


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"limits": "pode fazer merge"}, {"digest": "e" * 64}, {"descendant": False}, {"carry": False}])
async def test_changed_contract_rewritten_history_or_issue_asks_again(world, change):
    world.finish(await world.ask(HEADS[0]))
    assert world.push(HEADS[1], **change) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["archived", "triage"])
async def test_only_a_completed_task_carries_the_approval(world, status):
    world.finish(await world.ask(HEADS[0]), status)
    assert world.push(HEADS[1]) is None


@pytest.mark.asyncio
async def test_task_without_the_approval_identity_does_not_carry(world):
    first = await world.ask(HEADS[0])
    world.finish(first)
    world.sql("UPDATE tasks SET body='outra coisa' WHERE id=?", first)
    assert world.push(HEADS[1]) is None


@pytest.mark.asyncio
async def test_refusal_ends_the_carried_approval(world):
    world.finish(await world.ask(HEADS[0]))
    await world.ask(HEADS[1], answer=1)
    assert world.push(HEADS[2]) is None


@pytest.mark.asyncio
async def test_carried_tasks_are_capped(world, monkeypatch):
    monkeypatch.setattr(broker_module, "MAX_CARRIED_TASKS", 2)
    task = await world.ask(HEADS[0])
    for head in HEADS[1:3]:
        world.finish(task)
        assert world.push(head).action == "inherited"
        task = world.project(head)
    world.finish(task)
    assert world.push(HEADS[3]) is None
    assert len(world.sql("SELECT id FROM tasks")) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("kind, event, cards", [
    ("pull_request", "pull_request", 1), ("issue", "issue_comment", 2)])
async def test_webhook_carries_pull_requests_but_never_an_issue_head(tmp_path, monkeypatch, kind, event, cards):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr("gateway.platforms.webhook.web", SimpleNamespace(
        json_response=lambda body, status=200: SimpleNamespace(status=status, body=body)))
    monkeypatch.setattr("gateway.platforms.webhook._github_head_is_descendant", lambda *_: True)
    live = [HEADS[0]]
    monkeypatch.setattr(reconciler_module, "IntakeScriptLiveReader", lambda **_: lambda _item: LiveContract(
        ITEM, "open", live[0], DIGEST, True, kind=kind))
    world = World(tmp_path)
    world.kanban = kanban_db_path()
    connect_kanban(world.kanban).close()
    world.ledger = tmp_path / "github-intake" / "approvals.jsonl"
    monkeypatch.setattr(broker_module, "default_broker", lambda **_: world.broker)
    contract = {"scope": ["ESTE PR"], "limits": {"contract": "sem merge"}, "risk": "medio"}
    world.question = lambda head, _limits: _github_approval_question(
        contract, ApprovalProposal(ITEM, head, DIGEST))
    world.finish(await world.ask(HEADS[0]))

    live[0] = HEADS[1]
    adapter = object.__new__(WebhookAdapter)
    adapter.gateway_runner = MagicMock()
    adapter.gateway_runner._authorization_adapter.return_value = world.telegram
    result = await adapter._handle_github_approval_contract(
        {"deliver_extra": {"chat_id": "42"},
         "github_approval": {"schema": "hermes.github-intake.v2", "authorized_user_id": "7"}},
        {"schema": "hermes.github-intake.v2", "item_key": ITEM, "head_sha": HEADS[1], "digest": DIGEST,
         "contract_accepted": True, "binding_status": "pending", **contract},
        event, "route", None, "delivery-2")
    await world.broker.retry_pending(adapter=world.telegram)

    assert result.status == 202 and len(world.telegram.sent) == cards
    assert (result.body["action"] == "inherited") is (cards == 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("published, answered, cards, digest", [
    (True, True, 2, "e" * 64),    # new contract approved: the push carries it, no card
    (True, False, 3, "e" * 64),   # new contract still waiting: the card is for the new one
    (False, True, 3, DIGEST),     # new contract gone from GitHub: ask about the body again
])
async def test_push_does_not_revive_a_contract_replaced_in_a_comment(
        tmp_path, monkeypatch, published, answered, cards, digest):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr("gateway.platforms.webhook.web", SimpleNamespace(
        json_response=lambda body, status=200: SimpleNamespace(status=status, body=body)))
    monkeypatch.setattr("gateway.platforms.webhook._github_head_is_descendant", lambda *_: True)

    class Reader:
        def for_digest(self, _item, wanted):
            return LiveContract(ITEM, "open", HEADS[2], wanted if published else DIGEST, True)

    monkeypatch.setattr(reconciler_module, "IntakeScriptLiveReader", lambda **_: Reader())
    world = World(tmp_path)
    world.kanban = kanban_db_path()
    connect_kanban(world.kanban).close()
    world.ledger = tmp_path / "github-intake" / "approvals.jsonl"
    monkeypatch.setattr(broker_module, "default_broker", lambda **_: world.broker)
    body = {"scope": ["ESTE PR"], "limits": {"contract": "somente leitura"}, "risk": "medio"}
    comment = {**body, "limits": {"contract": "um commit"}}
    world.question = lambda head, limits: _github_approval_question(
        comment if limits == "novo" else body,
        ApprovalProposal(ITEM, head, "e" * 64 if limits == "novo" else DIGEST))
    world.finish(await world.ask(HEADS[0]))
    if answered:
        await world.ask(HEADS[1], limits="novo", digest="e" * 64)
    else:
        await world.broker.request(
            ApprovalProposal(ITEM, HEADS[1], "e" * 64), adapter=world.telegram, chat_id="42",
            question=world.question(HEADS[1], "novo"), session_key="s:new", authorized_user_id="7")

    adapter = object.__new__(WebhookAdapter)
    adapter.gateway_runner = MagicMock()
    adapter.gateway_runner._authorization_adapter.return_value = world.telegram
    result = await adapter._handle_github_approval_contract(
        {"deliver_extra": {"chat_id": "42"},
         "github_approval": {"schema": "hermes.github-intake.v2", "authorized_user_id": "7"}},
        {"schema": "hermes.github-intake.v2", "item_key": ITEM, "head_sha": HEADS[2], "digest": DIGEST,
         "contract_accepted": True, "binding_status": "pending", **body},
        "pull_request", "route", None, "delivery-3")
    await world.broker.retry_pending(adapter=world.telegram)

    assert result.status == 202 and len(world.telegram.sent) == cards
    assert world.broker.observe(ApprovalProposal(ITEM, HEADS[2], digest)) is not None
    if cards == 3:
        assert digest in world.telegram.sent[-1]["question"]
