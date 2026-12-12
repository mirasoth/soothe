"""Ledger updates from ``goal_completion`` node."""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk

from soothe.context import StepPlanManagerAdapter
from soothe.context.engine import ContextEngine
from soothe.context.models import GoalNode
from soothe.context.planning_models import CompletionStrategy
from soothe.context.store_sqlite import SqliteContextPersistence
from soothe.sloop.engine.completion.synthesis import SynthesisGenerator
from soothe.sloop.orchestrator.runtime_context import LoopPhaseScratch, LoopRuntimeContext
from soothe.sloop.state.schemas import FollowOn, LoopState, PlanResult
from soothe.sloop.stations.completion.finalize import node_goal_completion
from soothe.sloop.utils.messages import LoopAIMessage, LoopHumanMessage


def _make_ce() -> ContextEngine:
    """Create a ContextEngine with sqlite :memory: backend for tests."""
    return ContextEngine(
        persistence=SqliteContextPersistence(loop_id="test", db_path=Path(":memory:"))
    )


def _ctx(
    *,
    loop_state: LoopState,
    plan_manager: StepPlanManagerAdapter,
    strange_loop: Mock,
    state_manager: Mock,
    plan_result: PlanResult,
    ce: ContextEngine,
    goal: GoalNode,
) -> LoopRuntimeContext:
    scratch = LoopPhaseScratch(plan_result=plan_result, iteration_perf_start=None)
    return LoopRuntimeContext(
        strange_loop=strange_loop,
        state_manager=state_manager,
        plan_manager=plan_manager,
        checkpoint=Mock(),
        goal_record=Mock(goal_id="g1"),
        continue_loop_mode=False,
        recovery_valid_resume=False,
        loop_state=loop_state,
        emit=AsyncMock(),
        scratch=scratch,
        ce=ce,
        ce_goal_id=goal.id,
    )


@pytest.mark.asyncio
async def test_synthesize_appends_goal_completion_ledger_pair() -> None:
    ce = _make_ce()
    loop_state = LoopState(goal="do thing", thread_id="thr-1")
    goal = GoalNode(description="do thing")
    ce._dag.add_goal(goal)
    loop_state.bind_ce(ce, goal.id)
    plan_result = PlanResult(status="done", goal_progress="complete", require_goal_completion=True)
    pm = StepPlanManagerAdapter(subengine=ce.planning.step, goal_id=goal.id)
    pm.determine_completion_strategy = Mock(return_value=CompletionStrategy.SYNTHESIZE)

    strange_loop = Mock()
    strange_loop.loop_planner = Mock()
    strange_loop.loop_planner._model = Mock()
    strange_loop.core_agent = Mock()

    sm = Mock()
    sm.record_iteration = AsyncMock()
    sm.finalize_goal = AsyncMock()

    async def fake_gen(self, goal, state, *, fallback_text=None):  # noqa: ARG002
        yield ((), "messages", (AIMessage(content="final synth body"), {}))

    ctx = _ctx(
        loop_state=loop_state,
        plan_manager=pm,
        strange_loop=strange_loop,
        state_manager=sm,
        plan_result=plan_result,
        ce=ce,
        goal=goal,
    )

    with patch.object(SynthesisGenerator, "generate_synthesis", fake_gen):
        await node_goal_completion(ctx, {})

    # JIU-02: ledger pair is appended by a fire-and-forget background task.
    if ctx.ledger_reconciliation_task is not None:
        await ctx.ledger_reconciliation_task

    completed_payload = next(
        (c.args[1] for c in ctx.emit.await_args_list if c.args and c.args[0] == "completed"),
        None,
    )
    assert completed_payload is not None
    assert completed_payload.get("skip_goal_completion_wire_duplicate") is True

    lm = loop_state.loop_messages
    assert len(lm) == 2
    assert isinstance(lm[0], LoopHumanMessage)
    assert lm[0].phase == "goal_completion"
    assert isinstance(lm[1], LoopAIMessage)
    assert lm[1].phase == "goal_completion"
    assert lm[1].content == "final synth body"
    assert lm[1].iteration == 0


