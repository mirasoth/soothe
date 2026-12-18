"""Tests for unified goal-completion tail persistence path."""

from __future__ import annotations

from unittest.mock import AsyncMock, Mock

import pytest

from soothe.sloop.stations.completion.finalize import (
    _goal_completion_tail_persistence,
)


@pytest.mark.asyncio
async def test_unified_tail_uses_single_goal_boundary_persist() -> None:
    state_manager = Mock()
    state_manager._backend_type = "postgresql"
    state_manager.finalize_goal_in_memory = AsyncMock()
    state_manager.finalize_goal = AsyncMock()
    state_manager.persist_goal_boundary_durable = AsyncMock(
        return_value=Mock(ok=True, failures=[]),
    )

    ce = Mock()
    ce.persistence_snapshot = Mock(return_value=(Mock(), [{"role": "ai"}]))

    failures = await _goal_completion_tail_persistence(
        context_engine=ce,
        state_manager=state_manager,
        goal_record=Mock(goal_id="g1"),
        loop_id="loop-unified",
    )

    assert failures == []
    state_manager.finalize_goal_in_memory.assert_awaited_once()
    state_manager.finalize_goal.assert_not_awaited()
    ce.save.assert_not_called()
    state_manager.persist_goal_boundary_durable.assert_awaited_once()


@pytest.mark.asyncio
async def test_sqlite_tail_uses_ce_save_and_flush() -> None:
    """SQLite (no persistence writer) still persists CE and checkpoint separately."""
    state_manager = Mock()
    state_manager._backend_type = "sqlite"
    state_manager.finalize_goal_in_memory = AsyncMock()
    state_manager.finalize_goal = AsyncMock()
    state_manager._checkpoint = Mock()
    state_manager.save = AsyncMock()
    state_manager.force_flush = AsyncMock()

    ce = Mock()
    ce.save = AsyncMock()

    failures = await _goal_completion_tail_persistence(
        context_engine=ce,
        state_manager=state_manager,
        goal_record=Mock(goal_id="g1"),
        loop_id="loop-legacy",
    )

    assert failures == []
    ce.save.assert_awaited_once()
    state_manager.save.assert_awaited_once()
    state_manager.force_flush.assert_awaited_once()
    state_manager.persist_goal_boundary_durable.assert_not_called()
