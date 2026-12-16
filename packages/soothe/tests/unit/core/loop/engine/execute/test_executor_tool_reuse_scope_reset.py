"""A step start drops the tool-optimization state its thread left behind."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from langchain.agents.middleware.types import ToolCallRequest
from langchain_core.messages import ToolMessage
from soothe_nano.middleware.tool_optimization import (
    ToolOptimizationMiddleware,
    get_tool_reuse_metrics_snapshot,
)

from soothe.config import SootheConfig
from soothe.context.engine import ContextEngine
from soothe.context.models import GoalNode
from soothe.context.store_sqlite import SqliteContextPersistence
from soothe.sloop.engine.execute.executor import Executor
from soothe.sloop.state.schemas import AgentDecision, LoopState, StepAction


def _make_ce() -> ContextEngine:
    return ContextEngine(
        persistence=SqliteContextPersistence(loop_id="test", db_path=Path(":memory:"))
    )


def _make_step() -> StepAction:
    return StepAction(
        id="s0",
        description="Look things up",
        expected_output="ok",
        dependencies=[],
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


async def _seed_scope_state(thread_id: str) -> None:
    """Populate nano tool-optimization state for the step's root scope."""
    middleware = ToolOptimizationMiddleware()
    runtime = MagicMock()
    runtime.config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}

    async def handler(req: ToolCallRequest) -> ToolMessage:
        return ToolMessage(content="hit", tool_call_id=req.tool_call["id"], name="grep")

    await middleware.awrap_tool_call(
        ToolCallRequest(
            tool_call={"name": "grep", "args": {"pattern": "foo", "path": "/repo"}, "id": "seed"},
            tool=None,
            state={"messages": []},
            runtime=runtime,
        ),
        handler,
    )


@pytest.mark.asyncio
async def test_step_start_clears_prior_tool_reuse_state() -> None:
    """A re-dispatch on a reused thread must not inherit the prior dedup cache."""
    thread_id = "loop-thread"
    scope_id = f"{thread_id}:"
    await _seed_scope_state(thread_id)
    assert get_tool_reuse_metrics_snapshot(scope_id)["cache_misses"] == 1

    agent = _make_mock_agent([])
    cfg = SootheConfig(
        agent={
            "loop": {
                "dispatch_idle_seconds": 0.01,
                "dispatch_retry_max": 0,
                "execute_action_retry_max": 0,
                "step_retry_max_attempts": 0,
            }
        }
    )
    ex = Executor(agent, max_parallel_steps=1, config=cfg, context_engine=_make_ce())
    state = LoopState(goal="g", thread_id=thread_id, max_iterations=3)
    goal = GoalNode(description="test")
    ex._context_engine._dag.add_goal(goal)
    state.bind_ce(ex._context_engine, goal.id)
    decision = AgentDecision(
        type="execute_steps",
        steps=[_make_step()],
        execution_mode="parallel",
        reasoning="",
    )

    async for _ in ex.execute(decision, state):
        pass

    assert get_tool_reuse_metrics_snapshot(scope_id)["cache_misses"] == 0
    assert get_tool_reuse_metrics_snapshot(scope_id)["native_search_calls"] == 0
