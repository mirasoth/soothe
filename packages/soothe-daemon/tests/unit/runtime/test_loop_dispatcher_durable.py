"""Durable loop-input queue tests for LoopInputDispatcher (IG-807)."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from pathlib import Path

import pytest

from soothe_daemon.persistence.loop_input_store import (
    LoopInputStore,
    serialize_durable_payload,
)
from soothe_daemon.runtime.loop_dispatcher import LoopInputDispatcher, LoopInputMessage


class _FakeDaemon:
    """Minimal daemon stand-in recording processed loop-input messages."""

    def __init__(self, gate: asyncio.Event | None = None) -> None:
        self._config = None
        self._running = True
        self.processed: list[tuple[str, LoopInputMessage]] = []
        self._gate = gate

    async def _process_loop_input_message(self, loop_id: str, msg: LoopInputMessage) -> None:
        self.processed.append((loop_id, msg))
        if self._gate is not None:
            await self._gate.wait()


@pytest.fixture
async def store(tmp_path: Path) -> LoopInputStore:
    s = LoopInputStore(db_path=str(tmp_path / "loop_runtime.db"))
    yield s
    await s.close()


def test_struct_json_struct_roundtrip_with_durable_id() -> None:
    """A struct survives JSON (durable row) and back with its durable id."""
    original = LoopInputMessage(
        text="do the thing",
        client_id="c1",
        model="gpt-x",
        attachments=[{"mime_type": "image/png", "data": "AA=="}],
        autopilot_rail_id="feature-dev",
        cron_job_id="job-1",
        _auto_enqueued_exec=True,
        _follow_on_id="fol_1",
    )
    payload_json = serialize_durable_payload(original)
    assert payload_json is not None
    row = json.loads(payload_json)
    assert row["type"] == "input"
    assert row["text"] == "do the thing"
    assert row["cron_job_id"] == "job-1"
    assert row["_auto_enqueued_exec"] is True
    assert "__durable_id" not in row

    # Recovery stamps the explicit durable-id marker at the store boundary.
    row["__durable_id"] = "durable-1"
    recovered = LoopInputMessage.from_wire_dict(row)
    assert recovered == dataclasses.replace(original, durable_id="durable-1")
    assert recovered.to_wire_dict()["__durable_id"] == "durable-1"
    assert serialize_durable_payload(recovered) == payload_json


@pytest.mark.asyncio
async def test_worker_pickup_deletes_durable_row(store: LoopInputStore) -> None:
    daemon = _FakeDaemon()
    dispatcher = LoopInputDispatcher(daemon, max_queue_size=0)
    dispatcher._store = store

    await dispatcher.enqueue("loop-a", LoopInputMessage(text="hello"))
    for _ in range(100):
        if daemon.processed:
            break
        await asyncio.sleep(0.01)

    assert daemon.processed[0][1].text == "hello"
    assert await store.pending_rows("loop-a") == []

    await dispatcher.shutdown()


@pytest.mark.asyncio
async def test_shutdown_keeps_unpicked_row_and_recovery_reenqueues(store: LoopInputStore) -> None:
    gate = asyncio.Event()
    daemon = _FakeDaemon(gate=gate)
    dispatcher = LoopInputDispatcher(daemon, max_queue_size=0)
    dispatcher._store = store

    await dispatcher.enqueue("loop-a", LoopInputMessage(text="first"))
    for _ in range(100):
        if daemon.processed:
            break
        await asyncio.sleep(0.01)
    await dispatcher.enqueue("loop-a", LoopInputMessage(text="second"))

    # Graceful stop while the first message is mid-processing: the second
    # message never reached a worker and must survive on disk.
    await dispatcher.shutdown()
    gate.set()

    rows = await store.pending_rows("loop-a")
    assert len(rows) == 1
    assert '"second"' in rows[0]["payload"]

    restarted = _FakeDaemon()
    dispatcher2 = LoopInputDispatcher(restarted, max_queue_size=0)
    dispatcher2._store = store
    recovered = await dispatcher2.recover_pending_inputs()
    assert recovered == 1
    for _ in range(100):
        if restarted.processed:
            break
        await asyncio.sleep(0.01)
    assert restarted.processed[0][1].text == "second"
    # The recovered message carries its durable id until a worker picks it up.
    assert restarted.processed[0][1].durable_id == rows[0]["id"]
    assert await store.pending_rows("loop-a") == []

    await dispatcher2.shutdown()


@pytest.mark.asyncio
async def test_cleanup_loop_deletes_durable_rows(store: LoopInputStore) -> None:
    daemon = _FakeDaemon()
    dispatcher = LoopInputDispatcher(daemon, max_queue_size=0)
    dispatcher._store = store

    await dispatcher.enqueue("loop-a", LoopInputMessage(text="x"))
    await dispatcher.cleanup_loop("loop-a")

    assert await store.pending_rows("loop-a") == []
    await dispatcher.shutdown()


@pytest.mark.asyncio
async def test_voided_park_is_not_replayed_on_restart(store: LoopInputStore) -> None:
    """INV-3: a superseded `follow_on_park` durable row must not re-surface
    after a daemon restart (the 6f79-shaped regression)."""
    daemon = _FakeDaemon()
    dispatcher = LoopInputDispatcher(daemon, max_queue_size=0)
    dispatcher._store = store

    # Park is enqueued but not yet picked up by a worker (restart window).
    await dispatcher.enqueue(
        "loop-a",
        LoopInputMessage(type="follow_on_park", follow_on={"follow_on_id": "fol_1"}),
    )
    await dispatcher.shutdown()

    assert len(await store.pending_rows("loop-a")) == 1

    # The organic-input void clears the durable row before restart recovery.
    void_dispatcher = LoopInputDispatcher(_FakeDaemon(), max_queue_size=0)
    void_dispatcher._store = store
    assert await void_dispatcher.delete_parked_follow_on("loop-a") == 1

    restarted = _FakeDaemon()
    dispatcher2 = LoopInputDispatcher(restarted, max_queue_size=0)
    dispatcher2._store = store
    assert await dispatcher2.recover_pending_inputs() == 0
    assert restarted.processed == []
    assert await store.pending_rows("loop-a") == []

    await dispatcher2.shutdown()


@pytest.mark.asyncio
async def test_park_row_survives_worker_pickup(store: LoopInputStore) -> None:
    """RFC-LOOP-031 D6: a `follow_on_park` row is sticky state, not one-shot
    work — it must outlive pickup so a restart between park and confirm
    rebuilds the registry."""
    daemon = _FakeDaemon()
    dispatcher = LoopInputDispatcher(daemon, max_queue_size=0)
    dispatcher._store = store

    await dispatcher.enqueue(
        "loop-a",
        LoopInputMessage(type="follow_on_park", follow_on={"follow_on_id": "fol_1"}),
    )
    for _ in range(100):
        if daemon.processed:
            break
        await asyncio.sleep(0.01)

    assert daemon.processed[0][1].type == "follow_on_park"
    assert len(await store.pending_rows("loop-a")) == 1

    await dispatcher.shutdown()


@pytest.mark.asyncio
async def test_consumed_park_row_is_deleted_by_id(store: LoopInputStore) -> None:
    """Confirm / dismiss consumes exactly one handoff's rows."""
    daemon = _FakeDaemon()
    dispatcher = LoopInputDispatcher(daemon, max_queue_size=0)
    dispatcher._store = store

    await dispatcher.enqueue(
        "loop-a",
        LoopInputMessage(type="follow_on_park", follow_on={"follow_on_id": "fol_1"}),
    )
    await dispatcher.enqueue(
        "loop-a",
        LoopInputMessage(type="follow_on_park", follow_on={"follow_on_id": "fol_2"}),
    )
    await dispatcher.shutdown()

    assert await dispatcher.delete_parked_follow_on_by_id("loop-a", "fol_1") == 1
    rows = await store.pending_rows("loop-a")
    assert len(rows) == 1
    assert '"fol_2"' in rows[0]["payload"]


