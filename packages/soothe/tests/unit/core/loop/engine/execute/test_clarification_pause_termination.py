"""Clarification-pause termination and cumulative per-step tool budget.

Regression coverage for loop 7243, where one step was re-dispatched 513 times
inside a single `node_execute` because a clarification pause never ended the
dependency-DAG drain, and the per-dispatch tool budget refilled on every pass.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from langchain_core.messages import ToolMessage
from langgraph.errors import GraphInterrupt
from langgraph.types import Interrupt

from soothe.context.engine import ContextEngine
from soothe.context.models import GoalNode
from soothe.context.store_sqlite import SqliteContextPersistence
from soothe.sloop.clarification.detector import ClarificationDetector
from soothe.sloop.clarification.protocol import LoopStateView
from soothe.sloop.engine.execute.executor import Executor
from soothe.sloop.engine.execute.step_wave_types import (
    StepClarificationPause,
    StepExecutionRecord,
)
from soothe.sloop.relay.inbox import RelayInbox
from soothe.sloop.state.schemas import AgentDecision, LoopState, StepAction


def _make_ce() -> ContextEngine:
    return ContextEngine(
        persistence=SqliteContextPersistence(loop_id="test", db_path=Path(":memory:"))
    )


def _make_step(step_id: str = "s0", *, dependencies: list[str] | None = None) -> StepAction:
    return StepAction(
        id=step_id,
        description="Install the chart",
        expected_output="ok",
        dependencies=dependencies or [],
    )


def _loop_config(**overrides: Any) -> MagicMock:
    config = MagicMock()
    config.agent.loop.max_redispatch_per_step = 3
    config.agent.loop.max_tool_calls_per_step = 500
    config.agent.loop.tool_call_budget_by_complexity = {}
    config.agent.loop.tool_budget_scope = "per_goal"
    config.agent.loop.context_window_limit = 100_000
    config.agent.loop.execute_min_answer_chars = 50
    config.agent.loop.dispatch_idle_seconds = 60.0
    config.agent.loop.max_consecutive_empty_completions = 99
    for key, value in overrides.items():
        setattr(config.agent.loop, key, value)
    return config


class _ScriptedAgent:
    """CoreAgent stand-in: one scripted stream per dispatch, optionally ending
    in a GraphInterrupt carrying a tool-approval Interrupt."""

    def __init__(self) -> None:
        self._scripts: list[tuple[list[Any], Any]] = []
        self.dispatch_count = 0

    def queue(self, chunks: list[Any], *, interrupt: Any = None) -> None:
        self._scripts.append((chunks, interrupt))

    def queue_always(self, chunks: list[Any], *, interrupt: Any = None) -> None:
        """Re-queue the same script for every subsequent dispatch."""
        for _ in range(64):
            self._scripts.append((chunks, interrupt))

    def execution_astream(self, *_a: object, **_k: object) -> Any:
        self.dispatch_count += 1
        chunks, interrupt = self._scripts.pop(0) if self._scripts else ([], None)

        async def _gen() -> Any:
            for c in chunks:
                yield c
            if interrupt is not None:
                raise GraphInterrupt((interrupt,))

        return _gen()

    async def aget_state(self, config: Any = None) -> Any:
        return SimpleNamespace(interrupts=(), tasks=(), values={})

    async def execution_aget_state(self, config: Any = None) -> Any:
        return await self.aget_state(config)

    @property
    def can_read_graph_state(self) -> bool:
        return True


def _view() -> LoopStateView:
    return LoopStateView(
        goal_id="g",
        goal_description="deploy livekit",
        user_request="deploy livekit",
        iteration=0,
        intent_classification=None,
        plan_summary=None,
        recent_step_outputs=(),
        workspace_summary=None,
        active_skills=(),
        active_mcp_servers=(),
    )


def _approval_interrupt(interrupt_id: str) -> Any:
    return Interrupt(
        value={"action_requests": [{"name": "run_command", "args": {"command": "helm upgrade"}}]},
        id=interrupt_id,
    )


def _ok_tool_chunk(call_id: str = "c1") -> tuple:
    return (
        (),
        "messages",
        (ToolMessage(content="release deployed", tool_call_id=call_id, name="run_command"), {}),
    )


def _make_executor(
    agent: _ScriptedAgent,
    *,
    config: Any,
    ce: ContextEngine,
    capture: RelayInbox,
) -> Executor:
    return Executor(
        agent,
        max_parallel_steps=1,
        config=config,
        context_engine=ce,
        clarification_detector=ClarificationDetector(),
        clarification_capture=capture,
        clarification_loop_state_view=_view(),
    )


def _make_state(ce: ContextEngine, *, bind_ce: bool = True) -> LoopState:
    state = LoopState(goal="g", thread_id="t", max_iterations=3)
    if not bind_ce:
        return state
    goal = GoalNode(description="test")
    ce._dag.add_goal(goal)
    state.bind_ce(ce, goal.id)
    return state


@pytest.mark.asyncio
async def test_dependency_drain_stops_on_clarification_pause() -> None:
    """The 7243 livelock: a paused step must end the drain, not re-dispatch.

    Before the fix this loop never returned — every pass re-dispatched the same
    step because the withheld record never reached `local_done`.
    """
    ce = _make_ce()
    # Unbound so the local step caches apply and the dependency edge can be
    # satisfied directly; the drain loop under test is CE-independent.
    state = _make_state(ce, bind_ce=False)
    capture = RelayInbox()
    agent = _ScriptedAgent()
    agent.queue_always([_ok_tool_chunk()], interrupt=_approval_interrupt("i1"))

    # Dependency mode is selected by the presence of dependency edges; the
    # edge points at a step already satisfied so `s0` is the only ready step.
    step = _make_step("s0", dependencies=["root"])
    decision = AgentDecision(
        type="execute_steps",
        steps=[step],
        execution_mode="dependency",
        reasoning="",
    )
    state._completed_step_ids_cache.add("root")
    assert "root" in state.dependency_completion_ids()

    ex = _make_executor(agent, config=_loop_config(), ce=ce, capture=capture)
    items = [item async for item in ex.execute(decision, state)]

    pauses = [x for x in items if isinstance(x, StepClarificationPause)]
    assert [p.step_id for p in pauses] == ["s0"]
    # One dispatch only: the drain ended instead of spinning.
    assert agent.dispatch_count == 1
    # The pause is surfaced, not recorded as a completion.
    assert [x for x in items if isinstance(x, StepExecutionRecord)] == []
    assert capture.head is not None


@pytest.mark.asyncio
async def test_parallel_waves_stop_scheduling_after_pause() -> None:
    """A pause in one wave must not schedule the remaining waves."""
    ce = _make_ce()
    state = _make_state(ce)
    capture = RelayInbox()
    agent = _ScriptedAgent()
    agent.queue_always([_ok_tool_chunk()], interrupt=_approval_interrupt("i1"))

    steps = [_make_step("s0"), _make_step("s1")]
    decision = AgentDecision(
        type="execute_steps",
        steps=steps,
        execution_mode="parallel",
        reasoning="",
    )

    ex = Executor(
        agent,
        max_parallel_steps=1,
        config=_loop_config(),
        context_engine=ce,
        clarification_detector=ClarificationDetector(),
        clarification_capture=capture,
        clarification_loop_state_view=_view(),
    )
    items = [item async for item in ex.execute(decision, state)]

    assert [x.step_id for x in items if isinstance(x, StepClarificationPause)] == ["s0"]
    # Only the first wave ran; s1 was never dispatched.
    assert agent.dispatch_count == 1


@pytest.mark.asyncio
async def test_unpaused_step_still_completes_normally() -> None:
    """No pause means no StepClarificationPause and a real record."""
    ce = _make_ce()
    state = _make_state(ce)
    capture = RelayInbox()
    agent = _ScriptedAgent()
    agent.queue([_ok_tool_chunk()])

    decision = AgentDecision(
        type="execute_steps",
        steps=[_make_step("s0")],
        execution_mode="parallel",
        reasoning="",
    )
    ex = _make_executor(agent, config=_loop_config(), ce=ce, capture=capture)
    items = [item async for item in ex.execute(decision, state)]

    assert [x for x in items if isinstance(x, StepClarificationPause)] == []
    records = [x for x in items if isinstance(x, StepExecutionRecord)]
    assert len(records) == 1
    assert records[0].success is True


@pytest.mark.asyncio
async def test_tool_budget_is_cumulative_across_dispatches() -> None:
    """A re-dispatch draws down the step's budget instead of refilling it."""
    ce = _make_ce()
    state = _make_state(ce)
    capture = RelayInbox()
    step = _make_step("s0")

    ex = _make_executor(agent=_ScriptedAgent(), config=_loop_config(), ce=ce, capture=capture)

    full = ex._max_tool_calls_per_step(step, state)
    assert full == 500

    state.step_tool_calls_spent["s0"] = 200
    assert ex._max_tool_calls_per_step(step, state) == 300

    # A re-dispatch always keeps at least one call so it can report.
    state.step_tool_calls_spent["s0"] = 999
    assert ex._max_tool_calls_per_step(step, state) == 1


