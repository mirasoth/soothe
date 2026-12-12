"""RFC-LOOP-031: the goal's persisted mode is the authority on resume turns.

`enter_loop` is the only writer of the `interaction_mode` channel, and resume
turns (`Command(resume=…)`, orphan `goto`, static-breakpoint resume, crash
auto-resume) never pass through it. These tests pin the three places that must
agree: the runtime context, the CoreAgent graph selection, and the hot-swap
refusal.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from soothe.runner import SootheRunner
from soothe.runner._runner_strange_loop import _NO_PERSISTED_MODE, StrangeLoopMixin
from soothe.sloop.orchestrator.runner import _inherit_persisted_interaction_mode
from soothe.sloop.stations.completion.finalize import _finalize_ce_goal_if_unparked
from soothe.sloop.strange_loop import StrangeLoop


def _ctx(mode: str | None) -> SimpleNamespace:
    return SimpleNamespace(
        interaction_mode=mode,
        state_manager=SimpleNamespace(loop_id="loop-1"),
    )


# -- context inheritance ----------------------------------------------------


def test_resume_inherits_persisted_mode() -> None:
    ctx = _ctx("bypass")
    _inherit_persisted_interaction_mode(ctx, SimpleNamespace(values={"interaction_mode": "ask"}))
    assert ctx.interaction_mode == "ask"


def test_resume_inherits_agent_goal_as_none() -> None:
    ctx = _ctx("plan")
    _inherit_persisted_interaction_mode(ctx, SimpleNamespace(values={"interaction_mode": None}))
    assert ctx.interaction_mode is None


def test_resume_keeps_wire_mode_without_persisted_channel() -> None:
    """Legacy checkpoints without the channel fall back to the wire mode."""
    ctx = _ctx("ask")
    _inherit_persisted_interaction_mode(ctx, SimpleNamespace(values={}))
    assert ctx.interaction_mode == "ask"


def test_resume_is_a_noop_when_modes_match() -> None:
    ctx = _ctx("plan")
    _inherit_persisted_interaction_mode(ctx, SimpleNamespace(values={"interaction_mode": "plan"}))
    assert ctx.interaction_mode == "plan"


# -- persisted-mode reader --------------------------------------------------


class _FakeCheckpointer:
    def __init__(self, checkpoint: Any) -> None:
        self._checkpoint = checkpoint
        self.configs: list[dict[str, Any]] = []

    async def aget_tuple(self, config: dict[str, Any]) -> Any:
        self.configs.append(config)
        if isinstance(self._checkpoint, Exception):
            raise self._checkpoint
        return SimpleNamespace(checkpoint=self._checkpoint)


class _ReaderHost:
    _persisted_goal_interaction_mode = StrangeLoopMixin._persisted_goal_interaction_mode

    def __init__(self, checkpointer: Any) -> None:
        self._checkpointer = checkpointer


@pytest.mark.asyncio
async def test_persisted_mode_reads_the_strange_loop_thread() -> None:
    checkpointer = _FakeCheckpointer({"channel_values": {"interaction_mode": "plan"}})
    host = _ReaderHost(checkpointer)

    mode = await host._persisted_goal_interaction_mode("loop-1", None)

    assert mode == "plan"
    assert checkpointer.configs[0]["configurable"]["thread_id"] == "loop-1__strange_loop"


@pytest.mark.asyncio
async def test_persisted_mode_normalizes_agent_to_none() -> None:
    host = _ReaderHost(_FakeCheckpointer({"channel_values": {"interaction_mode": "agent"}}))
    assert await host._persisted_goal_interaction_mode("loop-1", None) is None


@pytest.mark.asyncio
async def test_persisted_mode_sentinel_without_channel() -> None:
    host = _ReaderHost(_FakeCheckpointer({"channel_values": {}}))
    mode = await host._persisted_goal_interaction_mode("loop-1", None)
    assert mode is _NO_PERSISTED_MODE


@pytest.mark.asyncio
async def test_persisted_mode_sentinel_on_read_failure() -> None:
    """A checkpointer read failure must not wedge the turn."""
    host = _ReaderHost(_FakeCheckpointer(RuntimeError("pool gone")))
    mode = await host._persisted_goal_interaction_mode("loop-1", None)
    assert mode is _NO_PERSISTED_MODE


@pytest.mark.asyncio
async def test_persisted_mode_sentinel_without_checkpointer() -> None:
    host = _ReaderHost(None)
    assert await host._persisted_goal_interaction_mode("loop-1", None) is _NO_PERSISTED_MODE


# -- hot-swap refusal on read-only goals ------------------------------------


def test_strange_loop_refuses_hot_swap_on_read_only_goal() -> None:
    loop = StrangeLoop.__new__(StrangeLoop)
    ctx = SimpleNamespace(
        interaction_mode="plan",
        emit=AsyncMock(),
        strange_loop=SimpleNamespace(_thread_id="thr"),
        state_manager=SimpleNamespace(loop_id="loop-1"),
    )
    loop._live_runtime_ctx = ctx

    assert loop.set_clarification_mode("auto", interaction_mode="bypass") is False
    assert ctx.interaction_mode == "plan"


@pytest.mark.asyncio
async def test_runner_refuses_hot_swap_on_read_only_goal() -> None:
    runner = SootheRunner.__new__(SootheRunner)
    runner._live_loop_agent = object()
    runner._live_loop_interaction_mode = "ask"

    assert await runner.set_clarification_mode("auto", interaction_mode="bypass") is False
    assert runner._live_loop_interaction_mode == "ask"


# -- CE park signal ---------------------------------------------------------


@pytest.mark.asyncio
async def test_ce_park_refuses_completion_and_reports_it() -> None:
    ce = SimpleNamespace(
        get_goal=AsyncMock(return_value=SimpleNamespace(status="awaiting_clarification")),
        finalize_goal=AsyncMock(),
    )
    ctx = SimpleNamespace(ce=ce, ce_goal_id="g1")

    assert await _finalize_ce_goal_if_unparked(ctx) is True
    ce.finalize_goal.assert_not_awaited()


@pytest.mark.asyncio
async def test_unparked_ce_goal_completes() -> None:
    ce = SimpleNamespace(
        get_goal=AsyncMock(return_value=SimpleNamespace(status="running")),
        finalize_goal=AsyncMock(),
    )
    ctx = SimpleNamespace(ce=ce, ce_goal_id="g1")

    assert await _finalize_ce_goal_if_unparked(ctx) is False
    ce.finalize_goal.assert_awaited_once_with("g1", status="completed")