@pytest.mark.asyncio
async def test_replacement_park_deletes_other_rows(store: LoopInputStore) -> None:
    """D9: a new park voids every other handoff's rows for the loop."""
    daemon = _FakeDaemon()
    dispatcher = LoopInputDispatcher(daemon, max_queue_size=0)
    dispatcher._store = store

    await dispatcher.enqueue(
        "loop-a",
        LoopInputMessage(type="follow_on_park", follow_on={"follow_on_id": "fol_old"}),
    )
    await dispatcher.enqueue(
        "loop-a",
        LoopInputMessage(type="follow_on_park", follow_on={"follow_on_id": "fol_new"}),
    )
    await dispatcher.shutdown()

    assert await dispatcher.delete_other_parked_follow_on("loop-a", "fol_new") == 1
    rows = await store.pending_rows("loop-a")
    assert len(rows) == 1
    assert '"fol_new"' in rows[0]["payload"]


@pytest.mark.asyncio
async def test_worker_survives_processing_exception(store: LoopInputStore) -> None:
    class _ExplodingDaemon(_FakeDaemon):
        async def _process_loop_input_message(self, loop_id: str, msg: LoopInputMessage) -> None:
            raise RuntimeError("boom")

    dispatcher = LoopInputDispatcher(_ExplodingDaemon(), max_queue_size=0)
    dispatcher._store = store

    await dispatcher.enqueue("loop-a", LoopInputMessage(text="x"))
    for _ in range(100):
        if await store.pending_rows("loop-a") == []:
            break
        await asyncio.sleep(0.01)

    # The durable row is gone even though processing raised — no poison retry.
    assert await store.pending_rows("loop-a") == []
    await dispatcher.shutdown()


@pytest.mark.asyncio
async def test_memory_only_fallback_when_store_unavailable() -> None:
    daemon = _FakeDaemon()
    dispatcher = LoopInputDispatcher(daemon, max_queue_size=0)

    await dispatcher.enqueue("loop-a", LoopInputMessage(text="x"))
    for _ in range(100):
        if daemon.processed:
            break
        await asyncio.sleep(0.01)

    assert daemon.processed[0][1].text == "x"
    await dispatcher.shutdown()
