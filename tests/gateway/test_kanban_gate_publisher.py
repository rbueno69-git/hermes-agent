"""Gateway delivery contract for typed Kanban gates."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway import kanban_gate_publisher as publisher
from gateway.kanban_gate_publisher import publish_pending
from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_connect import connect
from hermes_cli.kanban_gate import Gate, GateStore
from plugins.platforms.telegram.adapter import TelegramAdapter


@pytest.fixture
def pending(tmp_path):
    path = tmp_path / "board.db"
    with connect(path) as db:
        task = kb.create_task(db, title="Gate #21", assignee="coder")
        kb.block_task(db, task, reason="waiting", kind="needs_input")
    store = GateStore(path, owner="gateway")
    g = Gate(task_id=task, question="Authorize workshop?", choices=("Approve", "Decline"),
             chat_id="42", user_id="7", destination_id="telegram-bot:9", executor="coder",
             expires_at=9999999999, scope="workshop:publish")
    store.submit(g)
    return store, g


class Adapter:
    def __init__(self, *, success=True, message_id="88", bound=True, raises=False,
                 definitely_not_sent=False):
        self.success, self.message_id, self.bound, self.raises = success, message_id, bound, raises
        self.definitely_not_sent = definitely_not_sent
        self.sent = []
        self.binding_message_id = message_id

    async def send_clarify(self, **kwargs):
        self.sent.append(kwargs)
        if self.raises:
            raise TimeoutError("unknown transport outcome")
        return type("Result", (), {"success": self.success, "message_id": self.message_id,
                                    "error": "rejected" if not self.success else None,
                                    "definitely_not_sent": self.definitely_not_sent})()

    def approval_callback_binding(self, clarify_id, session_key, message_id=None):
        return self.bound and message_id == self.binding_message_id

    def approval_destination_identity(self, clarify_id=None):
        return "telegram-bot:9"

    name = "telegram"

    def is_connected(self):
        return True

    def recover_approval_callback(self, *args):
        self.recovered = args


@pytest.mark.asyncio
async def test_gateway_card_receipt_and_duplicate_tick(pending):
    store, g = pending
    adapter = Adapter()
    assert await publish_pending(store, adapter) == ["active"]
    assert len(adapter.sent) == 1
    assert adapter.sent[0]["choices"] == list(g.choices)
    assert adapter.sent[0]["clarify_id"].startswith("kg-")
    assert await publish_pending(store, adapter) == []
    assert store.get(g.key())["message_id"] == "88"


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter,state", [(Adapter(success=False, definitely_not_sent=True), "pending"),
                                           (Adapter(success=False), "unknown"),
                                           (Adapter(raises=True), "unknown"),
                                           (Adapter(bound=False), "unknown")])
async def test_gateway_failed_or_ambiguous_delivery(pending, adapter, state):
    store, g = pending
    assert await publish_pending(store, adapter) == [state]
    assert store.get(g.key())["state"] == state
    if state == "unknown":
        with connect(store.path) as db:
            assert any("delivery_unknown" in row[0] for row in db.execute(
                "SELECT body FROM task_comments WHERE task_id=?", (g.task_id,)))


@pytest.mark.asyncio
async def test_receipt_must_match_callback_message_id(pending):
    store, g = pending
    adapter = Adapter(message_id="88")
    assert await publish_pending(store, adapter) == ["active"]
    assert store.get(g.key())["callback_bound"] == 1


@pytest.mark.asyncio
async def test_wrong_callback_message_id_stays_unknown(pending):
    store, g = pending
    adapter = Adapter(message_id="88")
    adapter.binding_message_id = "87"
    assert await publish_pending(store, adapter) == ["unknown"]
    assert store.get(g.key())["callback_bound"] == 0


@pytest.mark.asyncio
async def test_callback_reopens_board_and_claims_single_executor(pending, monkeypatch):
    store, g = pending
    monkeypatch.setattr(publisher, "gate_boards", lambda: [("default", store.path)])
    await publish_pending(store, Adapter())
    callback = "kg-" + g.key()[:24]
    resolve = publisher.resolve_telegram_callback
    args = dict(user_id="7", chat_id="42", message_id="88", destination_id="telegram-bot:9")
    assert resolve(callback, 0, **{**args, "message_id": "wrong"}) is None
    task = resolve(callback, 0, **args)
    assert task is not None
    assert resolve(callback, 0, **args) == task
    assert resolve(callback, 1, **args) is None
    with connect(store.path) as db:
        assert kb.get_task(db, task).status in {"ready", "running"}
        assert db.execute("SELECT count(*) FROM tasks WHERE idempotency_key=?",
                          ("kanban-gate:" + g.key(),)).fetchone()[0] == 1


@pytest.mark.asyncio
async def test_incident_loop_callback_admits_only_canonical_executor(pending, monkeypatch):
    store, original = pending
    g = Gate(**{**original.__dict__, "scope": "incident-loop:resume"})
    store.submit(g)
    monkeypatch.setattr(publisher, "gate_boards", lambda: [("default", store.path)])
    assert await publish_pending(store, Adapter()) == ["active", "active"]
    callback = "kg-" + g.key()[:24]
    args = dict(user_id=g.user_id, chat_id=g.chat_id, message_id="88",
                destination_id=g.destination_id)
    with connect(store.path) as db:
        before = db.execute("SELECT count(*) FROM tasks").fetchone()[0]
    assert publisher.resolve_telegram_callback(callback, 0, **args) == g.task_id
    assert publisher.resolve_telegram_callback(callback, 0, **args) == g.task_id
    with connect(store.path) as db:
        assert db.execute("SELECT count(*) FROM tasks").fetchone()[0] == before
        claimed = kb.claim_task(db, g.task_id, claimer="first", expect_assignee=g.executor)
        assert claimed is not None and claimed.id == g.task_id
        assert kb.claim_task(db, g.task_id, claimer="second", expect_assignee=g.executor) is None


@pytest.mark.asyncio
async def test_restart_recovers_interrupted_send_as_operator_pending(pending):
    store, g = pending
    assert store.claim(g.key(), now=1000)
    assert store.recover_sending(now=1031) == 1
    assert store.get(g.key())["state"] == "unknown"
    assert await publish_pending(GateStore(store.path, owner="restart"), Adapter()) == []


@pytest.mark.asyncio
async def test_foreground_tick_without_subscription_publishes_and_recovers(pending, monkeypatch):
    store, g = pending
    monkeypatch.setattr(publisher, "gate_boards", lambda: [("default", store.path)])
    adapter = Adapter()

    class Runner:
        adapters = {"telegram": adapter}
        def _profile_adapters_map(self):
            return {}

    await publisher.publish_gate_tick(Runner())
    assert len(adapter.sent) == 1
    assert store.get(g.key())["state"] == "active"
    restarted = Adapter()
    runner = Runner()
    runner.adapters = {"telegram": restarted}
    await publisher.publish_gate_tick(runner)
    assert len(restarted.sent) == 0
    assert restarted.recovered[0] == "kg-" + g.key()[:24]


@pytest.mark.asyncio
async def test_foreground_tick_accepts_real_adapter_property_contract(pending, monkeypatch):
    store, g = pending
    monkeypatch.setattr(publisher, "gate_boards", lambda: [("default", store.path)])

    class RealShapeAdapter(Adapter):
        name = "Telegram"
        is_connected = True

    adapter = RealShapeAdapter()
    await publisher.publish_gate_tick(SimpleNamespace(adapters={"telegram": adapter}))
    assert len(adapter.sent) == 1
    assert store.get(g.key())["state"] == "active"


@pytest.mark.asyncio
async def test_foreground_tick_records_unrouted_preexisting_block(tmp_path, monkeypatch):
    path = tmp_path / 'board.db'
    with connect(path) as db:
        task = kb.create_task(db, title='preexisting gate', assignee='coder')
        kb.block_task(db, task, reason='free text not authority', kind='needs_input')
    monkeypatch.setattr(publisher, 'gate_boards', lambda: [('default', path)])
    await publisher.publish_gate_tick(SimpleNamespace(adapters={}))
    await publisher.publish_gate_tick(SimpleNamespace(adapters={}))
    with connect(path) as db:
        assert db.execute('SELECT state FROM kanban_gate_reconciliation WHERE task_id=?',
                          (task,)).fetchone()[0] == 'missing_source_and_route'
        assert db.execute("SELECT COUNT(*) FROM task_comments WHERE task_id=? AND author='kanban-gate-reconciliation'",
                          (task,)).fetchone()[0] == 1
        assert db.execute('SELECT COUNT(*) FROM kanban_gate_outbox').fetchone()[0] == 0


@pytest.mark.asyncio
async def test_native_gate_never_falls_back_to_another_topic(monkeypatch):
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=RuntimeError("topic not found")))
    adapter = object.__new__(TelegramAdapter)
    adapter._bot = bot
    monkeypatch.setattr(adapter, "_is_bad_request_error", lambda err: True)
    monkeypatch.setattr(adapter, "_is_thread_not_found_error", lambda err: True)
    with pytest.raises(RuntimeError, match="topic not found"):
        await adapter._send_message_with_thread_fallback(
            strict_thread=True, chat_id="42", message_thread_id=17, text="Approve?")
    bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_native_telegram_callback_projects_to_durable_gate_not_github(monkeypatch):
    from hermes_cli import config
    from plugins.platforms.telegram import adapter as telegram

    monkeypatch.setattr(config, "load_config", lambda: {"kanban": {"native_gates_enabled": True}})
    projected = []
    monkeypatch.setattr(publisher, "resolve_telegram_callback", lambda *a, **kw: projected.append((a, kw)) or "t_1234abcd")
    reply = AsyncMock()
    monkeypatch.setattr(telegram, "answer_callback", reply)
    adapter = object.__new__(TelegramAdapter)
    adapter._callback_authorized = AsyncMock(return_value=True)
    adapter.approval_destination_identity = lambda _clarify_id: "telegram-bot:9"
    query = SimpleNamespace(from_user=SimpleNamespace(id=7), message=SimpleNamespace(message_id=88))

    await adapter._handle_clarify_callback(query, "cl:kg-" + "a" * 24 + ":0",
                                           {"chat_id": "42", "thread_id": 3})

    assert projected == [(("kg-" + "a" * 24, 0), {
        "user_id": "7", "chat_id": "42", "thread_id": "3", "message_id": "88",
        "destination_id": "telegram-bot:9",
    })]
    reply.assert_awaited_once_with(query, "Continuation t_1234abcd")