@pytest.mark.asyncio
async def test_per_dispatch_scope_restores_legacy_cap() -> None:
    """`per_dispatch` re-grants the full cap to every dispatch."""
    ce = _make_ce()
    state = _make_state(ce)
    capture = RelayInbox()
    step = _make_step("s0")
    state.step_tool_calls_spent["s0"] = 400

    ex = _make_executor(
        agent=_ScriptedAgent(),
        config=_loop_config(tool_budget_scope="per_dispatch"),
        ce=ce,
        capture=capture,
    )
    assert ex._max_tool_calls_per_step(step, state) == 500


@pytest.mark.asyncio
async def test_unlimited_budget_stays_unlimited() -> None:
    """A 0 cap means unlimited and must not be turned into 1 by spend."""
    ce = _make_ce()
    state = _make_state(ce)
    capture = RelayInbox()
    step = _make_step("s0")
    state.step_tool_calls_spent["s0"] = 400

    ex = _make_executor(
        agent=_ScriptedAgent(),
        config=_loop_config(max_tool_calls_per_step=0),
        ce=ce,
        capture=capture,
    )
    assert ex._max_tool_calls_per_step(step, state) == 0


@pytest.mark.asyncio
async def test_tool_spend_accumulates_on_state() -> None:
    """Each dispatch adds its tool calls to the step's cumulative spend."""
    ce = _make_ce()
    state = _make_state(ce)
    capture = RelayInbox()
    agent = _ScriptedAgent()
    agent.queue([_ok_tool_chunk("c1"), _ok_tool_chunk("c2")])

    decision = AgentDecision(
        type="execute_steps",
        steps=[_make_step("s0")],
        execution_mode="parallel",
        reasoning="",
    )
    ex = _make_executor(agent, config=_loop_config(), ce=ce, capture=capture)
    [item async for item in ex.execute(decision, state)]

    assert state.step_tool_calls_spent["s0"] == 2


@pytest.mark.asyncio
async def test_redispatch_knob_is_read_from_real_config() -> None:
    """`max_redispatch_per_step` is declared on StrangeLoopConfig, not shadowed."""
    from soothe.config import SootheConfig

    config = SootheConfig()
    ex = Executor(
        _ScriptedAgent(),
        max_parallel_steps=1,
        config=config,
        context_engine=_make_ce(),
    )
    assert ex._max_redispatch() == config.agent.loop.max_redispatch_per_step
    assert ex._max_redispatch() == 3
