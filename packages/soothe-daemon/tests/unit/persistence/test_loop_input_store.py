"""Unit tests for the durable loop-input store (IG-807)."""

from __future__ import annotations

from pathlib import Path

import pytest

from soothe_daemon.persistence.loop_input_store import (
    LoopInputStore,
    serialize_durable_payload,
)
from soothe_daemon.runtime.loop_dispatcher import LoopInputMessage


@pytest.fixture
async def store(tmp_path: Path) -> LoopInputStore:
    s = LoopInputStore(db_path=str(tmp_path / "loop_runtime.db"))
    yield s
    await s.close()


@pytest.mark.asyncio
async def test_enqueue_and_pending_rows_order(store: LoopInputStore) -> None:
    await store.enqueue("loop-a", "m1", '{"text": "first"}')
    await store.enqueue("loop-a", "m2", '{"text": "second"}')
    await store.enqueue("loop-b", "m3", '{"text": "other loop"}')

    rows = await store.pending_rows("loop-a")
    assert [r["id"] for r in rows] == ["m1", "m2"]
    assert all(r["loop_id"] == "loop-a" for r in rows)

    all_rows = await store.pending_rows()
    assert [r["id"] for r in all_rows] == ["m1", "m2", "m3"]


@pytest.mark.asyncio
async def test_delete_removes_single_row(store: LoopInputStore) -> None:
    await store.enqueue("loop-a", "m1", '{"text": "x"}')
    await store.delete("m1")
    assert await store.pending_rows("loop-a") == []


@pytest.mark.asyncio
async def test_delete_loop_clears_rows(store: LoopInputStore) -> None:
    await store.enqueue("loop-a", "m1", '{"text": "x"}')
    await store.enqueue("loop-a", "m2", '{"text": "y"}')
    await store.enqueue("loop-b", "m3", '{"text": "z"}')

    deleted = await store.delete_loop("loop-a")
    assert deleted == 2
    remaining = await store.pending_rows()
    assert [r["id"] for r in remaining] == ["m3"]


@pytest.mark.asyncio
async def test_delete_parked_follow_on_only_removes_park_rows(store: LoopInputStore) -> None:
    """Supersession void deletes durable `follow_on_park` rows for one loop
    only, leaving other durable inputs (and other loops' parks) intact."""
    await store.enqueue("loop-a", "park1", '{"type": "follow_on_park", "follow_on": {}}')
    await store.enqueue("loop-a", "input1", '{"type": "input", "text": "go"}')
    await store.enqueue("loop-a", "park2", '{"type": "follow_on_park", "follow_on": {}}')
    await store.enqueue("loop-b", "park3", '{"type": "follow_on_park", "follow_on": {}}')

    deleted = await store.delete_parked_follow_on("loop-a")
    assert deleted == 2
    remaining = await store.pending_rows()
    assert {r["id"] for r in remaining} == {"input1", "park3"}

    # Idempotent: a second void finds nothing to delete.
    assert await store.delete_parked_follow_on("loop-a") == 0


@pytest.mark.asyncio
async def test_delete_parked_follow_on_by_id_removes_only_that_handoff(
    store: LoopInputStore,
) -> None:
    """RFC-LOOP-031 D6: park rows are sticky, so a consumed handoff is deleted
    by id — a sibling park (and every non-park row) must survive."""
    await store.enqueue(
        "loop-a", "park1", '{"type": "follow_on_park", "follow_on": {"follow_on_id": "fol_1"}}'
    )
    await store.enqueue(
        "loop-a", "park2", '{"type": "follow_on_park", "follow_on": {"follow_on_id": "fol_2"}}'
    )
    await store.enqueue("loop-a", "input1", '{"type": "input", "text": "go"}')

    assert await store.delete_parked_follow_on_by_id("loop-a", "fol_1") == 1
    assert {r["id"] for r in await store.pending_rows("loop-a")} == {"park2", "input1"}

    # Idempotent: an unknown handoff id deletes nothing.
    assert await store.delete_parked_follow_on_by_id("loop-a", "fol_1") == 0


@pytest.mark.asyncio
async def test_delete_other_parked_follow_on_keeps_the_named_handoff(
    store: LoopInputStore,
) -> None:
    """D9: a replacement park voids every other park row for the loop."""
    await store.enqueue(
        "loop-a", "park1", '{"type": "follow_on_park", "follow_on": {"follow_on_id": "fol_1"}}'
    )
    await store.enqueue(
        "loop-a", "park2", '{"type": "follow_on_park", "follow_on": {"follow_on_id": "fol_2"}}'
    )
    await store.enqueue(
        "loop-a", "park3", '{"type": "follow_on_park", "follow_on": {"follow_on_id": "fol_2"}}'
    )
    await store.enqueue("loop-a", "input1", '{"type": "input", "text": "go"}')
    await store.enqueue(
        "loop-b", "park4", '{"type": "follow_on_park", "follow_on": {"follow_on_id": "fol_1"}}'
    )

    assert await store.delete_other_parked_follow_on("loop-a", "fol_2") == 1
    assert {r["id"] for r in await store.pending_rows()} == {"park2", "park3", "input1", "park4"}


@pytest.mark.asyncio
async def test_meta_roundtrip_and_upsert(store: LoopInputStore) -> None:
    assert await store.get_meta("event_seq:loop-a") is None
    await store.set_meta("event_seq:loop-a", "12")
    await store.set_meta("event_seq:loop-a", "20")
    assert await store.get_meta("event_seq:loop-a") == "20"


def test_serialize_durable_payload_rejects_oversized_and_unserializable() -> None:
    import unittest.mock

    assert serialize_durable_payload(LoopInputMessage(text="ok")) is not None
    assert serialize_durable_payload(LoopInputMessage(content=object())) is None
    with unittest.mock.patch(
        "soothe_daemon.persistence.loop_input_store.MAX_DURABLE_PAYLOAD_BYTES", 4
    ):
        assert serialize_durable_payload(LoopInputMessage(text="too big")) is None
