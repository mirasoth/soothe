"""A running checkpoint with zero goals must continue as idle, not re-init.

An external pre-query metadata write can mark a goal-less loop row
`status=running`; on the next load that read as a running checkpoint with no
history and the old recovery path wiped the whole checkpoint (lifetime
counters included). Nothing was in flight — the recovery must append a fresh
goal instead.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, Mock, patch

import pytest

from soothe.config import SootheConfig
from soothe.sloop import StrangeLoop


def _make_mock_core_with_checkpointer() -> Mock:
    mock_core = Mock()
    mock_graph = Mock()
    mock_graph.checkpointer = AsyncMock(return_value=None)
    mock_core.graph = mock_graph
    return mock_core


def _make_running_empty_checkpoint() -> Mock:
    cp = Mock()
    cp.status = "running"
    cp.goal_history = []
    cp.current_goal_index = -1
    cp.current_thread_id = "other-thread"
    return cp


def _wire_mocks() -> Mock:
    mock_sm = Mock()
    mock_sm.loop_id = "loop-r0"
    mock_sm.load = AsyncMock(return_value=_make_running_empty_checkpoint())
    mock_sm.initialize = AsyncMock()
    mock_sm.start_new_goal = Mock(return_value=Mock())
    mock_sm.begin_goal = AsyncMock()
    mock_sm.save = AsyncMock()
    mock_sm.record_iteration = AsyncMock()
    mock_sm.finalize_goal = AsyncMock()
    mock_sm.close = AsyncMock()
    return mock_sm


@pytest.mark.asyncio
async def test_running_checkpoint_with_no_history_continues_as_idle() -> None:
    mock_core = _make_mock_core_with_checkpointer()

    async def noop_astream(*_args, **_kwargs):
        if False:
            yield None

    mock_core.astream = noop_astream

    mock_sm = _wire_mocks()
    loaded_cp = mock_sm.load.return_value

    with (
        patch(
            "soothe.sloop.strange_loop.StrangeLoopStateManager",
            return_value=mock_sm,
        ),
        patch(
            "soothe.sloop.orchestrator.runner.invoke_strange_loop_graph",
            new_callable=AsyncMock,
        ),
    ):
        loop = StrangeLoop(mock_core, SootheConfig())
        _ = [evt async for evt in loop.run_with_progress(goal="g", thread_id="t")]

    # No wipe: the loaded checkpoint is kept and a fresh goal is appended.
    mock_sm.initialize.assert_not_awaited()
    mock_sm.start_new_goal.assert_called_once()
    mock_sm.begin_goal.assert_awaited_once()
    began_cp, began_goal = mock_sm.begin_goal.await_args.args
    assert began_cp is loaded_cp
    assert began_goal is mock_sm.start_new_goal.return_value
    # start_new_goal refuses a running checkpoint; the branch must idle it first.
    assert loaded_cp.status == "idle"
