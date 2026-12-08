"""Subgraph tool results draw down the per-step tool budget (config-gated)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from langchain_core.messages import ToolMessage

from soothe.config import SootheConfig
from soothe.context.engine import ContextEngine
from soothe.context.models import GoalNode
from soothe.context.store_sqlite import SqliteContextPersistence
from soothe.sloop.engine.execute.executor import Executor, _ActStreamBudget
from soothe.sloop.state.schemas import AgentDecision, LoopState, StepAction, StepExecutionRecord


def _make_ce() -> ContextEngine:
    """ContextEngine with an sqlite :memory: backend for tests."""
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


def _sub_tool_chunk(call_id: str, content: str = "sub-out") -> tuple:
    """Namespaced subgraph (`tools:` namespace) tool-result stream chunk."""
    return (
        ("tools:sub",),
        "messages",
        (ToolMessage(content=content, tool_call_id=call_id, name="grep"), {}),
    )


def _execute_ns_tool_chunk(call_id: str = "call-1") -> tuple:
    """Step-level execute-namespace tool-result stream chunk (tuple form)."""
    return (
        ("execute:r1",),
        "messages",
        (ToolMessage(content="main-out", tool_call_id=call_id, name="grep"), {}),
    )


async def _collect_final(ex: Executor, stream, budget: _ActStreamBudget):
    rows = [
        r
        async for r in ex._collect_stream(stream(), budget=budget, step_id="s0")
        if r.output is not None
    ]
    assert len(rows) == 1
    return rows[0]


@pytest.mark.asyncio
async def test_subgraph_results_trip_budget() -> None:
    """Namespaced tool results count toward the per-step budget when enabled."""
    chunks = [_sub_tool_chunk(str(i)) for i in range(1, 4)]

    async def stream() -> AsyncIterator[Any]:
        for c in chunks:
            yield c

    ex = Executor(
        MagicMock(), max_parallel_steps=1, config=SootheConfig(), context_engine=_make_ce()
    )
    final = await _collect_final(ex, stream, _ActStreamBudget(max_tool_calls_per_step=2))

    assert final.main_tool_count == 0
    assert final.subgraph_tool_count == 2
    assert len(final.outcomes) == 2


@pytest.mark.asyncio
async def test_knob_off_restores_main_only_counting() -> None:
    """`tool_budget_count_subgraph: false` exempts subgraph results from the budget."""
    chunks = [_sub_tool_chunk(str(i)) for i in range(1, 4)]

    async def stream() -> AsyncIterator[Any]:
        for c in chunks:
            yield c

    cfg = SootheConfig(agent={"loop": {"tool_budget_count_subgraph": False}})
    ex = Executor(MagicMock(), max_parallel_steps=1, config=cfg, context_engine=_make_ce())
    budget = _ActStreamBudget(max_tool_calls_per_step=2)
    final = await _collect_final(ex, stream, budget)

    assert budget.hit_tool_budget is False
    assert final.subgraph_tool_count == 3
    assert final.main_tool_count == 0


@pytest.mark.asyncio
async def test_execute_ns_tool_message_not_double_counted() -> None:
    """A step-level execute-namespace ToolMessage is aggregated exactly once.

    The tuple path aggregates it as a main-graph result; the namespaced loop
    must skip it (identity) instead of counting it again as subgraph traffic.
    """
    chunks = [_execute_ns_tool_chunk()]

    async def stream() -> AsyncIterator[Any]:
        for c in chunks:
            yield c

    ex = Executor(
        MagicMock(), max_parallel_steps=1, config=SootheConfig(), context_engine=_make_ce()
    )
    final = await _collect_final(ex, stream, _ActStreamBudget(max_tool_calls_per_step=5))

    assert final.main_tool_count == 1
    assert final.subgraph_tool_count == 0
    assert len(final.outcomes) == 1


def _loop_config(*, count_subgraph: bool) -> MagicMock:
    config = MagicMock()
    config.agent.loop.max_redispatch_per_step = 3
    config.agent.loop.max_tool_calls_per_step = 500
    config.agent.loop.tool_call_budget_by_complexity = {}
    config.agent.loop.tool_budget_scope = "per_goal"
    config.agent.loop.tool_budget_count_subgraph = count_subgraph
    config.agent.loop.context_window_limit = 100_000
    config.agent.loop.execute_min_answer_chars = 50
    config.agent.loop.dispatch_idle_seconds = 60.0
    config.agent.loop.max_consecutive_empty_completions = 99
    return config


def _make_mock_agent(chunks: list) -> MagicMock:
    async def fake_execution_astream(*_a: object, **_k: object) -> AsyncIterator[Any]:
        for c in chunks:
            yield c

    agent = MagicMock()
    agent.execution_astream = MagicMock(side_effect=fake_execution_astream)
    agent.execution_aget_state = AsyncMock(return_value=MagicMock())
    agent.aget_state = AsyncMock(return_value=MagicMock())
    return agent


async def _run_one_step_wave(*, count_subgraph: bool) -> LoopState:
    ce = _make_ce()
    agent = _make_mock_agent([_sub_tool_chunk("c1"), _sub_tool_chunk("c2")])
    ex = Executor(
        agent,
        max_parallel_steps=1,
        config=_loop_config(count_subgraph=count_subgraph),
        context_engine=ce,
    )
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
    out = [item async for item in ex.execute(decision, state)]
    assert [x for x in out if isinstance(x, StepExecutionRecord)]
    return state


@pytest.mark.asyncio
async def test_cumulative_drawdown_includes_subgraph_spend() -> None:
    """`step_tool_calls_spent` accumulates subgraph results when the knob is on."""
    state = await _run_one_step_wave(count_subgraph=True)
    assert state.step_tool_calls_spent["s0"] == 2


@pytest.mark.asyncio
async def test_cumulative_drawdown_excludes_subgraph_when_knob_off() -> None:
    """Subgraph results do not draw down the cumulative spend when the knob is off."""
    state = await _run_one_step_wave(count_subgraph=False)
    assert state.step_tool_calls_spent["s0"] == 0
