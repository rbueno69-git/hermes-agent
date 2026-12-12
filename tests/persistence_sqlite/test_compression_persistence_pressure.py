"""Deterministic pressure coverage for compression and durable admission recovery.

Every store is disposable: this module only opens the ``HERMES_HOME`` supplied by
``tmp_path``.  A held ``BEGIN IMMEDIATE`` creates real SQLite writer contention;
a compression loop and concurrent admission writers then queue behind it.
"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import sqlite3
import threading
import time

from persistence import SessionId
from persistence.conversation.lineage import CompressionChild
from persistence.conversation.messages import NewMessage
from persistence.sqlite.authority._runtime_ends import begin_runtime_epoch
from persistence.sqlite.conversation._store.messages import (
    append_message,
    get_active_message_watermark,
)
from persistence.sqlite.workers._executions import register_worker_execution
from persistence_assembly import open_persistence, profile_scope, store_location
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_seed import seed_messages, seed_session, settle_claim


TURN_COUNT = 24
COMPRESSION_COUNT = 8


def test_accepted_turns_survive_compression_contention_and_interrupted_worker_recovery(
    tmp_path, monkeypatch
):
    home = tmp_path / "hermes-home"
    home.mkdir(mode=0o700)
    monkeypatch.setenv("HERMES_HOME", str(home))

    with open_persistence(profile_scope(home=home)) as store:
        seed_session(store, "compression-root", "test")
        seed_session(store, "turn-owner", "test")
        seed_messages(
            store,
            "compression-root",
            {"role": "user", "content": "seed user"},
            {"role": "assistant", "content": "seed assistant"},
        )
        holder = raw_holder(store)
        epoch = store.runtime.begin_epoch(instance_id="pressure-owner")
        db_path = store_location(store.scope)
        assert db_path is not None
        writers_started = threading.Barrier(TURN_COUNT + 2, timeout=10)
        accepted = []
        accepted_lock = threading.Lock()
        compression_tails = []

        def admit(index):
            writers_started.wait()
            row, created = store.admissions.admit(
                epoch=epoch,
                principal_id="pressure-user",
                session_id="turn-owner",
                request_id=f"turn-{index:02d}",
                payload={"text": f"accepted-{index:02d}"},
            )
            assert created
            with accepted_lock:
                accepted.append(row)

        def compress_repeatedly():
            writers_started.wait()
            current = "compression-root"
            for index in range(COMPRESSION_COUNT):
                lock_holder = f"compressor-{index}"
                assert store.coordination.try_acquire_compression_lock(
                    session_id=current, holder=lock_holder, ttl_seconds=30
                )
                watermark = get_active_message_watermark(holder, current)
                tail = f"accepted-compression-tail-{index}"
                append_message(holder, current, role="user", content=tail)
                compression_tails.append(tail)
                child = f"compression-child-{index}"
                store.lineage.publish_compression_child(
                    current,
                    CompressionChild(session_id=SessionId(child), source="test"),
                    [NewMessage.from_live({
                        "role": "assistant",
                        "content": f"compressed summary {index}",
                    })],
                    compression_lock_holder=lock_holder,
                    watermark=watermark,
                )
                current = child
            return current

        # Hold the only writer slot before releasing all real writers together.
        with closing(sqlite3.connect(db_path, timeout=0)) as blocker:
            blocker.execute("BEGIN IMMEDIATE")
            with ThreadPoolExecutor(max_workers=TURN_COUNT + 1) as pool:
                turns = [pool.submit(admit, index) for index in range(TURN_COUNT)]
                compression = pool.submit(compress_repeatedly)
                writers_started.wait()
                # Long enough that every path reaches SQLite, short enough to stay below
                # the production write patience.  Polling makes the injection deterministic.
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline:
                    if all(not future.done() for future in turns) and not compression.done():
                        break
                    time.sleep(0.005)
                assert all(not future.done() for future in turns)
                assert not compression.done()
                blocker.commit()
                for future in turns:
                    future.result(timeout=20)
                compression_tip = compression.result(timeout=20)

        assert len(accepted) == TURN_COUNT
        interrupted = set()
        # Drain the FIFO.  Every sixth claimed turn gets a registered managed worker,
        # then loses its owner epoch before settlement.  Recovery must expose it as
        # unknown and explicit resolution must retire both admission and worker.
        while True:
            claimed = store.admissions.claim(epoch=epoch, session_id="turn-owner")
            if claimed is None:
                break
            ordinal = int(claimed.request_id.rsplit("-", 1)[1])
            if ordinal % 6:
                settle_claim(store, claimed, result={"request_id": claimed.request_id})
                continue
            execution_id = "admission-worker:" + claimed.admission_id
            register_worker_execution(
                holder,
                epoch=epoch,
                execution_id=execution_id,
                session_id="turn-owner",
                generation=claimed.generation,
                kind="compute",
                adoption_secret="pressure-secret",
            )
            epoch = begin_runtime_epoch(holder, instance_id=f"recovery-{ordinal}")
            assert store.admissions.recover(epoch=epoch) == 1
            worker_status = holder._read_one(
                "SELECT status FROM worker_executions WHERE execution_id=?", (execution_id,)
            )[0]
            assert worker_status == "unknown"
            resolved = store.admissions.resolve_unknown(
                epoch=epoch,
                admission_id=claimed.admission_id,
                generation=claimed.generation,
            )
            assert resolved.status == "terminal"
            assert holder._read_one(
                "SELECT status FROM worker_executions WHERE execution_id=?", (execution_id,)
            )[0] == "terminal"
            interrupted.add(claimed.request_id)

        rows = holder._read_all(
            "SELECT request_id,status,outcome,json_extract(payload_json,'$.text') "
            "FROM session_admissions ORDER BY request_id"
        )
        assert len(rows) == TURN_COUNT
        assert [row[0] for row in rows] == [f"turn-{index:02d}" for index in range(TURN_COUNT)]
        assert all(row[1] == "terminal" for row in rows)
        assert [row[3] for row in rows] == [f"accepted-{index:02d}" for index in range(TURN_COUNT)]
        assert len(interrupted) == TURN_COUNT // 6

        assert compression_tip == f"compression-child-{COMPRESSION_COUNT - 1}"
        assert len(compression_tails) == COMPRESSION_COUNT
        for tail in compression_tails:
            assert holder._read_one(
                "SELECT COUNT(*) FROM messages WHERE content=?", (tail,)
            )[0] >= 1, tail
        assert holder._read_one(
            "SELECT COUNT(*) FROM sessions WHERE id LIKE 'compression-child-%'"
        )[0] == COMPRESSION_COUNT
