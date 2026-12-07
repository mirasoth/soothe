"""Agent-loop step events include step_id for TUI correlation."""

from __future__ import annotations

from soothe.events import (
    StrangeLoopStepCompletedEvent,
    StrangeLoopStepQueuedEvent,
    StrangeLoopStepStartedEvent,
)


def test_strange_loop_step_started_includes_step_id_in_dict() -> None:
    ev = StrangeLoopStepStartedEvent(step_id="s-1", description="Do work")
    d = ev.to_dict()
    assert d["type"] == "soothe.cognition.strange_loop.step.started"
    assert d["step_id"] == "s-1"
    assert d["description"] == "Do work"


def test_strange_loop_step_queued_includes_step_id_in_dict() -> None:
    ev = StrangeLoopStepQueuedEvent(step_id="s-2", description="Wait for slot")
    d = ev.to_dict()
    assert d["type"] == "soothe.cognition.strange_loop.step.queued"
    assert d["step_id"] == "s-2"
    assert d["description"] == "Wait for slot"


def test_strange_loop_step_completed_includes_step_id_in_dict() -> None:
    ev = StrangeLoopStepCompletedEvent(
        step_id="s-1",
        success=True,
        summary="Done",
        duration_ms=1000,
        tool_call_count=2,
    )
    d = ev.to_dict()
    assert d["type"] == "soothe.cognition.strange_loop.step.completed"
    assert d["step_id"] == "s-1"
    assert d["success"] is True
    assert d["tool_call_count"] == 2
    # Default ``clarification=None`` is dropped by ``model_dump(exclude_none=True)``.
    assert "clarification" not in d


def test_strange_loop_step_completed_carries_clarification_when_set() -> None:
    ev = StrangeLoopStepCompletedEvent(
        step_id="ASK-01",
        success=True,
        summary="Done",
        duration_ms=0,
        tool_call_count=0,
        clarification={
            "questions": ["Which output format?"],
            "answers": ["json"],
            "source": "veritas",
            "confidence": 0.9,
        },
    )
    d = ev.to_dict()
    assert d["clarification"]["questions"] == ["Which output format?"]
    assert d["clarification"]["answers"] == ["json"]
    assert d["clarification"]["source"] == "veritas"
    assert d["clarification"]["confidence"] == 0.9


def test_step_events_relay_context_percentage_consumed() -> None:
    completed = StrangeLoopStepCompletedEvent(
        step_id="s-3",
        success=True,
        summary="Done",
        duration_ms=1000,
        context_percentage_consumed=0.52,
    )
    assert completed.to_dict()["context_percentage_consumed"] == 0.52


def test_step_started_has_no_context_percentage() -> None:
    """A step has no own context before it runs."""
    started = StrangeLoopStepStartedEvent(step_id="s-3", description="Do work")
    assert "context_percentage_consumed" not in started.to_dict()


def test_step_completed_carries_tool_budget_reason() -> None:
    ev = StrangeLoopStepCompletedEvent(
        step_id="s-4",
        success=True,
        summary="Done [75 tools]",
        duration_ms=90_000,
        tool_call_count=75,
        reason="tool_budget_exhausted",
    )
    d = ev.to_dict()
    assert d["reason"] == "tool_budget_exhausted"


def test_step_completed_omits_empty_reason() -> None:
    ev = StrangeLoopStepCompletedEvent(
        step_id="s-5",
        success=True,
        summary="Done",
        duration_ms=1000,
    )
    d = ev.to_dict()
    # Default ``reason=""`` is dropped by ``model_dump(exclude_none=True)``.
    assert "reason" not in d
