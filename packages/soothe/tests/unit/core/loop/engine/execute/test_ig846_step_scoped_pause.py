"""IG-846: step-scoped clarification capture, resume, and dispatch filtering.

Loop 7e4b evidence: whenever any sibling parked a ticket at the shared relay
inbox head, every other finishing step was classified
``paused_by_clarification=True`` and became a zombie `active` step; the resume
payload / ticket were consumed by whichever step streamed first; and a step
with an unanswered ticket was re-dispatched, stacking duplicate interrupts.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from langgraph.errors import GraphInterrupt
from langgraph.types import Command, Interrupt

from soothe.sloop.clarification.detector import ClarificationDetector
from soothe.sloop.engine.execute.executor import Executor
from soothe.sloop.engine.execute.step_wave_types import (
    StepClarificationPause,
    StepExecutionRecord,
    StepResumeRouting,
    _StepCaptureState,
)
from soothe.sloop.relay.inbox import RelayInbox
from soothe.sloop.state.schemas import AgentDecision, StepAction

from ._pause_harness import (
    _approval_interrupt,
    _loop_config,
    _make_ce,
    _make_state,
    _make_step,
    _ok_tool_chunk,
    _sibling_entry,
    _view,
)


class _StatefulAgent:
    """Streams behavior keyed off the step description in the input envelope."""

    def __init__(self, *, pause_marker: str) -> None:
        self._pause_marker = pause_marker
        self.dispatch_count = 0
        self.inputs: list[Any] = []

    def execution_astream(self, *args: Any, **kwargs: Any) -> Any:
        payload = args[0] if args else {}
        text = ""
        if isinstance(payload, dict):
            for message in payload.get("messages") or ():
                text += str(getattr(message, "content", "") or "")
        should_pause = self._pause_marker in text
        self.dispatch_count += 1
        self.inputs.append(payload)

        async def _gen() -> Any:
            yield _ok_tool_chunk()
            if should_pause:
                raise GraphInterrupt((_approval_interrupt("i-pause"),))

        return _gen()

    async def aget_state(self, config: Any = None) -> Any:  # noqa: ARG002
        return SimpleNamespace(interrupts=(), tasks=(), values={})

    async def execution_aget_state(self, config: Any = None) -> Any:
        return await self.aget_state(config)

    @property
    def can_read_graph_state(self) -> bool:
        return True


class _StateInterruptAgent:
    """Stub exposing post-stream interrupts through `aget_state`."""

    def __init__(self) -> None:
        self._state_interrupts: list[tuple[Interrupt, ...]] = []

    def queue_state(self, interrupts: tuple[Interrupt, ...]) -> None:
        self._state_interrupts.append(interrupts)

    def astream(self, input_payload: Any, config: Any = None, **_k: Any) -> Any:
        self.calls = getattr(self, "calls", [])
        self.calls.append(input_payload)

        async def _gen() -> Any:
            yield None

        return _gen()

    async def aget_state(self, config: Any = None) -> Any:
        interrupts = self._state_interrupts.pop(0) if self._state_interrupts else ()
        return SimpleNamespace(interrupts=interrupts, tasks=(), values={})

    def execution_astream(self, *args: Any, **kwargs: Any) -> Any:
        return self.astream(*args, **kwargs)

    async def execution_aget_state(self, config: Any = None) -> Any:
        return await self.aget_state(config)

    @property
    def can_read_graph_state(self) -> bool:
        return True


def _uncapturable_ask_interrupt() -> Interrupt:
    return Interrupt(value={"type": "ask_user", "questions": []}, id="u1")


def _ask_interrupt() -> Interrupt:
    return Interrupt(value={"type": "ask_user", "questions": ["Which scope?"]}, id="a1")


def _make_stateful_executor(agent: Any, ce: Any, capture: RelayInbox) -> Executor:
    return Executor(
        agent,
        max_parallel_steps=2,
        config=_loop_config(),
        context_engine=ce,
        clarification_detector=ClarificationDetector(),
        clarification_capture=capture,
        clarification_loop_state_view=_view(),
    )


@pytest.mark.asyncio
async def test_sibling_ticket_does_not_pause_completing_step() -> None:
    """Loop 7e4b defect 1.1: a sibling's inbox head must not park this step.

    Pre-fix, `s1` finishing while `s0` (or a pre-seeded sibling) held the
    inbox head was misclassified `paused_by_clarification=True` — a zombie
    `active` step re-dispatched on every resume.
    """
    ce = _make_ce()
    state = _make_state(ce)
    capture = RelayInbox()
    _sibling_entry(capture)
    agent = _StatefulAgent(pause_marker="PAUSE-ME")

    decision = AgentDecision(
        type="execute_steps",
        steps=[
            StepAction(
                id="s0",
                description="PAUSE-ME step",
                expected_output="ok",
                dependencies=[],
            ),
            StepAction(
                id="s1",
                description="FINISH-ME step",
                expected_output="ok",
                dependencies=[],
            ),
        ],
        execution_mode="parallel",
        reasoning="",
    )
    ex = _make_stateful_executor(agent, ce, capture)
    items = [item async for item in ex.execute(decision, state)]

    pauses = [x for x in items if isinstance(x, StepClarificationPause)]
    records = [x for x in items if isinstance(x, StepExecutionRecord)]
    # Only the step whose own stream captured an interrupt pauses.
    assert [p.step_id for p in pauses] == ["s0"]
    # The sibling completed normally with a real, successful record.
    assert [r.step_id for r in records] == ["s1"]
    assert records[0].success is True
    # Pre-seeded sibling entry + the paused step's own capture.
    assert len(capture) == 2


@pytest.mark.asyncio
async def test_resume_payload_reaches_only_owner_step() -> None:
    """Loop 7e4b defect 1.2: the resume payload is step-scoped.

    A non-owner step must never receive `Command(resume=...)` — pre-fix the
    first step to stream consumed the shared payload (cross-step ticket
    bleed: VKV-03 completed with VKV-04's prior duration).
    """
    from ._pause_harness import _ScriptedAgent

    ce = _make_ce()
    state = _make_state(ce)
    capture = RelayInbox()
    agent = _ScriptedAgent()
    agent.queue([_ok_tool_chunk()])

    ex = Executor(
        agent,
        max_parallel_steps=1,
        config=_loop_config(),
        context_engine=ce,
        clarification_detector=ClarificationDetector(),
        clarification_capture=capture,
        clarification_loop_state_view=_view(),
        resume_routing=StepResumeRouting(owner_step_id="s0", payload={"iX": {"answers": ["go"]}}),
    )
    decision = AgentDecision(
        type="execute_steps",
        steps=[_make_step("s1")],
        execution_mode="parallel",
        reasoning="",
    )
    items = [item async for item in ex.execute(decision, state)]
    records = [x for x in items if isinstance(x, StepExecutionRecord)]
    assert len(records) == 1
    # The non-owner's dispatch got the plain graph input, not a resume Command.
    assert all(not isinstance(i, Command) for i in agent.inputs)


@pytest.mark.asyncio
async def test_resume_owner_receives_command_resume() -> None:
    """The consumed ticket's owner step does receive `Command(resume=...)`."""
    from ._pause_harness import _ScriptedAgent

    ce = _make_ce()
    state = _make_state(ce)
    capture = RelayInbox()
    agent = _ScriptedAgent()
    agent.queue([_ok_tool_chunk()])

    ex = Executor(
        agent,
        max_parallel_steps=1,
        config=_loop_config(),
        context_engine=ce,
        clarification_detector=ClarificationDetector(),
        clarification_capture=capture,
        clarification_loop_state_view=_view(),
        resume_routing=StepResumeRouting(owner_step_id="s0", payload={"iX": {"answers": ["go"]}}),
    )
    decision = AgentDecision(
        type="execute_steps",
        steps=[_make_step("s0")],
        execution_mode="parallel",
        reasoning="",
    )
    items = [item async for item in ex.execute(decision, state)]
    records = [x for x in items if isinstance(x, StepExecutionRecord)]
    assert len(records) == 1
    assert any(isinstance(i, Command) for i in agent.inputs)


@pytest.mark.asyncio
async def test_blocked_step_ids_exclude_unanswered_ticket_steps() -> None:
    """Loop 7e4b defect 1.2: a step with an unanswered ticket is not dispatched."""
    from ._pause_harness import _ScriptedAgent

    ce = _make_ce()
    state = _make_state(ce)
    capture = RelayInbox()
    agent = _ScriptedAgent()
    agent.queue([_ok_tool_chunk()])

    decision = AgentDecision(
        type="execute_steps",
        steps=[_make_step("s0"), _make_step("s1")],
        execution_mode="parallel",
        reasoning="",
    )
    ex = Executor(
        agent,
        max_parallel_steps=4,
        config=_loop_config(),
        context_engine=ce,
        clarification_detector=ClarificationDetector(),
        clarification_capture=capture,
        clarification_loop_state_view=_view(),
        resume_routing=StepResumeRouting(blocked_step_ids=frozenset({"s1"})),
    )
    items = [item async for item in ex.execute(decision, state)]

    records = [x for x in items if isinstance(x, StepExecutionRecord)]
    assert [r.step_id for r in records] == ["s0"]
    assert agent.dispatch_count == 1


@pytest.mark.asyncio
async def test_blocked_filter_survives_the_breaker_pass_in_dependency_mode() -> None:
    """Regression: the dependency re-derivation used to drop the blocked filter.

    The breaker pass re-derived `ready` from `ready_all` without the blocked
    set, re-admitting a step with an unanswered clarification ticket.
    """
    from ._pause_harness import _ScriptedAgent

    ce = _make_ce()
    state = _make_state(ce)
    capture = RelayInbox()
    agent = _ScriptedAgent()
    # s0's dispatch count is past the breaker limit → trips on first pass.
    state.step_dispatch_counts["s0"] = 10

    decision = AgentDecision(
        type="execute_steps",
        steps=[_make_step("s0"), _make_step("s1")],
        execution_mode="dependency",
        reasoning="",
    )
    ex = Executor(
        agent,
        max_parallel_steps=4,
        config=_loop_config(),
        context_engine=ce,
        clarification_detector=ClarificationDetector(),
        clarification_capture=capture,
        clarification_loop_state_view=_view(),
        resume_routing=StepResumeRouting(blocked_step_ids=frozenset({"s1"})),
    )
    items = [item async for item in ex.execute(decision, state)]

    records = [x for x in items if isinstance(x, StepExecutionRecord)]
    # The breaker fataled s0; s1 was never re-admitted or dispatched.
    assert [r.step_id for r in records] == ["s0"]
    assert records[0].error_type == "fatal"
    assert agent.dispatch_count == 0


@pytest.mark.asyncio
async def test_pending_interrupts_uncapturable_ask_not_misclassified() -> None:
    """Gate 1: an uncapturable ask with a sibling head is not 'captured'.

    Pre-fix the shared-head check set ``captured_clarification=True`` purely
    because a sibling's ticket sat at the inbox head.
    """
    core = _StateInterruptAgent()
    core.queue_state((_uncapturable_ask_interrupt(),))
    capture = RelayInbox()
    _sibling_entry(capture)
    ex = Executor(
        core,
        clarification_detector=ClarificationDetector(),
        clarification_capture=capture,
        clarification_loop_state_view=_view(),
    )
    fetch = await ex._pending_interrupts(
        {},
        detector=ex._clarification_detector,
        capture=capture,
        loop_state_view=ex._clarification_loop_state_view,
        origin_node="execute",
        step_id="s0",
    )
    assert fetch.captured_clarification is False
    assert fetch.uncapturable_ask_user is True


@pytest.mark.asyncio
async def test_pending_interrupts_own_capture_marks_step() -> None:
    """Gate 1 positive: this stream's own capture marks the step."""
    core = _StateInterruptAgent()
    core.queue_state((_ask_interrupt(),))
    capture = RelayInbox()
    ex = Executor(
        core,
        clarification_detector=ClarificationDetector(),
        clarification_capture=capture,
        clarification_loop_state_view=_view(),
    )
    fetch = await ex._pending_interrupts(
        {},
        detector=ex._clarification_detector,
        capture=capture,
        loop_state_view=ex._clarification_loop_state_view,
        origin_node="execute",
        step_id="s0",
    )
    assert fetch.captured_clarification is True
    assert capture.head is not None


@pytest.mark.asyncio
async def test_resumable_stream_sets_capture_state_for_own_capture() -> None:
    """The per-step capture flag is set when this stream captures its ask."""
    core = _StateInterruptAgent()
    core.queue_state((_ask_interrupt(),))
    capture = RelayInbox()
    ex = Executor(
        core,
        clarification_detector=ClarificationDetector(),
        clarification_capture=capture,
        clarification_loop_state_view=_view(),
    )
    state = _StepCaptureState()
    stream = ex._resumable_stream(
        {"messages": []},
        {},
        detector=ex._clarification_detector,
        capture=capture,
        loop_state_view=ex._clarification_loop_state_view,
        origin_node="execute",
        step_id="s0",
        capture_state=state,
    )
    _ = [c async for c in stream]
    assert state.captured_for_step is True


@pytest.mark.asyncio
async def test_resumable_stream_uncapturable_with_sibling_head_keeps_flag_clear() -> None:
    """Gates 2/3: a sibling head alone must not mark this step captured."""
    core = _StateInterruptAgent()
    core.queue_state((_uncapturable_ask_interrupt(),))
    capture = RelayInbox()
    _sibling_entry(capture)
    ex = Executor(
        core,
        clarification_detector=ClarificationDetector(),
        clarification_capture=capture,
        clarification_loop_state_view=_view(),
    )
    state = _StepCaptureState()
    stream = ex._resumable_stream(
        {"messages": []},
        {},
        detector=ex._clarification_detector,
        capture=capture,
        loop_state_view=ex._clarification_loop_state_view,
        origin_node="execute",
        step_id="s0",
        capture_state=state,
    )
    _ = [c async for c in stream]
    assert state.captured_for_step is False
