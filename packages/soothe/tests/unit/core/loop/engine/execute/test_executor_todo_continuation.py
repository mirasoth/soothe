"""Same-thread todo continuation after an ask_user clarification answer.

Regression: loop edee's root step wrote a seven-item BRAINSTORM todo list,
paused on the first gate's ask_user, and closed on resume with only the answer
echo. The remaining items were neither re-driven nor scheduled as child steps.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from langgraph.errors import GraphInterrupt
from langgraph.types import Command, Interrupt

from soothe.sloop.clarification.detector import ClarificationDetector
from soothe.sloop.clarification.protocol import LoopStateView
from soothe.sloop.engine.execute.executor import Executor
from soothe.sloop.engine.execute.step_wave_types import _StepCaptureState
from soothe.sloop.engine.execute.todo_continuation import (
    TodoContinuation,
    format_unfinished_todos,
    unfinished_todos,
)
from soothe.sloop.relay.inbox import RelayInbox
from soothe.sloop.utils.config_keys import SOOTHE_ASK_USER_RESUME_KEY


def _view() -> LoopStateView:
    return LoopStateView(
        goal_id="g",
        goal_description="",
        user_request="",
        iteration=0,
        intent_classification=None,
        plan_summary=None,
        recent_step_outputs=(),
        workspace_summary=None,
        active_skills=(),
        active_mcp_servers=(),
    )


def _ask_interrupt() -> Interrupt:
    return Interrupt(value={"type": "ask_user", "questions": ["Which option?"]}, id="a1")


class _StubCoreAgent:
    can_read_graph_state = False

    def __init__(self, *, interrupt_on_hop: int | None = None) -> None:
        self.calls: list[Any] = []
        self.configs: list[Any] = []
        self._scripts: list[list[Any]] = []
        self._interrupt_on_hop = interrupt_on_hop

    def queue(self, chunks: list[Any]) -> None:
        self._scripts.append(chunks)

    def execution_astream(self, input_payload: Any, config: Any = None, **_kwargs: Any) -> Any:
        self.calls.append(input_payload)
        self.configs.append(config)
        chunks = self._scripts.pop(0)
        interrupt = len(self.calls) == self._interrupt_on_hop

        async def _gen() -> Any:
            for chunk in chunks:
                yield chunk
            if interrupt:
                raise GraphInterrupt((_ask_interrupt(),))

        return _gen()


def _make_executor(
    core: _StubCoreAgent, capture: RelayInbox | None = None, **overrides: Any
) -> Executor:
    return Executor(
        core,  # type: ignore[arg-type]
        clarification_detector=ClarificationDetector(),
        clarification_capture=capture if capture is not None else RelayInbox(),
        clarification_loop_state_view=_view(),
        **overrides,
    )


def _pending_todos() -> list[dict[str, str]]:
    return [
        {"content": "Explore context", "status": "completed"},
        {"content": "BRAINSTORM gate: clarify blocking decision", "status": "in_progress"},
        {"content": "BRAINSTORM gate: post-draft routing menu", "status": "pending"},
    ]


def _continuation(snapshots: list[Any], *, max_hops: int = 8) -> TodoContinuation:
    async def _provider() -> Any:
        return snapshots.pop(0) if snapshots else []

    return TodoContinuation(
        todos_provider=_provider,
        input_builder=lambda todos: {"messages": [SimpleNamespace(content=str(todos))]},
        max_hops=max_hops,
    )


def _resume_payload() -> dict[str, Any]:
    return {"a1": {"answers": ["Activation 换发 JWT"]}}


@pytest.mark.asyncio
async def test_resume_with_unfinished_todos_continues_on_same_thread() -> None:
    core = _StubCoreAgent()
    core.queue([])
    core.queue([])
    core.queue([])
    capture = RelayInbox()
    executor = _make_executor(core, capture)
    continuation = _continuation([_pending_todos(), _pending_todos(), []])

    stream = executor._resumable_stream(
        {"messages": []},
        {"configurable": {"thread_id": "step-thread"}},
        detector=executor._clarification_detector,
        capture=executor._clarification_capture,
        loop_state_view=executor._clarification_loop_state_view,
        origin_node="execute",
        resume_answer_payload=_resume_payload(),
        step_id="FFU-01",
        todo_continuation=continuation,
    )
    _ = [c async for c in stream]

    assert isinstance(core.calls[0], Command)
    assert core.calls[0].resume == _resume_payload()
    assert len(core.calls) == 3
    for call in core.calls[1:]:
        assert isinstance(call, dict)
        assert core.configs[1]["configurable"]["thread_id"] == "step-thread"
    assert continuation.hops == 2


@pytest.mark.asyncio
async def test_completed_todos_end_the_resume() -> None:
    core = _StubCoreAgent()
    core.queue([])
    executor = _make_executor(core)
    continuation = _continuation([{"content": "done", "status": "completed"}])

    stream = executor._resumable_stream(
        {"messages": []},
        {},
        detector=executor._clarification_detector,
        capture=executor._clarification_capture,
        loop_state_view=executor._clarification_loop_state_view,
        origin_node="execute",
        resume_answer_payload=_resume_payload(),
        todo_continuation=continuation,
    )
    _ = [c async for c in stream]

    assert len(core.calls) == 1
    assert continuation.hops == 0


@pytest.mark.asyncio
async def test_tool_approval_resume_does_not_continue_todos() -> None:
    core = _StubCoreAgent()
    core.queue([])
    executor = _make_executor(core)
    continuation = _continuation([_pending_todos()])

    stream = executor._resumable_stream(
        {"messages": []},
        {},
        detector=executor._clarification_detector,
        capture=executor._clarification_capture,
        loop_state_view=executor._clarification_loop_state_view,
        origin_node="execute",
        resume_answer_payload={"a2": {"decisions": [{"type": "approve"}]}},
        todo_continuation=continuation,
    )
    _ = [c async for c in stream]

    assert len(core.calls) == 1
    assert continuation.hops == 0


@pytest.mark.asyncio
async def test_continuation_hops_are_capped() -> None:
    core = _StubCoreAgent()
    for _ in range(4):
        core.queue([])
    executor = _make_executor(core)
    continuation = _continuation([_pending_todos() for _ in range(8)], max_hops=3)

    stream = executor._resumable_stream(
        {"messages": []},
        {},
        detector=executor._clarification_detector,
        capture=executor._clarification_capture,
        loop_state_view=executor._clarification_loop_state_view,
        origin_node="execute",
        resume_answer_payload=_resume_payload(),
        todo_continuation=continuation,
    )
    _ = [c async for c in stream]

    assert len(core.calls) == 4
    assert continuation.hops == 3


@pytest.mark.asyncio
async def test_new_gate_during_continuation_parks_the_step() -> None:
    core = _StubCoreAgent(interrupt_on_hop=2)
    core.queue([])
    core.queue([])
    core.queue([])
    capture = RelayInbox()
    executor = _make_executor(core, capture)
    capture_state = _StepCaptureState()
    continuation = _continuation([_pending_todos(), _pending_todos()])

    stream = executor._resumable_stream(
        {"messages": []},
        {"configurable": {"thread_id": "step-thread"}},
        detector=executor._clarification_detector,
        capture=executor._clarification_capture,
        loop_state_view=executor._clarification_loop_state_view,
        origin_node="execute",
        resume_answer_payload=_resume_payload(),
        step_id="FFU-01",
        capture_state=capture_state,
        todo_continuation=continuation,
    )
    _ = [c async for c in stream]

    assert len(core.calls) == 2
    assert capture_state.captured_for_step is True
    assert capture.head is not None
    assert SOOTHE_ASK_USER_RESUME_KEY not in core.configs[1]["configurable"]


@pytest.mark.asyncio
async def test_thread_todos_reads_checkpoint_channel() -> None:
    class _StateAgent(_StubCoreAgent):
        can_read_graph_state = True

        async def aget_state(self, config: Any = None) -> Any:  # noqa: ARG002
            return SimpleNamespace(values={"todos": _pending_todos()})

    executor = _make_executor(_StateAgent())  # type: ignore[arg-type]
    assert await executor._thread_todos("step-thread") == _pending_todos()


def test_unfinished_todos_is_structural() -> None:
    assert len(unfinished_todos(_pending_todos())) == 2
    assert unfinished_todos(None) == []
    assert unfinished_todos(["not-a-dict"]) == []
    assert format_unfinished_todos(unfinished_todos(_pending_todos())) == (
        "- [in_progress] BRAINSTORM gate: clarify blocking decision\n"
        "- [pending] BRAINSTORM gate: post-draft routing menu"
    )
