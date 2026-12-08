"""Ledger compaction routes evictions to a durable archive.

Evicted entries survive in the archive (included in persistence dumps);
in-memory readers see live entries only; archive appends never bump the
revision beyond the live-trim bump.
"""

from __future__ import annotations

import logging

import pytest
from langchain_core.messages import HumanMessage

from soothe.context.ledger import LedgerManager


def _record(lm: LedgerManager, n: int, phase: str = "execute_step") -> None:
    for i in range(n):
        lm.record_message(HumanMessage(content=f"msg{i}"), phase=phase)


def test_default_constructs_unbounded() -> None:
    lm = LedgerManager()
    assert lm.max_entries == 0
    _record(lm, 300)
    assert len(lm.get_messages()) == 300


def test_eviction_moves_entries_to_archive_and_live_reads_unchanged() -> None:
    lm = LedgerManager(max_entries=5)
    _record(lm, 10)

    live = lm.get_messages()
    assert [m.content for m in live] == [f"msg{i}" for i in range(5, 10)]

    dump = lm.dump_entries()
    assert [d[0]["content"] for d in dump] == [f"msg{i}" for i in range(10)]
    live_dump = lm.dump_entries(include_archive=False)
    assert [d[0]["content"] for d in live_dump] == [f"msg{i}" for i in range(5, 10)]


def test_compaction_bumps_revision_once() -> None:
    lm = LedgerManager(max_entries=5)
    _record(lm, 5)
    rev_before = lm.revision
    lm.record_message(HumanMessage(content="msg5"), phase="execute_step")
    # One bump for the record, one for the compaction — no extra bump for
    # the archive append.
    assert lm.revision == rev_before + 2


def test_dump_does_not_bump_revision_or_mutate_live() -> None:
    lm = LedgerManager(max_entries=3)
    _record(lm, 6)
    rev = lm.revision
    live = lm.get_messages()
    lm.dump_entries()
    lm.dump_entries(include_archive=False)
    assert lm.revision == rev
    assert lm.get_messages() == live


def test_archive_cap_drops_oldest_with_warning(caplog: pytest.LogCaptureFixture) -> None:
    lm = LedgerManager(max_entries=2, max_archived_entries=3)
    with caplog.at_level(logging.WARNING):
        _record(lm, 8)
    # 6 evictions, archive capped at 3 → the 3 oldest evictions were dropped.
    dump = lm.dump_entries()
    assert [d[0]["content"] for d in dump] == ["msg3", "msg4", "msg5", "msg6", "msg7"]
    assert any("archive over cap" in r.message for r in caplog.records)


def test_unlimited_archive_keeps_every_eviction() -> None:
    lm = LedgerManager(max_entries=2, max_archived_entries=0)
    _record(lm, 8)
    assert len(lm.dump_entries()) == 8


def test_compact_fn_failure_retains_archive() -> None:
    def bad_fn(entries: list) -> str:
        raise RuntimeError("boom")

    lm = LedgerManager(max_entries=3, compact_fn=bad_fn, max_archived_entries=100)
    _record(lm, 6)
    assert len(lm.get_messages()) == 3
    assert len(lm.dump_entries()) == 6


def test_restore_routes_overflow_to_archive_in_one_step() -> None:
    lm = LedgerManager(max_entries=3)
    pairs = [(HumanMessage(content=f"m{i}"), "execute_step") for i in range(7)]
    lm.restore(pairs)
    assert [m.content for m in lm.get_messages()] == ["m4", "m5", "m6"]
    assert [d[0]["content"] for d in lm.dump_entries()] == [f"m{i}" for i in range(7)]


def test_restore_clears_prior_state() -> None:
    lm = LedgerManager()
    _record(lm, 4)
    lm.restore([(HumanMessage(content="only"), "plan")])
    assert [m.content for m in lm.get_messages()] == ["only"]
    assert len(lm.dump_entries()) == 1
