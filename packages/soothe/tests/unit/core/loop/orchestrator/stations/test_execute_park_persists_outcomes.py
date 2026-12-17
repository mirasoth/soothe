"""Park-path CE persistence for clarification-paused waves (loop 3c5c).

When a wave parks for a clarification (ask_user interrupt), the finished
siblings' outcomes must reach the Context Engine BEFORE the graph routes to
``await_clarification`` — ``record_iteration`` never runs for that wave.
Without this write, every sibling stays ``active`` in CE and the resumed
wave re-dispatches it from scratch with a refilled tool budget.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from soothe.context.engine import ContextEngine
from soothe.context.models import GoalNode, StepNode
from soothe.context.store_sqlite import SqliteContextPersistence
from soothe.sloop.clarification.protocol import (
    ClarificationRequest,
    LoopStateView,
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


def _make_record(step_id: str, *, success: bool, error: str | None = None) -> StepExecutionRecord:
    """Build a minimal StepExecutionRecord for a wave sibling."""
    return StepExecutionRecord(
        step_id=step_id,
        success=success,
        output="done" if success else "",
        error=error,
        error_type=None if success else "tool",
        duration_ms=100,
        tool_call_count=3,
        thread_id="thread-1",
    )


async def _run_parked_wave(
    monkeypatch: pytest.MonkeyPatch,
    *,
    ce: ContextEngine | None,
    goal: GoalNode | None,
    decision: AgentDecision,
    records: list[StepExecutionRecord],
    paused_step_id: str,
    decompose_proposals: list[Any] | None = None,
    clarification_policy: Any = object(),
) -> dict[str, Any]:
    """Drive node_execute through a wave that parks on a clarification.

    The Executor is replaced with a stub that yields the given records and
    enqueues a clarification whose resume ticket points at `paused_step_id`
    (mimicking the executor's GraphInterrupt capture path).
    """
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
    if ce is not None and goal is not None:
        loop_state.bind_ce(ce, goal.id)

    scratch = MagicMock()
    scratch.decision = decision
    scratch.plan_result = MagicMock()
    scratch.decompose_proposals = list(decompose_proposals or [])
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
        clarification_policy=clarification_policy,
        ce=ce,
        ce_goal_id=goal.id if goal else None,
        relay=LoopRelay(loop_id="loop-1", emit=emit),
    )

    async def _stub_execute(*_a: Any, **_k: Any):
        # The executor yields sibling records, then the station's inbox
        # receives the captured clarification carrying the paused step's
        # resume ticket — exactly like the GraphInterrupt capture path.
        for record in records:
            yield record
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
            goal_id=goal.id if goal else None,
        )

    mock_executor = MagicMock()
    mock_executor.execute = _stub_execute

    import soothe.sloop.stations.execute.execute as mod

    monkeypatch.setattr(mod, "Executor", MagicMock(return_value=mock_executor))
    return await node_execute(ctx, {})


@pytest.mark.asyncio
async def test_park_persists_sibling_outcomes_to_ce(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finished siblings must be completed/failed in CE when the wave parks.

    Regression for loop 3c5c: SKW-01..04 finished before SKW-05's ask_user
    parked the goal, but their outcomes never reached CE (record_iteration
    skipped), so the resumed wave re-executed all five steps.
    """
    ce = _make_ce()
    goal = GoalNode(description="test goal")
    ce._dag.add_goal(goal)
    await ce.add_steps(
        goal.id,
        [
            StepNode(id="A-01", description="sibling success"),
            StepNode(id="A-02", description="sibling failure"),
            StepNode(id="A-03", description="paused step"),
        ],
    )
    # Dispatch activates steps before the wave runs (executor calls
    # activate_step); mirror that so statuses match the real park scenario.
    for sid in ("A-01", "A-02", "A-03"):
        await ce.activate_step(goal.id, sid)

    decision = AgentDecision(
        type="execute_steps",
        steps=[
            StepAction(id="A-01", description="sibling success"),
            StepAction(id="A-02", description="sibling failure"),
            StepAction(id="A-03", description="paused step"),
        ],
        execution_mode="parallel",
    )
    records = [
        _make_record("A-01", success=True),
        _make_record("A-02", success=False, error="tool budget exhausted"),
    ]

    await _run_parked_wave(
        monkeypatch,
        ce=ce,
        goal=goal,
        decision=decision,
        records=records,
        paused_step_id="A-03",
    )

    persisted = await ce.get_goal(goal.id)
    assert persisted is not None
    statuses = {sid: node.status for sid, node in persisted.steps.nodes.items()}
    assert statuses["A-01"] == "completed"
    assert statuses["A-02"] == "failed"
    # The paused step must stay active so the resume ticket can re-enter it.
    assert statuses["A-03"] == "active"

    # Resumed wave must exclude the completed sibling but keep the failed
    # one retryable and the paused one resumable.
    loop_state = LoopState(
        goal="test goal", thread_id="thread-1", workspace=None, iteration=0, max_iterations=10
    )
    loop_state.bind_ce(ce, goal.id)
    ready = decision.get_ready_steps(loop_state.dependency_completion_ids())
    ready_ids = {s.id for s in ready}
    assert "A-01" not in ready_ids
    assert "A-02" in ready_ids
    assert "A-03" in ready_ids


@pytest.mark.asyncio
async def test_park_skips_decompose_parent_outcomes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A step that queued a decompose proposal must stay active at park.

    RECONCILE owns the `decomposed` transition; completing it here would
    fight the proposal commit and re-dispatch the parent on resume.
    """
    ce = _make_ce()
    goal = GoalNode(description="test goal")
    ce._dag.add_goal(goal)
    await ce.add_steps(
        goal.id,
        [
            StepNode(id="B-01", description="decomposing parent"),
            StepNode(id="B-02", description="paused step"),
        ],
    )
    for sid in ("B-01", "B-02"):
        await ce.activate_step(goal.id, sid)

    decision = AgentDecision(
        type="execute_steps",
        steps=[
            StepAction(id="B-01", description="decomposing parent"),
            StepAction(id="B-02", description="paused step"),
        ],
        execution_mode="parallel",
    )
    records = [_make_record("B-01", success=True)]

    # A decompose proposal for B-01 was hoisted to scratch (RFC-904).
    proposal = MagicMock()
    proposal.parent_step_id = "B-01"

    result = await _run_parked_wave(
        monkeypatch,
        ce=ce,
        goal=goal,
        decision=decision,
        records=records,
        paused_step_id="B-02",
        decompose_proposals=[proposal],
    )
    # Park path must return the relay projection (routing to await_user).
    assert "relay_state" in result

    persisted = await ce.get_goal(goal.id)
    assert persisted is not None
    statuses = {sid: node.status for sid, node in persisted.steps.nodes.items()}
    assert statuses["B-01"] == "active"
    assert statuses["B-02"] == "active"


@pytest.mark.asyncio
async def test_park_persistence_failure_is_non_fatal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A broken CE must not block the park path — the relay projection still
    routes the graph to await_clarification."""
    ce = _make_ce()
    goal = GoalNode(description="test goal")
    ce._dag.add_goal(goal)
    await ce.add_steps(goal.id, [StepNode(id="C-01", description="sibling")])

    decision = AgentDecision(
        type="execute_steps",
        steps=[
            StepAction(id="C-01", description="sibling"),
            StepAction(id="C-02", description="paused step"),
        ],
        execution_mode="parallel",
    )
    records = [_make_record("C-01", success=True)]

    # Break complete_step after the goal exists so the park path hits it.
    async def _boom(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("CE write failed")

    monkeypatch.setattr(ce, "complete_step", _boom)

    result = await _run_parked_wave(
        monkeypatch,
        ce=ce,
        goal=goal,
        decision=decision,
        records=records,
        paused_step_id="C-02",
    )

    assert "relay_state" in result


@pytest.mark.asyncio
async def test_park_without_ce_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    """No CE bound → park path returns the relay projection unchanged."""
    decision = AgentDecision(
        type="execute_steps",
        steps=[
            StepAction(id="D-01", description="sibling"),
            StepAction(id="D-02", description="paused step"),
        ],
        execution_mode="parallel",
    )
    records = [_make_record("D-01", success=True)]

    result = await _run_parked_wave(
        monkeypatch,
        ce=None,
        goal=None,
        decision=decision,
        records=records,
        paused_step_id="D-02",
    )

    assert "relay_state" in result
