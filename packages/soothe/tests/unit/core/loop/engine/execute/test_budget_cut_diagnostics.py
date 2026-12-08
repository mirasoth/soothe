"""Budget-cut diagnostics: unanswered tool-call ids recorded on stream stops."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from soothe_nano.middleware.tool_call_args_registry import _registry

from soothe.config import SootheConfig
from soothe.context.engine import ContextEngine
from soothe.context.models import GoalNode
from soothe.context.store_sqlite import SqliteContextPersistence
from soothe.sloop.engine.execute.executor import Executor, _ActStreamBudget
from soothe.sloop.engine.execute.graph_interrupt import DispatchTimeoutError
from soothe.sloop.state.schemas import AgentDecision, LoopState, StepAction, StepExecutionRecord


def _make_ce() -> ContextEngine:
    return ContextEngine(
        persistence=SqliteContextPersistence(loop_id="test", db_path=Path(":memory:"))
    )


def _make_step() -> StepAction:
    return StepAction(
        id="s0",
        description="Run tools",
        expected_output="ok",
        dependencies=[],
    )


def _ai_chunk(call_ids: list[str]) -> tuple:
    """Root-graph AIMessage carrying one unanswered tool call per id."""
    return (
        (),
        "messages",
        (
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "run_command", "args": {"command": "echo hi"}, "id": cid}
                    for cid in call_ids
                ],
            ),
            {},
        ),
    )


def _tool_chunk(call_id: str, name: str = "run_command") -> tuple:
    return (
        (),
        "messages",
        (ToolMessage(content="ok", tool_call_id=call_id, name=name), {}),
    )


def _make_mock_agent(chunks: list) -> MagicMock:
    async def fake_execution_astream(*_a: object, **_k: object) -> AsyncIterator[Any]:
        for c in chunks:
            yield c

    agent = MagicMock()
    agent.execution_astream = MagicMock(side_effect=fake_execution_astream)
    agent.execution_aget_state = AsyncMock(return_value=MagicMock())
    agent.aget_state = AsyncMock(return_value=MagicMock())
    return agent


async def _execute_decision(agent: MagicMock, *, config: Any) -> list[Any]:
    ce = _make_ce()
    ex = Executor(agent, max_parallel_steps=1, config=config, context_engine=ce)
    state = LoopState(goal="g", thread_id="t", max_iterations=3)
    goal = GoalNode(description="test")
    ce._dag.add_goal(goal)
    state.bind_ce(ce, goal.id)
    decision = AgentDecision(
        type="execute_steps",
        steps=[_make_step()],
        execution_mode="parallel",
        reasoning="",
    )
    return [item async for item in ex.execute(decision, state)]


@pytest.mark.asyncio
async def test_budget_trip_outcome_names_unanswered_calls() -> None:
    """The budget-trip outcome lists the calls cut, minus answered ones."""
    cfg = SootheConfig()
    cfg.agent.loop.max_tool_calls_per_step = 1
    agent = _make_mock_agent(
        [
            _ai_chunk(["call-1", "call-2"]),
            _tool_chunk("call-1"),
            _tool_chunk("call-2"),
        ]
    )
    out = await _execute_decision(agent, config=cfg)

    records = [x for x in out if isinstance(x, StepExecutionRecord)]
    assert len(records) == 1
    sr = records[0]
    assert sr.hit_tool_budget is True
    cut = sr.outcome.get("budget_cut_pending_tool_calls")
    assert cut is not None
    assert len(cut) == 1
    assert "call-2" in cut[0]
    assert "call-1" not in cut[0]


@pytest.mark.asyncio
async def test_repeat_trip_outcome_names_unanswered_calls() -> None:
    """The identical-repeat trip outcome lists the never-answered tool call."""
    cfg = SootheConfig()
    cfg.agent.loop.max_tool_calls_per_step = 99
    args_by_id = {str(i): {"file_path": "/a.ts"} for i in range(1, 4)}
    chunks: list = [
        _ai_chunk(["call-9"]),
        _tool_chunk("1", name="read_file"),
        _tool_chunk("2", name="read_file"),
        _tool_chunk("3", name="read_file"),
        _tool_chunk("4", name="read_file"),
    ]

    async def fake_execution_astream(*_a: object, **_k: object) -> AsyncIterator[Any]:
        # The stream is consumed from a separate asyncio task, so the registry
        # must be mutated in place — re-initializing it here would land in the
        # task-local copy and never reach the collector's lookups.
        store = _registry.get()
        assert store is not None
        store.update(args_by_id)
        for c in chunks:
            yield c

    agent = MagicMock()
    agent.execution_astream = MagicMock(side_effect=fake_execution_astream)
    agent.execution_aget_state = AsyncMock(return_value=MagicMock())
    agent.aget_state = AsyncMock(return_value=MagicMock())

    out = await _execute_decision(agent, config=cfg)
    records = [x for x in out if isinstance(x, StepExecutionRecord)]
    assert len(records) == 1
    sr = records[0]
    assert sr.hit_identical_repeat is True
    cut = sr.outcome.get("budget_cut_pending_tool_calls")
    assert cut is not None
    assert len(cut) == 1
    assert "call-9" in cut[0]


@pytest.mark.asyncio
async def test_watchdog_snapshot_names_pending_calls() -> None:
    """The no-progress watchdog snapshots pending ids before raising."""
    chunks: list = [_ai_chunk(["call-7"])]

    async def stream() -> AsyncIterator[Any]:
        for c in chunks:
            yield c
        await asyncio.sleep(0.05)
        yield _tool_chunk("call-7")

    config = MagicMock()
    config.agent.loop.dispatch_idle_seconds = 0.01
    ex = Executor(MagicMock(), max_parallel_steps=1, config=config, context_engine=_make_ce())
    budget = _ActStreamBudget(max_tool_calls_per_step=99)

    with pytest.raises(DispatchTimeoutError):
        async for _ in ex._collect_stream(stream(), budget=budget, step_id="s0"):
            pass

    assert budget.cut_pending_tool_calls
    assert "call-7" in budget.cut_pending_tool_calls[0]


@pytest.mark.asyncio
async def test_completed_stream_has_no_cut_diagnostics() -> None:
    """No snapshot attaches when every tool call was answered before the end."""
    cfg = SootheConfig()
    agent = _make_mock_agent(
        [
            _ai_chunk(["call-1"]),
            _tool_chunk("call-1"),
        ]
    )
    out = await _execute_decision(agent, config=cfg)

    records = [x for x in out if isinstance(x, StepExecutionRecord)]
    assert len(records) == 1
    assert "budget_cut_pending_tool_calls" not in records[0].outcome
