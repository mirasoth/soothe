"""Execute-origin re-ask guard: already-answered asks replay the prior answer (IG-843).

Loop 9ed4 regression: ILI-01 re-asked the cleanse question HMR-01 had already
asked (the operator answered twice with opposite choices), parking the step and
losing 135 tools of completed work to the close report. An execute-origin
`ask_user` whose questions a human already answered in this goal run must never
reach the relay — the prior answer is replayed as the interrupt resume value.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from langchain_core.messages import ToolMessage
from langgraph.errors import GraphInterrupt
from langgraph.types import Interrupt

from soothe.context.engine import ContextEngine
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

_QUESTION = "Cleanse legacy/dead code related to this change before committing?"
_PRIOR_ANSWER = "Cleanse then commit"
_PRIOR_HISTORY = [
    {
        "questions": [_QUESTION],
        "answers": [_PRIOR_ANSWER],
        "source": "human",
        "confidence": None,
        "directive_ids": ["H1"],
    }
]


def _make_ce() -> ContextEngine:
    return ContextEngine(
        persistence=SqliteContextPersistence(loop_id="test", db_path=Path(":memory:"))
    )


def _view() -> LoopStateView:
    return LoopStateView(
        goal_id="g",
        goal_description="goal",
        user_request="goal",
        iteration=0,
        intent_classification=None,
        plan_summary=None,
        recent_step_outputs=(),
        workspace_summary=None,
        active_skills=(),
        active_mcp_servers=(),
    )


def _ask_interrupt(interrupt_id: str, question: str = _QUESTION) -> Any:
    return Interrupt(value={"type": "ask_user", "questions": [question]}, id=interrupt_id)


def _ok_tool_chunk(call_id: str = "c1") -> tuple:
    return (
        (),
        "messages",
        (ToolMessage(content="work done", tool_call_id=call_id, name="run_command"), {}),
    )


class _ScriptedAgent:
    """One scripted stream per dispatch; records the resume input shape."""

    def __init__(self) -> None:
        self._scripts: list[tuple[list[Any], Any]] = []
        self.dispatch_count = 0
        self.inputs: list[Any] = []

    def queue(self, chunks: list[Any], *, interrupt: Any = None) -> None:
        self._scripts.append((chunks, interrupt))

    def queue_always(self, chunks: list[Any], *, interrupt: Any = None) -> None:
        for _ in range(8):
            self.queue(chunks, interrupt=interrupt)

    def execution_astream(self, current_input: Any = None, *_a: object, **_k: object) -> Any:
        self.dispatch_count += 1
        self.inputs.append(current_input)
        chunks, interrupt = self._scripts.pop(0) if self._scripts else ([], None)

        async def _gen() -> Any:
            for c in chunks:
                yield c
            if interrupt is not None:
                raise GraphInterrupt((interrupt,))

        return _gen()

    async def aget_state(self, config: Any = None) -> Any:
        return MagicMock(interrupts=(), tasks=(), values={})

    async def execution_aget_state(self, config: Any = None) -> Any:
        return await self.aget_state(config)

    @property
    def can_read_graph_state(self) -> bool:
        return True


def _loop_config() -> MagicMock:
    config = MagicMock()
    config.agent.loop.max_redispatch_per_step = 3
    config.agent.loop.max_tool_calls_per_step = 500
    config.agent.loop.tool_call_budget_by_complexity = {}
    config.agent.loop.tool_budget_scope = "per_goal"
    config.agent.loop.context_window_limit = 100_000
    config.agent.loop.execute_min_answer_chars = 1
    config.agent.loop.dispatch_idle_seconds = 60.0
    config.agent.loop.max_consecutive_empty_completions = 99
    return config


def _make_executor(
    agent: _ScriptedAgent,
    *,
    ce: ContextEngine,
    capture: RelayInbox,
    history: list[dict[str, Any]] | None = _PRIOR_HISTORY,
) -> Executor:
    return Executor(
        agent,
        max_parallel_steps=1,
        config=_loop_config(),
        context_engine=ce,
        clarification_detector=ClarificationDetector(),
        clarification_capture=capture,
        clarification_loop_state_view=_view(),
        clarification_history_provider=(lambda: history) if history is not None else None,
    )


def _state(ce: ContextEngine) -> LoopState:
    return LoopState(goal="g", thread_id="t", max_iterations=3)


def _decision() -> AgentDecision:
    return AgentDecision(
        type="execute_steps",
        steps=[StepAction(id="s0", description="finish the work", expected_output="ok")],
        execution_mode="parallel",
        reasoning="",
    )


@pytest.mark.asyncio
async def test_already_answered_ask_replays_prior_answer_without_parking() -> None:
    ce = _make_ce()
    state = _state(ce)
    capture = RelayInbox()
    agent = _ScriptedAgent()
    # First dispatch: work, then the same question the operator already answered.
    agent.queue([_ok_tool_chunk()], interrupt=_ask_interrupt("a1"))
    # Re-invocation after the replayed answer: the step finishes normally.
    agent.queue([_ok_tool_chunk("c2")])

    ex = _make_executor(agent, ce=ce, capture=capture)
    items = [item async for item in ex.execute(_decision(), state)]

    # The step never paused and never reached the relay.
    assert [x for x in items if isinstance(x, StepClarificationPause)] == []
    assert capture.head is None
    # The stream re-invoked exactly once with the replayed answer as the
    # interrupt resume value.
    assert agent.dispatch_count == 2
    resume_input = agent.inputs[1]
    resumed = getattr(resume_input, "resume", None)
    assert resumed == {"a1": {"answers": [_PRIOR_ANSWER]}}
    # The step completed normally with both segments' records merged.
    records = [x for x in items if isinstance(x, StepExecutionRecord)]
    assert len(records) == 1
    assert records[0].success is True


@pytest.mark.asyncio
async def test_unanswered_ask_still_parks_for_the_human() -> None:
    """A question never answered before still parks the step on the relay."""
    ce = _make_ce()
    state = _state(ce)
    capture = RelayInbox()
    agent = _ScriptedAgent()
    agent.queue_always([_ok_tool_chunk()], interrupt=_ask_interrupt("a1", question="New scope?"))

    ex = _make_executor(agent, ce=ce, capture=capture)
    items = [item async for item in ex.execute(_decision(), state)]

    pauses = [x for x in items if isinstance(x, StepClarificationPause)]
    assert [p.step_id for p in pauses] == ["s0"]
    assert capture.head is not None
    assert agent.dispatch_count == 1


@pytest.mark.asyncio
async def test_no_history_provider_keeps_legacy_park_behavior() -> None:
    """Without a history provider the guard is inert — every ask parks."""
    ce = _make_ce()
    state = _state(ce)
    capture = RelayInbox()
    agent = _ScriptedAgent()
    agent.queue_always([_ok_tool_chunk()], interrupt=_ask_interrupt("a1"))

    ex = _make_executor(agent, ce=ce, capture=capture, history=None)
    items = [item async for item in ex.execute(_decision(), state)]

    assert [x.step_id for x in items if isinstance(x, StepClarificationPause)] == ["s0"]
