"""Ledger persistence snapshots survive compaction via the archive.

Snapshot → load → snapshot round-trips without entry loss within the archive
cap, and `load()` routes overflow back out of the live list.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from langchain_core.messages import HumanMessage

from soothe.context.engine import ContextEngine
from soothe.context.store_sqlite import SqliteContextPersistence


def _make_persistence() -> SqliteContextPersistence:
    return SqliteContextPersistence(loop_id="test", db_path=Path(":memory:"))


def _record(ce: ContextEngine, n: int) -> None:
    for i in range(n):
        ce.ledger.record_message(HumanMessage(content=f"msg{i}"), phase="execute_step")


@pytest.mark.asyncio
async def test_snapshot_includes_compacted_archive() -> None:
    ce = ContextEngine(persistence=_make_persistence())
    ce.ledger.max_entries = 3
    _record(ce, 7)

    _, ledger_data = ce.persistence_snapshot()
    assert [d["content"] for d in ledger_data] == [f"msg{i}" for i in range(7)]


@pytest.mark.asyncio
async def test_roundtrip_is_lossless_and_restores_live_split() -> None:
    persistence = _make_persistence()
    ce = ContextEngine(persistence=persistence)
    ce.ledger.max_entries = 3
    _record(ce, 7)
    await ce.save()

    ce2 = ContextEngine(persistence=persistence)
    ce2.ledger.max_entries = 3
    await ce2.load()

    # Live list mirrors the pre-save working set; the archive holds the rest.
    assert [m.content for m in ce2.ledger.get_messages()] == ["msg4", "msg5", "msg6"]
    assert len(ce2.ledger.dump_entries()) == 7

    # Second save after restore loses nothing.
    _, ledger_data2 = ce2.persistence_snapshot()
    assert [d["content"] for d in ledger_data2] == [f"msg{i}" for i in range(7)]


@pytest.mark.asyncio
async def test_roundtrip_uncapped_load_keeps_full_history_live() -> None:
    persistence = _make_persistence()
    ce = ContextEngine(persistence=persistence)
    ce.ledger.max_entries = 3
    _record(ce, 7)
    await ce.save()

    # A fresh engine without a cap restores the whole sequence as live.
    ce2 = ContextEngine(persistence=persistence)
    await ce2.load()
    assert [m.content for m in ce2.ledger.get_messages()] == [f"msg{i}" for i in range(7)]


@pytest.mark.asyncio
async def test_snapshot_shape_unchanged() -> None:
    """Payload entries keep the `(dump, phase, msg_type)` tuple-derived shape."""
    ce = ContextEngine(persistence=_make_persistence())
    _record(ce, 2)
    _, ledger_data = ce.persistence_snapshot()
    for entry in ledger_data:
        assert entry["_phase"] == "execute_step"
        assert entry["_msg_type"] == "HumanMessage"
