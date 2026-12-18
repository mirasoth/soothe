"""Execute-station stream events become instant CE status events."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from soothe.context.engine import ContextEngine
from soothe.context.models import GoalNode, StepNode
from soothe.context.store_sqlite import SqliteContextPersistence
from soothe.sloop.clarification.protocol import ClarificationRequest, LoopStateView
from soothe.sloop.engine.execute.step_wave_types import (
    TOOL_BUDGET_EXHAUSTED,
    StepClarificationPause,
    StepCompletionReport,
    StepRetryNotice,
    StepWaveQueued,
    StepWaveStart,
)
from soothe.sloop.orchestrator.runtime_context import LoopRuntimeContext
from soothe.sloop.relay.relay import LoopRelay
from soothe.sloop.relay.ticket import ResumeTicket
from soothe.sloop.state.schemas import (
    AgentDecision,
    LoopState,
    StepAction,
    StepExecutionRecord,
)
from soothe.sloop.stations.execute.execute import node_execute


def _make_ce() -> ContextEngine:
    """Create a ContextEngine with sqlite :memory: backend for tests."""
    return ContextEngine(
        persistence=SqliteContextPersistence(loop_id="test", db_path=Path(":memory:"))
    )


def _make_loop_state_view() -> LoopStateView:
    """Minimal LoopStateView for ClarificationRequest construction."""
    return LoopStateView(
        goal_id="",
        goal_description="test goal",
        user_request="test goal",
        iteration=0,
        intent_classification=None,
        plan_summary=None,
        recent_step_outputs=(),
        workspace_summary=None,
        active_skills=(),
        active_mcp_servers=(),
    )


def _make_record(step_id: str, *, hit_tool_budget: bool = False) -> StepExecutionRecord:
    """Build a minimal StepExecutionRecord for a wave sibling."""
    return StepExecutionRecord(
        step_id=step_id,
        success=True,
        output="done",
        duration_ms=100,
        tool_call_count=12 if hit_tool_budget else 3,
        hit_tool_budget=hit_tool_budget,
        thread_id="thread-1",
    )


async def _run_wave(
    monkeypatch: pytest.MonkeyPatch,
    ce: ContextEngine,
    goal: GoalNode,
    *,
    stream_events: list[Any],
    records: list[StepExecutionRecord] | None = None,
    paused_step_id: str | None = None,
) -> dict[str, Any]:
    """Drive node_execute with a stub executor yielding the given stream items."""
    emitted: list[tuple[str, Any]] = []

    async def emit(event_type: str, event_data: Any) -> None:
        emitted.append((event_type, event_data))

    loop_state = LoopState(
        goal="test goal",
        thread_id="thread-1",
        workspace=None,
        iteration=0,
        max_iterations=10,
    )
    loop_state.bind_ce(ce, goal.id)

    scratch = MagicMock()
    scratch.decision = AgentDecision(
        type="execute_steps",
        steps=[
            StepAction(id="A-01", description="running step"),
            StepAction(id="A-02", description="paused step"),
        ],
        execution_mode="parallel",
    )
    scratch.plan_result = MagicMock()
    scratch.plan_result.model_dump.return_value = {}
    scratch.decompose_proposals = []
    scratch.iteration_perf_start = None

    strange_loop = MagicMock()
    strange_loop.config.agent.loop.concurrency.max_parallel_steps = 4
    strange_loop.core_agent.graph.checkpointer = None

    ctx = LoopRuntimeContext(
        strange_loop=strange_loop,
        state_manager=MagicMock(loop_id="loop-1"),
        plan_manager=MagicMock(),
        checkpoint=MagicMock(),
        goal_record=None,
        continue_loop_mode=False,
        recovery_valid_resume=False,
        loop_state=loop_state,
        emit=emit,
        scratch=scratch,
        clarification_policy=object(),
        ce=ce,
        ce_goal_id=goal.id,
        relay=LoopRelay(loop_id="loop-1", emit=emit),
    )

    async def _stub_execute(*_a: Any, **_k: Any):
        for item in stream_events:
            yield item
        for record in records or []:
            yield record
        if paused_step_id:
            # Faithful to the real executor: a step whose interrupt it captured
            # yields a StepClarificationPause before the wave parks (IG-846:
            # the station derives the paused set from these events, never from
            # an inbox scan).
            yield StepClarificationPause(step_id=paused_step_id)
            ticket = ResumeTicket(thread_id="t-paused", step_id=paused_step_id)
            ctx.relay.inbox.enqueue(
                ClarificationRequest(
                    questions=("Which format?",),
                    origin_node="execute",
                    origin_interrupt_id="test-interrupt-1",
                    loop_state=_make_loop_state_view(),
                ),
                resume_ticket=ticket,
                step_id=paused_step_id,
                goal_id=goal.id,
            )

    mock_executor = MagicMock()
    mock_executor.execute = _stub_execute

    import soothe.sloop.stations.execute.execute as mod

    monkeypatch.setattr(mod, "Executor", MagicMock(return_value=mock_executor))
    return await node_execute(ctx, {})


def _event(ce: ContextEngine, goal_id: str, kind: str) -> Any:
    """Find one status event by kind on the in-memory goal."""
    goal = ce._dag.goals[goal_id]
    matches = [e for e in goal.status_events if e.kind == kind]
    assert len(matches) == 1, f"expected one {kind}, got {[e.kind for e in goal.status_events]}"
    return matches[0]


@pytest.mark.asyncio
async def test_stream_events_reach_ce_before_terminal_outcomes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Queued/started/report/retry/budget/pause events are recorded in CE."""
    ce = _make_ce()
    goal = GoalNode(description="test goal")
    ce._dag.add_goal(goal)
    await ce.add_steps(
        goal.id,
        [
            StepNode(id="A-01", description="running step"),
            StepNode(id="A-02", description="paused step"),
        ],
    )
    for sid in ("A-01", "A-02"):
        await ce.activate_step(goal.id, sid)

    steps = (
        StepAction(id="A-01", description="running step"),
        StepAction(id="A-02", description="paused step"),
    )
    stream_events = [
        StepWaveQueued(steps=(steps[1],)),
        StepWaveStart(steps=steps),
        StepCompletionReport(step_id="A-01", summary="partial", reason=TOOL_BUDGET_EXHAUSTED),
        StepRetryNotice(step_id="A-01", attempt=1, max_attempts=3, prior_tool_calls=4),
    ]
    await _run_wave(
        monkeypatch,
        ce,
        goal,
        stream_events=stream_events,
        records=[_make_record("A-01", hit_tool_budget=True)],
        paused_step_id="A-02",
    )

    current = await ce.get_goal(goal.id)
    assert current is not None
    kinds = [e.kind for e in current.status_events]
    for expected in (
        "step_queued",
        "step_started",
        "step_completion_report",
        "step_retry",
        "tool_budget_exhausted",
        "clarification_paused",
        "step_completed",
    ):
        assert expected in kinds, f"missing {expected} in {kinds}"

    assert _event(ce, goal.id, "step_queued").step_id == "A-02"
    assert {e.step_id for e in current.status_events if e.kind == "step_started"} == {
        "A-01",
        "A-02",
    }
    assert _event(ce, goal.id, "step_completion_report").detail == {"reason": TOOL_BUDGET_EXHAUSTED}
    assert _event(ce, goal.id, "step_retry").detail == {
        "attempt": 1,
        "max_attempts": 3,
        "prior_tool_calls": 4,
    }
    assert _event(ce, goal.id, "tool_budget_exhausted").detail == {"tool_call_count": 12}
    assert _event(ce, goal.id, "clarification_paused").step_id == "A-02"
    assert _event(ce, goal.id, "step_completed").detail["hit_tool_budget"] is True

    # The same events are already durable: CE persisted the DAG on each event.
    loaded = await ce._persistence.load_dag()
    assert loaded is not None
    assert [e.kind for e in loaded.goals[goal.id].status_events] == kinds

    # Clarification pause precedes the parked-wave outcome persistence.
    assert kinds.index("clarification_paused") < kinds.index("step_completed")