@pytest.mark.asyncio
async def test_goal_completion_logs_planning_dag_at_info(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When the unified DAG has nodes, goal completion logs it (not user output)."""
    from soothe.sloop.state.schemas import AgentDecision, StepAction, StepExecutionRecord

    caplog.set_level(logging.INFO)
    ce = _make_ce()
    loop_state = LoopState(goal="goal txt", thread_id="thr-dag")
    goal = GoalNode(description="goal txt")
    ce._dag.add_goal(goal)
    loop_state.bind_ce(ce, goal.id)
    decision = AgentDecision(
        type="execute_steps",
        steps=[StepAction(id="ABC-01", description="One thing", dependencies=None)],
        execution_mode="parallel",
    )
    plan_result = PlanResult(
        status="done",
        goal_progress="complete",
        require_goal_completion=True,
        decision=decision,
    )
    pm = StepPlanManagerAdapter(subengine=ce.planning.step, goal_id=goal.id)
    pm.ingest_plan(plan_result, "ABC", 1)
    pm.record_step_outcomes(
        [
            StepExecutionRecord(
                step_id="ABC-01",
                success=True,
                outcome={},
                error=None,
                duration_ms=1,
                thread_id="thr-dag",
            )
        ]
    )
    pm.determine_completion_strategy = Mock(return_value=CompletionStrategy.SYNTHESIZE)

    strange_loop = Mock()
    strange_loop.loop_planner = Mock()
    strange_loop.loop_planner._model = Mock()
    strange_loop.core_agent = Mock()

    sm = Mock()
    sm.record_iteration = AsyncMock()
    sm.finalize_goal = AsyncMock()

    async def fake_gen(self, goal, state, *, fallback_text=None):  # noqa: ARG002
        yield ((), "messages", (AIMessage(content="synth only"), {}))

    ctx = _ctx(
        loop_state=loop_state,
        plan_manager=pm,
        strange_loop=strange_loop,
        state_manager=sm,
        plan_result=plan_result,
        ce=ce,
        goal=goal,
    )

    with patch.object(SynthesisGenerator, "generate_synthesis", fake_gen):
        await node_goal_completion(ctx, {})

    # JIU-02: drain ledger reconciliation background task.
    if ctx.ledger_reconciliation_task is not None:
        await ctx.ledger_reconciliation_task

    assert "Planning DAG at goal end" in caplog.text
    assert "ABC-01" in caplog.text
    lm = loop_state.loop_messages
    assert len(lm) == 2
    assert lm[1].content == "synth only"


@pytest.mark.asyncio
async def test_goal_completion_dag_reflects_finalized_goal_status(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The completion DAG log should reflect post-finalize CE goal status."""
    caplog.set_level(logging.INFO)
    ce = _make_ce()
    loop_state = LoopState(goal="count all file types", thread_id="thr-status")
    goal = GoalNode(description="count all file types", status="active")
    ce._dag.add_goal(goal)
    loop_state.bind_ce(ce, goal.id)
    plan_result = PlanResult(status="done", goal_progress="complete", require_goal_completion=True)
    pm = StepPlanManagerAdapter(subengine=ce.planning.step, goal_id=goal.id)
    pm.determine_completion_strategy = Mock(return_value=CompletionStrategy.SYNTHESIZE)
    status_when_reported: dict[str, str | None] = {"value": None}

    def fake_report() -> str:
        status_when_reported["value"] = ce.get_goal_sync(goal.id).status
        return "Mock DAG report"

    pm.format_completion_dag_report = Mock(side_effect=fake_report)

    strange_loop = Mock()
    strange_loop.loop_planner = Mock()
    strange_loop.loop_planner._model = Mock()
    strange_loop.core_agent = Mock()

    sm = Mock()
    sm.record_iteration = AsyncMock()
    sm.finalize_goal = AsyncMock()

    async def fake_gen(self, goal, state, *, fallback_text=None):  # noqa: ARG002
        yield ((), "messages", (AIMessage(content="done"), {}))

    ctx = _ctx(
        loop_state=loop_state,
        plan_manager=pm,
        strange_loop=strange_loop,
        state_manager=sm,
        plan_result=plan_result,
        ce=ce,
        goal=goal,
    )

    with patch.object(SynthesisGenerator, "generate_synthesis", fake_gen):
        await node_goal_completion(ctx, {})

    # JIU-02: drain ledger reconciliation background task.
    if ctx.ledger_reconciliation_task is not None:
        await ctx.ledger_reconciliation_task

    assert "Planning DAG at goal end" in caplog.text
    assert "Mock DAG report" in caplog.text
    assert status_when_reported["value"] == "completed"


@pytest.mark.asyncio
async def test_ledger_direct_appends_goal_completion_ledger_pair() -> None:
    ce = _make_ce()
    loop_state = LoopState(goal="g", thread_id="thr-1")
    goal = GoalNode(description="g")
    ce._dag.add_goal(goal)
    loop_state.bind_ce(ce, goal.id)
    ce.ledger.record_message(
        LoopHumanMessage(
            content="Execute: x",
            thread_id="thr-1",
            iteration=0,
            phase="execute_step",
        ),
        phase="execute_step",
    )
    ce.ledger.record_message(
        LoopAIMessage(
            content="already the answer",
            thread_id="thr-1",
            iteration=0,
            phase="execute_step",
        ),
        phase="execute_step",
    )
    plan_result = PlanResult(status="done", goal_progress="complete", require_goal_completion=False)
    pm = StepPlanManagerAdapter(subengine=ce.planning.step, goal_id=goal.id)
    pm.determine_completion_strategy = Mock(return_value=CompletionStrategy.LEDGER_DIRECT)

    strange_loop = Mock()
    strange_loop.loop_planner = Mock()
    strange_loop.loop_planner._model = Mock()
    strange_loop.core_agent = Mock()

    sm = Mock()
    sm.record_iteration = AsyncMock()
    sm.finalize_goal = AsyncMock()

    ctx = _ctx(
        loop_state=loop_state,
        plan_manager=pm,
        strange_loop=strange_loop,
        state_manager=sm,
        plan_result=plan_result,
        ce=ce,
        goal=goal,
    )

    with patch(
        "soothe.sloop.engine.completion.report_validation_typesafe.validate_report_typesafe",
        AsyncMock(return_value=True),
    ):
        await node_goal_completion(ctx, {})

    # JIU-02: drain ledger reconciliation background task.
    if ctx.ledger_reconciliation_task is not None:
        await ctx.ledger_reconciliation_task

    completed_payload = next(
        (c.args[1] for c in ctx.emit.await_args_list if c.args and c.args[0] == "completed"),
        None,
    )
    assert completed_payload is not None
    assert completed_payload.get("skip_goal_completion_wire_duplicate") is False

    lm = loop_state.loop_messages
    assert len(lm) == 4
    assert lm[1].phase == "execute_step"
    assert lm[1].content == "already the answer"
    assert isinstance(lm[2], LoopHumanMessage)
    assert lm[2].phase == "goal_completion"
    assert isinstance(lm[3], LoopAIMessage)
    assert lm[3].phase == "goal_completion"
    assert lm[3].content == "already the answer"


@pytest.mark.asyncio
async def test_ledger_direct_untrusted_validation_falls_back_to_synthesis() -> None:
    """unavailable/untrusted report verdict -> synthesize, not passthrough."""
    ce = _make_ce()
    loop_state = LoopState(goal="g", thread_id="thr-1")
    goal = GoalNode(description="g")
    ce._dag.add_goal(goal)
    loop_state.bind_ce(ce, goal.id)
    ce.ledger.record_message(
        LoopHumanMessage(
            content="Execute: x",
            thread_id="thr-1",
            iteration=0,
            phase="execute_step",
        ),
        phase="execute_step",
    )
    ce.ledger.record_message(
        LoopAIMessage(
            content="raw step output",
            thread_id="thr-1",
            iteration=0,
            phase="execute_step",
        ),
        phase="execute_step",
    )
    plan_result = PlanResult(status="done", goal_progress="complete", require_goal_completion=False)
    pm = StepPlanManagerAdapter(subengine=ce.planning.step, goal_id=goal.id)
    pm.determine_completion_strategy = Mock(return_value=CompletionStrategy.LEDGER_DIRECT)

    strange_loop = Mock()
    strange_loop.loop_planner = Mock()
    strange_loop.loop_planner._model = Mock()
    strange_loop.core_agent = Mock()

    sm = Mock()
    sm.record_iteration = AsyncMock()
    sm.finalize_goal = AsyncMock()

    ctx = _ctx(
        loop_state=loop_state,
        plan_manager=pm,
        strange_loop=strange_loop,
        state_manager=sm,
        plan_result=plan_result,
        ce=ce,
        goal=goal,
    )

    async def fake_gen(self, _goal: str, _state: LoopState, *, fallback_text=None):  # noqa: ARG002
        yield ((), "messages", (AIMessage(content="clean synthesis"), {}))

    with (
        patch(
            "soothe.sloop.engine.completion.report_validation_typesafe.validate_report_typesafe",
            AsyncMock(return_value=None),
        ),
        patch.object(SynthesisGenerator, "generate_synthesis", fake_gen),
    ):
        await node_goal_completion(ctx, {})

    # JIU-02: drain ledger reconciliation background task.
    if ctx.ledger_reconciliation_task is not None:
        await ctx.ledger_reconciliation_task

    completed_payload = next(
        (c.args[1] for c in ctx.emit.await_args_list if c.args and c.args[0] == "completed"),
        None,
    )
    assert completed_payload is not None
    # Synthesis streamed the goal_completion phase, so the runner replay is skipped.
    assert completed_payload.get("skip_goal_completion_wire_duplicate") is True
    gc_ai = next(
        m
        for m in loop_state.loop_messages
        if getattr(m, "phase", None) == "goal_completion" and isinstance(m, LoopAIMessage)
    )
    assert gc_ai.content == "clean synthesis"


@pytest.mark.asyncio
async def test_ledger_direct_invalid_validation_passes_report_as_synthesis_fallback() -> None:
    """The validation-rejected report rides along as the synthesis stall fallback."""
    ce = _make_ce()
    loop_state = LoopState(goal="g", thread_id="thr-1")
    goal = GoalNode(description="g")
    ce._dag.add_goal(goal)
    loop_state.bind_ce(ce, goal.id)
    ce.ledger.record_message(
        LoopHumanMessage(
            content="Execute: x",
            thread_id="thr-1",
            iteration=0,
            phase="execute_step",
        ),
        phase="execute_step",
    )
    ce.ledger.record_message(
        LoopAIMessage(
            content="raw step output",
            thread_id="thr-1",
            iteration=0,
            phase="execute_step",
        ),
        phase="execute_step",
    )
    plan_result = PlanResult(status="done", goal_progress="complete", require_goal_completion=False)
    pm = StepPlanManagerAdapter(subengine=ce.planning.step, goal_id=goal.id)
    pm.determine_completion_strategy = Mock(return_value=CompletionStrategy.LEDGER_DIRECT)

    strange_loop = Mock()
    strange_loop.loop_planner = Mock()
    strange_loop.loop_planner._model = Mock()
    strange_loop.core_agent = Mock()

    sm = Mock()
    sm.record_iteration = AsyncMock()
    sm.finalize_goal = AsyncMock()

    ctx = _ctx(
        loop_state=loop_state,
        plan_manager=pm,
        strange_loop=strange_loop,
        state_manager=sm,
        plan_result=plan_result,
        ce=ce,
        goal=goal,
    )

    captured: dict = {}

    async def fake_gen(self, _goal: str, _state: LoopState, *, fallback_text=None):  # noqa: ARG002
        captured["fallback_text"] = fallback_text
        yield ((), "messages", (AIMessage(content="clean synthesis"), {}))

    with (
        patch(
            "soothe.sloop.engine.completion.report_validation_typesafe.validate_report_typesafe",
            AsyncMock(return_value=False),
        ),
        patch.object(SynthesisGenerator, "generate_synthesis", fake_gen),
    ):
        await node_goal_completion(ctx, {})

    if ctx.ledger_reconciliation_task is not None:
        await ctx.ledger_reconciliation_task

    assert captured["fallback_text"] == "raw step output"


@pytest.mark.asyncio
async def test_ledger_direct_empty_last_hop_blob_never_reaches_wire() -> None:
    """Empty last-hop finalize path (loop f326 regression).

    When the executor resolves ledger AI content from accumulated output
    (empty last hop after tool results), the narration+report blob seeded
    into the ledger must not be replayed as the goal report: an untrusted
    validation verdict routes it to synthesis."""
    ce = _make_ce()
    loop_state = LoopState(goal="analyze veritas arch", thread_id="thr-1")
    goal = GoalNode(description="analyze veritas arch")
    ce._dag.add_goal(goal)
    loop_state.bind_ce(ce, goal.id)
    blob = (
        'I\'ll analyze "veritas arch" — let me first explore the workspace.'
        "I found the veritas subagent. Let me read all its files."
        "# Veritas Architecture Analysis\n\nFull report body."
    )
    ce.ledger.record_message(
        LoopHumanMessage(
            content="Execute: analyze veritas arch",
            thread_id="thr-1",
            iteration=0,
            phase="execute_step",
        ),
        phase="execute_step",
    )
    ce.ledger.record_message(
        LoopAIMessage(
            content=blob,
            thread_id="thr-1",
            iteration=0,
            phase="execute_step",
        ),
        phase="execute_step",
    )
    plan_result = PlanResult(status="done", goal_progress="complete", require_goal_completion=False)
    pm = StepPlanManagerAdapter(subengine=ce.planning.step, goal_id=goal.id)
    pm.determine_completion_strategy = Mock(return_value=CompletionStrategy.LEDGER_DIRECT)

    strange_loop = Mock()
    strange_loop.loop_planner = Mock()
    strange_loop.loop_planner._model = Mock()
    strange_loop.core_agent = Mock()

    sm = Mock()
    sm.record_iteration = AsyncMock()
    sm.finalize_goal = AsyncMock()

    ctx = _ctx(
        loop_state=loop_state,
        plan_manager=pm,
        strange_loop=strange_loop,
        state_manager=sm,
        plan_result=plan_result,
        ce=ce,
        goal=goal,
    )

    async def fake_gen(self, _goal: str, _state: LoopState, *, fallback_text=None):  # noqa: ARG002
        yield ((), "messages", (AIMessage(content="clean synthesis"), {}))

    with (
        patch(
            "soothe.sloop.engine.completion.report_validation_typesafe.validate_report_typesafe",
            AsyncMock(return_value=None),
        ),
        patch.object(SynthesisGenerator, "generate_synthesis", fake_gen),
    ):
        await node_goal_completion(ctx, {})

    # JIU-02: drain ledger reconciliation background task.
    if ctx.ledger_reconciliation_task is not None:
        await ctx.ledger_reconciliation_task

    completed_payload = next(
        (c.args[1] for c in ctx.emit.await_args_list if c.args and c.args[0] == "completed"),
        None,
    )
    assert completed_payload is not None
    assert completed_payload.get("skip_goal_completion_wire_duplicate") is True
    assert completed_payload["result"].full_output == "clean synthesis"
    assert "I'll analyze" not in completed_payload["result"].full_output
    gc_ai = next(
        m
        for m in loop_state.loop_messages
        if getattr(m, "phase", None) == "goal_completion" and isinstance(m, LoopAIMessage)
    )
    assert gc_ai.content == "clean synthesis"


@pytest.mark.asyncio
async def test_ledger_direct_passes_prior_output_from_step_outcome() -> None:
    """The validator receives the step's prior-hop text from CE execution.outcome."""
    from soothe.context.models import StepExecution, StepNode

    ce = _make_ce()
    loop_state = LoopState(goal="g", thread_id="thr-1")
    goal = GoalNode(description="g")
    ce._dag.add_goal(goal)
    loop_state.bind_ce(ce, goal.id)
    await ce.add_step(goal.id, StepNode(id="S1", description="g"))
    await ce.complete_step(
        goal.id,
        "S1",
        StepExecution(
            tool_call_count=43, outcome={"prior_ai_output": "Full report delivered earlier."}
        ),
    )
    ce.ledger.record_message(
        LoopAIMessage(
            content="Analysis delivered above. In short: done.",
            thread_id="thr-1",
            iteration=0,
            phase="execute_step",
        ),
        phase="execute_step",
    )
    plan_result = PlanResult(status="done", goal_progress="complete", require_goal_completion=False)
    pm = StepPlanManagerAdapter(subengine=ce.planning.step, goal_id=goal.id)
    pm.determine_completion_strategy = Mock(return_value=CompletionStrategy.LEDGER_DIRECT)

    strange_loop = Mock()
    strange_loop.loop_planner = Mock()
    strange_loop.loop_planner._model = Mock()
    strange_loop.core_agent = Mock()

    sm = Mock()
    sm.record_iteration = AsyncMock()
    sm.finalize_goal = AsyncMock()

    ctx = _ctx(
        loop_state=loop_state,
        plan_manager=pm,
        strange_loop=strange_loop,
        state_manager=sm,
        plan_result=plan_result,
        ce=ce,
        goal=goal,
    )

    validator = AsyncMock(return_value=True)
    with patch(
        "soothe.sloop.engine.completion.report_validation_typesafe.validate_report_typesafe",
        validator,
    ):
        await node_goal_completion(ctx, {})

    assert validator.await_count == 1
    assert validator.await_args.kwargs["prior_output"] == "Full report delivered earlier."


@pytest.mark.asyncio
async def test_empty_ledger_direct_falls_back_to_synthesis() -> None:
    """When ledger_direct has no execute AI text, goal completion synthesizes instead."""
    ce = _make_ce()
    loop_state = LoopState(goal="world cup stage", thread_id="thr-1")
    goal = GoalNode(description="world cup stage")
    ce._dag.add_goal(goal)
    loop_state.bind_ce(ce, goal.id)
    plan_result = PlanResult(status="done", goal_progress="complete", require_goal_completion=False)
    pm = StepPlanManagerAdapter(subengine=ce.planning.step, goal_id=goal.id)
    pm.determine_completion_strategy = Mock(return_value=CompletionStrategy.LEDGER_DIRECT)

    strange_loop = Mock()
    strange_loop.loop_planner = Mock()
    strange_loop.loop_planner._model = Mock()
    strange_loop.core_agent = Mock()

    sm = Mock()
    sm.record_iteration = AsyncMock()
    sm.finalize_goal = AsyncMock()

    ctx = _ctx(
        loop_state=loop_state,
        plan_manager=pm,
        strange_loop=strange_loop,
        state_manager=sm,
        plan_result=plan_result,
        ce=ce,
        goal=goal,
    )

    async def fake_gen(self, _goal: str, _state: LoopState, *, fallback_text=None):  # noqa: ARG002
        yield ((), "messages", (AIMessage(content="Synthesized World Cup update."), {}))

    with patch.object(SynthesisGenerator, "generate_synthesis", fake_gen):
        await node_goal_completion(ctx, {})

    # JIU-02: drain ledger reconciliation background task.
    if ctx.ledger_reconciliation_task is not None:
        await ctx.ledger_reconciliation_task

    gc_ai = next(
        m
        for m in loop_state.loop_messages
        if getattr(m, "phase", None) == "goal_completion" and isinstance(m, LoopAIMessage)
    )
    assert gc_ai.content == "Synthesized World Cup update."
    stream_events = [c.args[0] for c in ctx.emit.await_args_list if c.args[0] == "stream_event"]
    assert stream_events


@pytest.mark.asyncio
async def test_minimal_intake_ledger_direct_uses_synthesis_prompt_as_human() -> None:
    """Trivial goals use the same synthesis ledger prompt as all complexities."""

    ce = _make_ce()
    loop_state = LoopState(goal="what time is it", thread_id="loop-1")
    loop_state.goal_user_submission = "what time is it"
    goal = GoalNode(description="what time is it")
    ce._dag.add_goal(goal)
    loop_state.bind_ce(ce, goal.id)
    ce.ledger.record_message(
        LoopAIMessage(
            content="It is 3 PM.",
            thread_id="loop-1__step_01",
            iteration=0,
            phase="execute_step",
        ),
        phase="execute_step",
    )
    plan_result = PlanResult(
        status="done",
        goal_progress="complete",
        require_goal_completion=False,
        terminal_after_execute=True,
    )
    pm = StepPlanManagerAdapter(subengine=ce.planning.step, goal_id=goal.id)
    pm.determine_completion_strategy = Mock(return_value=CompletionStrategy.LEDGER_DIRECT)

    strange_loop = Mock()
    strange_loop.loop_planner = Mock()
    strange_loop.loop_planner._model = Mock()
    strange_loop.core_agent = Mock()

    sm = Mock()
    sm.record_iteration = AsyncMock()
    sm.finalize_goal = AsyncMock()

    ctx = _ctx(
        loop_state=loop_state,
        plan_manager=pm,
        strange_loop=strange_loop,
        state_manager=sm,
        plan_result=plan_result,
        ce=ce,
        goal=goal,
    )

    with patch(
        "soothe.sloop.engine.completion.report_validation_typesafe.validate_report_typesafe",
        AsyncMock(return_value=True),
    ):
        await node_goal_completion(ctx, {})

    # JIU-02: drain ledger reconciliation background task.
    if ctx.ledger_reconciliation_task is not None:
        await ctx.ledger_reconciliation_task

    lm = loop_state.loop_messages
    gc_human = next(
        m
        for m in lm
        if getattr(m, "phase", None) == "goal_completion" and isinstance(m, LoopHumanMessage)
    )
    gc_ai = next(
        m
        for m in lm
        if getattr(m, "phase", None) == "goal_completion" and isinstance(m, LoopAIMessage)
    )
    # Trivial no longer substitutes the raw user submission; it uses the same
    # synthesis ledger prompt as all task complexities (minimal skips Eval at
    # ROOT_EVAL; simple uses an LLM decision; complex runs the structural gate).
    assert "Produce the final user-facing response" in gc_human.content
    assert gc_ai.content == "It is 3 PM."


@pytest.mark.asyncio
async def test_synthesis_fallback_sets_skip_replay_false() -> None:
    """Empty synthesis stream uses fallback summary and emits wire replay."""
    ce = _make_ce()
    loop_state = LoopState(goal="g", thread_id="thr-1")
    goal = GoalNode(description="g")
    ce._dag.add_goal(goal)
    loop_state.bind_ce(ce, goal.id)
    plan_result = PlanResult(status="done", goal_progress="complete", require_goal_completion=False)
    pm = StepPlanManagerAdapter(subengine=ce.planning.step, goal_id=goal.id)
    pm.determine_completion_strategy = Mock(return_value=CompletionStrategy.SYNTHESIZE)

    strange_loop = Mock()
    strange_loop.loop_planner = Mock()
    strange_loop.loop_planner._model = Mock()
    strange_loop.core_agent = Mock()

    sm = Mock()
    sm.record_iteration = AsyncMock()
    sm.finalize_goal = AsyncMock()

    ctx = _ctx(
        loop_state=loop_state,
        plan_manager=pm,
        strange_loop=strange_loop,
        state_manager=sm,
        plan_result=plan_result,
        ce=ce,
        goal=goal,
    )

    async def empty_gen(self, _goal: str, _state: LoopState, *, fallback_text=None):  # noqa: ARG002
        if False:
            yield None

    with (
        patch(
            "soothe.sloop.stations.completion.finalize.generate_user_fallback_summary",
            return_value="fallback summary body",
        ),
        patch.object(SynthesisGenerator, "generate_synthesis", empty_gen),
    ):
        await node_goal_completion(ctx, {})

    # JIU-02: drain ledger reconciliation background task.
    if ctx.ledger_reconciliation_task is not None:
        await ctx.ledger_reconciliation_task

    completed_payload = next(
        (c.args[1] for c in ctx.emit.await_args_list if c.args and c.args[0] == "completed"),
        None,
    )
    assert completed_payload is not None
    assert completed_payload.get("skip_goal_completion_wire_duplicate") is False


@pytest.mark.asyncio
async def test_ledger_direct_filters_out_planning_messages_for_final_output() -> None:
    ce = _make_ce()
    loop_state = LoopState(goal="g", thread_id="thr-1")
    goal = GoalNode(description="g")
    ce._dag.add_goal(goal)
    loop_state.bind_ce(ce, goal.id)
    ce.ledger.record_message(
        LoopHumanMessage(
            content="Execute: x",
            thread_id="thr-1",
            iteration=0,
            phase="execute_step",
        ),
        phase="execute_step",
    )
    ce.ledger.record_message(
        LoopAIMessage(
            content="execute answer",
            thread_id="thr-1",
            iteration=0,
            phase="execute_step",
        ),
        phase="execute_step",
    )
    ce.ledger.record_message(
        LoopHumanMessage(
            content="Assess if done",
            thread_id="thr-1",
            iteration=0,
            phase="plan_assess",
        ),
        phase="plan_assess",
    )
    ce.ledger.record_message(
        LoopAIMessage(
            content="status=done",
            thread_id="thr-1",
            iteration=0,
            phase="plan_assess",
        ),
        phase="plan_assess",
    )
    ce.ledger.record_message(
        LoopHumanMessage(
            content="Generate final structure",
            thread_id="thr-1",
            iteration=0,
            phase="plan_generate",
        ),
        phase="plan_generate",
    )
    ce.ledger.record_message(
        LoopAIMessage(
            content="planner generated text",
            thread_id="thr-1",
            iteration=0,
            phase="plan_generate",
        ),
        phase="plan_generate",
    )
    plan_result = PlanResult(status="done", goal_progress="complete", require_goal_completion=False)
    pm = StepPlanManagerAdapter(subengine=ce.planning.step, goal_id=goal.id)
    pm.determine_completion_strategy = Mock(return_value=CompletionStrategy.LEDGER_DIRECT)

    strange_loop = Mock()
    strange_loop.loop_planner = Mock()
    strange_loop.loop_planner._model = Mock()
    strange_loop.core_agent = Mock()

    sm = Mock()
    sm.record_iteration = AsyncMock()
    sm.finalize_goal = AsyncMock()

    ctx = _ctx(
        loop_state=loop_state,
        plan_manager=pm,
        strange_loop=strange_loop,
        state_manager=sm,
        plan_result=plan_result,
        ce=ce,
        goal=goal,
    )

    with patch(
        "soothe.sloop.engine.completion.report_validation_typesafe.validate_report_typesafe",
        AsyncMock(return_value=True),
    ):
        await node_goal_completion(ctx, {})

    # JIU-02: drain ledger reconciliation background task.
    if ctx.ledger_reconciliation_task is not None:
        await ctx.ledger_reconciliation_task

    completed_payload = next(
        (c.args[1] for c in ctx.emit.await_args_list if c.args and c.args[0] == "completed"),
        None,
    )
    assert completed_payload is not None
    assert completed_payload["result"].full_output == "execute answer"


@pytest.mark.asyncio
async def test_goal_completion_emits_finalize_phase_status() -> None:
    ce = _make_ce()
    loop_state = LoopState(goal="g", thread_id="thr-phase")
    goal = GoalNode(description="g")
    ce._dag.add_goal(goal)
    loop_state.bind_ce(ce, goal.id)
    # Add ledger content for LEDGER_DIRECT to work without synthesis fallback
    ce.ledger.record_message(
        LoopAIMessage(content="done answer", thread_id="thr-phase", phase="execute_step"),
        phase="execute_step",
    )
    plan_result = PlanResult(status="done", goal_progress="complete", require_goal_completion=False)
    pm = StepPlanManagerAdapter(subengine=ce.planning.step, goal_id=goal.id)
    pm.determine_completion_strategy = Mock(return_value=CompletionStrategy.LEDGER_DIRECT)

    strange_loop = Mock()
    strange_loop.loop_planner = Mock()
    strange_loop.loop_planner._model = Mock()
    strange_loop.core_agent = Mock()

    strange_loop._fast_llm = None  # Prevent synthesis LLM calls

    sm = Mock()
    sm.record_iteration = AsyncMock()
    sm.finalize_goal = AsyncMock()

    ctx = _ctx(
        loop_state=loop_state,
        plan_manager=pm,
        strange_loop=strange_loop,
        state_manager=sm,
        plan_result=plan_result,
        ce=ce,
        goal=goal,
    )

    with patch(
        "soothe.sloop.engine.completion.report_validation_typesafe.validate_report_typesafe",
        AsyncMock(return_value=True),
    ):
        await node_goal_completion(ctx, {})

    # JIU-02: drain ledger reconciliation background task.
    if ctx.ledger_reconciliation_task is not None:
        await ctx.ledger_reconciliation_task

    phase_emits = [
        c.args[1] for c in ctx.emit.await_args_list if c.args and c.args[0] == "plan_phase_status"
    ]
    assert phase_emits
    assert phase_emits[0]["label"] == "Finalizing goal"


@pytest.mark.asyncio
async def test_plan_mode_approve_skips_summary() -> None:
    """Bug #5: plan-mode approve terminates the goal WITHOUT a synthesis summary.

    The plan body is already the terminal ledger entry (recorded by
    ``_record_plan_completion_ledger`` at plan-draft time); only the follow-on
    exec goal should produce a user-facing summary. So finalize must NOT run a
    synthesis stream, write a ``goal_completion`` ledger pair, or surface a
    ``full_output`` — but it must still emit ``completed`` carrying
    ``follow_on`` so the daemon enqueues the exec goal.
    """
    ce = _make_ce()
    loop_state = LoopState(goal="count one to five", thread_id="thr-plan")
    goal = GoalNode(description="count one to five")
    ce._dag.add_goal(goal)
    loop_state.bind_ce(ce, goal.id)
    # Pre-existing plan body + approve action in the ledger (as node_plan_review
    # would have recorded them before the approve reached finalize).
    ce.ledger.record_message(
        LoopAIMessage(
            content="## Plan: count\n1, 2, 3, 4, 5",
            thread_id="thr-plan",
            iteration=0,
            phase="goal_completion",
        ),
        phase="goal_completion",
    )
    ce.ledger.record_message(
        LoopAIMessage(
            content="Plan approved by operator.",
            thread_id="thr-plan",
            iteration=0,
            phase="goal_completion",
        ),
        phase="goal_completion",
    )
    plan_result = PlanResult(
        status="done",
        goal_progress="complete",
        require_goal_completion=False,
        full_output="## Plan: count\n1, 2, 3, 4, 5",
    )
    pm = StepPlanManagerAdapter(subengine=ce.planning.step, goal_id=goal.id)
    pm.determine_completion_strategy = Mock(return_value=CompletionStrategy.SYNTHESIZE)

    strange_loop = Mock()
    strange_loop.loop_planner = Mock()
    strange_loop.loop_planner._model = Mock()
    strange_loop.core_agent = Mock()
    strange_loop._fast_llm = Mock()  # would be invoked if synthesis ran

    sm = Mock()
    sm.record_iteration = AsyncMock()
    sm.finalize_goal = AsyncMock()

    ctx = _ctx(
        loop_state=loop_state,
        plan_manager=pm,
        strange_loop=strange_loop,
        state_manager=sm,
        plan_result=plan_result,
        ce=ce,
        goal=goal,
    )
    # follow_on is set only on plan-mode approve.
    ctx.scratch.follow_on = FollowOn(
        follow_on_id="fol_test000001",
        kind="exec",
        goal_prompt="count one to five",
        plan_path="/ws/.soothe/plans/p.md",
        confirmation="auto",
    )

    async def fail_gen(self, goal, state):  # noqa: ARG002
        raise AssertionError("plan-mode approve must not run synthesis")
        yield  # pragma: no cover - make this a generator

    with patch.object(SynthesisGenerator, "generate_synthesis", fail_gen):
        await node_goal_completion(ctx, {})

    # No synthesis stream events.
    stream_events = [
        c.args[0] for c in ctx.emit.await_args_list if c.args and c.args[0] == "stream_event"
    ]
    assert stream_events == []


@pytest.mark.asyncio
async def test_plan_mode_approve_withholds_follow_on_while_ce_goal_parked() -> None:
    """RFC-LOOP-031 D8: a goal parked on an unanswered ask must not hand off.

    The daemon would otherwise enqueue an exec goal while the original goal's
    question is still open.
    """
    ce = _make_ce()
    loop_state = LoopState(goal="count one to five", thread_id="thr-plan-parked")
    goal = GoalNode(description="count one to five")
    ce._dag.add_goal(goal)
    loop_state.bind_ce(ce, goal.id)
    plan_result = PlanResult(
        status="done",
        goal_progress="complete",
        require_goal_completion=False,
        full_output="## Plan: count",
    )
    pm = StepPlanManagerAdapter(subengine=ce.planning.step, goal_id=goal.id)
    pm.determine_completion_strategy = Mock(return_value=CompletionStrategy.SYNTHESIZE)

    strange_loop = Mock()
    strange_loop.loop_planner = Mock()
    strange_loop.loop_planner._model = Mock()
    strange_loop.core_agent = Mock()
    strange_loop._fast_llm = Mock()

    sm = Mock()
    sm.record_iteration = AsyncMock()
    sm.finalize_goal = AsyncMock()

    ctx = _ctx(
        loop_state=loop_state,
        plan_manager=pm,
        strange_loop=strange_loop,
        state_manager=sm,
        plan_result=plan_result,
        ce=ce,
        goal=goal,
    )
    ctx.scratch.follow_on = FollowOn(
        follow_on_id="fol_parked0001",
        kind="exec",
        goal_prompt="count one to five",
        plan_path="/ws/.soothe/plans/p.md",
        confirmation="auto",
    )
    # The CE goal is parked awaiting an unanswered clarification.
    ctx.ce.get_goal = AsyncMock(  # type: ignore[method-assign]
        return_value=SimpleNamespace(status="awaiting_clarification")
    )
    ctx.ce.finalize_goal = AsyncMock()  # type: ignore[method-assign]

    await node_goal_completion(ctx, {})

    completed_payload = next(
        (c.args[1] for c in ctx.emit.await_args_list if c.args and c.args[0] == "completed"),
        None,
    )
    assert completed_payload is not None
    assert completed_payload["result"].follow_on is None
    assert completed_payload["result"].full_output == ""
    assert completed_payload["result"].status == "done"
    assert completed_payload["skip_goal_completion_wire_duplicate"] is True

    # The park is held: the CE goal must stay resumable by the pending answer.
    ctx.ce.finalize_goal.assert_not_awaited()

    # The plan-mode approve path never appends a goal_completion pair, and the
    # withheld handoff must not leak one either.
    gc_ai = [
        m
        for m in loop_state.loop_messages
        if getattr(m, "phase", None) == "goal_completion" and isinstance(m, LoopAIMessage)
    ]
    assert gc_ai == []


@pytest.mark.asyncio
async def test_ledger_direct_bypasses_validation_for_single_verified_tool_leaf() -> None:
    """A trivial tool-backed goal keeps its step recap without a synthesis call."""
    from soothe.context.models import StepExecution, StepNode

    ce = _make_ce()
    loop_state = LoopState(goal="create a file", thread_id="thr-1")
    goal = GoalNode(description="create a file")
    ce._dag.add_goal(goal)
    loop_state.bind_ce(ce, goal.id)
    await ce.add_step(goal.id, StepNode(id="S1", description="create a file"))
    await ce.complete_step(
        goal.id,
        "S1",
        StepExecution(
            tool_call_count=1,
            output_messages=[
                {"role": "assistant", "content": "Created /tmp/appr-1.txt with hello dock"}
            ],
        ),
    )
    plan_result = PlanResult(status="done", goal_progress="complete", require_goal_completion=False)
    pm = StepPlanManagerAdapter(subengine=ce.planning.step, goal_id=goal.id)
    pm.determine_completion_strategy = Mock(return_value=CompletionStrategy.LEDGER_DIRECT)

    strange_loop = Mock()
    strange_loop.loop_planner = Mock()
    strange_loop.loop_planner._model = Mock()
    strange_loop.core_agent = Mock()

    sm = Mock()
    sm.record_iteration = AsyncMock()
    sm.finalize_goal = AsyncMock()
    sm.update_goal_tokens = AsyncMock()

    ctx = _ctx(
        loop_state=loop_state,
        plan_manager=pm,
        strange_loop=strange_loop,
        state_manager=sm,
        plan_result=plan_result,
        ce=ce,
        goal=goal,
    )

    validator = AsyncMock(return_value=False)
    with patch(
        "soothe.sloop.engine.completion.report_validation_typesafe.validate_report_typesafe",
        validator,
    ):
        await node_goal_completion(ctx, {})

    assert validator.await_count == 0
    completed_payload = next(
        (c.args[1] for c in ctx.emit.await_args_list if c.args and c.args[0] == "completed"),
        None,
    )
    assert completed_payload is not None
    assert completed_payload["result"].full_output == "Created /tmp/appr-1.txt with hello dock"
    assert completed_payload["skip_goal_completion_wire_duplicate"] is False


@pytest.mark.asyncio
async def test_synthesis_usage_reaches_terminal_token_total() -> None:
    """Provider usage on the synthesis stream reaches the checkpoint and wire event."""
    ce = _make_ce()
    loop_state = LoopState(goal="do thing", thread_id="thr-1")
    goal = GoalNode(description="do thing")
    ce._dag.add_goal(goal)
    loop_state.bind_ce(ce, goal.id)
    plan_result = PlanResult(status="done", goal_progress="complete", require_goal_completion=True)
    pm = StepPlanManagerAdapter(subengine=ce.planning.step, goal_id=goal.id)
    pm.determine_completion_strategy = Mock(return_value=CompletionStrategy.SYNTHESIZE)

    strange_loop = Mock()
    strange_loop.loop_planner = Mock()
    strange_loop.loop_planner._model = Mock()
    strange_loop.core_agent = Mock()

    sm = Mock()
    sm.record_iteration = AsyncMock()
    sm.finalize_goal = AsyncMock()
    sm.update_goal_tokens = AsyncMock()

    async def fake_gen(self, goal, state, *, fallback_text=None):  # noqa: ARG002
        yield ((), "messages", (AIMessage(content="final synth body"), {}))
        yield (
            (),
            "messages",
            (
                AIMessageChunk(
                    content="",
                    usage_metadata={
                        "input_tokens": 1000,
                        "output_tokens": 200,
                        "total_tokens": 1200,
                    },
                ),
                {},
            ),
        )

    ctx = _ctx(
        loop_state=loop_state,
        plan_manager=pm,
        strange_loop=strange_loop,
        state_manager=sm,
        plan_result=plan_result,
        ce=ce,
        goal=goal,
    )

    with patch.object(SynthesisGenerator, "generate_synthesis", fake_gen):
        await node_goal_completion(ctx, {})

    completed_payload = next(
        (c.args[1] for c in ctx.emit.await_args_list if c.args and c.args[0] == "completed"),
        None,
    )
    assert completed_payload is not None
    assert completed_payload["total_tokens_used"] == 1200
    assert loop_state.total_tokens_used == 1200
    sm.update_goal_tokens.assert_awaited_once()
    assert sm.update_goal_tokens.await_args.kwargs["total_tokens"] == 1200


@pytest.mark.asyncio
async def test_ask_completion_carries_user_confirmed_follow_on() -> None:
    """Unified follow-on ask producer: an ask completion parks a user-confirmed handoff.

    The handoff re-runs the original request in agent mode; the daemon parks it
    (confirmation="user") and the client follow-up bar decides. Agent-mode and
    plan-mode completions carry no ask handoff.
    """
    from soothe.context.models import StepExecution, StepNode

    ce = _make_ce()
    loop_state = LoopState(goal="diagnose the flaky test", thread_id="thr-ask")
    goal = GoalNode(description="diagnose the flaky test")
    ce._dag.add_goal(goal)
    loop_state.bind_ce(ce, goal.id)
    await ce.add_step(goal.id, StepNode(id="S1", description="diagnose the flaky test"))
    await ce.complete_step(
        goal.id,
        "S1",
        StepExecution(
            tool_call_count=1,
            output_messages=[
                {"role": "assistant", "content": "Diagnosis: the fixture leaks state."}
            ],
        ),
    )
    plan_result = PlanResult(
        status="done",
        goal_progress="complete",
        require_goal_completion=False,
        full_output="Diagnosis: the fixture leaks state.",
        evidence_summary="",
    )
    pm = StepPlanManagerAdapter(subengine=ce.planning.step, goal_id=goal.id)
    pm.determine_completion_strategy = Mock(return_value=CompletionStrategy.LEDGER_DIRECT)

    strange_loop = Mock()
    strange_loop.loop_planner = Mock()
    strange_loop.loop_planner._model = Mock()
    strange_loop.core_agent = Mock()

    sm = Mock()
    sm.record_iteration = AsyncMock()
    sm.finalize_goal = AsyncMock()
    sm.update_goal_tokens = AsyncMock()

    ctx = _ctx(
        loop_state=loop_state,
        plan_manager=pm,
        strange_loop=strange_loop,
        state_manager=sm,
        plan_result=plan_result,
        ce=ce,
        goal=goal,
    )

    await node_goal_completion(ctx, {"interaction_mode": "ask"})

    completed_payload = next(
        (c.args[1] for c in ctx.emit.await_args_list if c.args and c.args[0] == "completed"),
        None,
    )
    assert completed_payload is not None
    sig = completed_payload["result"].follow_on
    assert sig is not None
    assert sig.confirmation == "user"
    assert sig.kind == "exec"
    assert sig.origin_mode == "ask"
    assert sig.goal_prompt == "diagnose the flaky test"
    assert sig.plan_path is None
    assert sig.follow_on_id.startswith("fol_")


@pytest.mark.asyncio
async def test_agent_completion_carries_no_ask_follow_on() -> None:
    """Agent-mode completions do not mint a handoff — execution already ran."""
    from soothe.context.models import StepExecution, StepNode

    ce = _make_ce()
    loop_state = LoopState(goal="create a file", thread_id="thr-agent")
    goal = GoalNode(description="create a file")
    ce._dag.add_goal(goal)
    loop_state.bind_ce(ce, goal.id)
    await ce.add_step(goal.id, StepNode(id="S1", description="create a file"))
    await ce.complete_step(
        goal.id,
        "S1",
        StepExecution(
            tool_call_count=1,
            output_messages=[{"role": "assistant", "content": "created"}],
        ),
    )
    plan_result = PlanResult(status="done", goal_progress="complete", require_goal_completion=False)
    pm = StepPlanManagerAdapter(subengine=ce.planning.step, goal_id=goal.id)
    pm.determine_completion_strategy = Mock(return_value=CompletionStrategy.LEDGER_DIRECT)

    strange_loop = Mock()
    strange_loop.loop_planner = Mock()
    strange_loop.loop_planner._model = Mock()
    strange_loop.core_agent = Mock()

    sm = Mock()
    sm.record_iteration = AsyncMock()
    sm.finalize_goal = AsyncMock()
    sm.update_goal_tokens = AsyncMock()

    ctx = _ctx(
        loop_state=loop_state,
        plan_manager=pm,
        strange_loop=strange_loop,
        state_manager=sm,
        plan_result=plan_result,
        ce=ce,
        goal=goal,
    )

    await node_goal_completion(ctx, {})

    completed_payload = next(
        (c.args[1] for c in ctx.emit.await_args_list if c.args and c.args[0] == "completed"),
        None,
    )
    assert completed_payload is not None
    assert completed_payload["result"].follow_on is None
