"""Per-step ledger pair writes from the parallel drain loop.

One Human/AI pair per finished step, written when the step's sentinel is
processed — success and failure alike. Clarification-paused steps write no
pair; the resumed dispatch owns the single authoritative pair.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from langchain_core.messages import AIMessage

from soothe.context.engine import ContextEngine
from soothe.context.models import GoalNode
from soothe.context.store_sqlite import SqliteContextPersistence
from soothe.sloop.engine.execute.executor import Executor, _ExecuteStepResult
from soothe.sloop.state.schemas import LoopState, StepAction, StepExecutionRecord


def _make_ce() -> ContextEngine:
    """Create a ContextEngine with sqlite :memory: backend for tests."""
    return ContextEngine(
        persistence=SqliteContextPersistence(loop_id="test", db_path=Path(":memory:"))
    )


def _bound_state(ce: ContextEngine) -> LoopState:
    state = LoopState(goal="count readmes", thread_id="t1", iteration=1, max_iterations=8)
    goal = GoalNode(description="test")
    ce._dag.add_goal(goal)
    state.bind_ce(ce, goal.id)
    return state


def _ok_result(step_id: str) -> _ExecuteStepResult:
    return _ExecuteStepResult(
        step_result=StepExecutionRecord(
            step_id=step_id,
            success=True,
            outcome={"type": "generic"},
            duration_ms=10,
            thread_id="t1",
            tool_call_count=2,
        ),
        messages=[AIMessage(content="a.md b.md")],
        output="a.md b.md",
        final_assistant_text="a.md b.md",
    )


def _paused_result(step_id: str) -> _ExecuteStepResult:
    return _ExecuteStepResult(
        step_result=StepExecutionRecord(
            step_id=step_id,
            success=True,
            duration_ms=10,
            thread_id="t1",
        ),
        messages=[AIMessage(content="partial answer before pause")],
        paused_by_clarification=True,
    )


def test_success_step_writes_pair() -> None:
    ce = _make_ce()
    state = _bound_state(ce)
    ex = Executor(object(), max_parallel_steps=4, context_engine=ce)
    step = StepAction(id="s1", description="glob READMEs", expected_output="paths")

    ex._append_step_ledger_pair(state, step, _ok_result("s1"))

    msgs = ce.ledger.get_messages()
    assert len(msgs) == 2
    assert msgs[0].content.startswith("EXECUTION TASK:\n")
    assert getattr(msgs[0], "step_id", None) == "s1"
    assert msgs[1].content == "a.md b.md"


def test_failure_slot_writes_placeholder_pair() -> None:
    ce = _make_ce()
    state = _bound_state(ce)
    ex = Executor(object(), max_parallel_steps=4, context_engine=ce)
    step = StepAction(id="s1", description="glob READMEs", expected_output="paths")

    ex._append_step_ledger_pair(state, step, RuntimeError("disk full"))

    msgs = ce.ledger.get_messages()
    assert len(msgs) == 2
    assert msgs[0].content.startswith("EXECUTION TASK:\n")
    assert msgs[1].content == ""


def test_paused_step_writes_no_pair_then_resume_writes_exactly_one() -> None:
    """The pause dispatch writes nothing; the resumed dispatch writes the pair."""
    ce = _make_ce()
    state = _bound_state(ce)
    ex = Executor(object(), max_parallel_steps=4, context_engine=ce)
    step = StepAction(id="s1", description="glob READMEs", expected_output="paths")

    ex._append_step_ledger_pair(state, step, _paused_result("s1"))
    assert ce.ledger.get_messages() == []

    ex._append_step_ledger_pair(state, step, _ok_result("s1"))

    msgs = ce.ledger.get_messages()
    assert len(msgs) == 2
    assert msgs[1].content == "a.md b.md"


@pytest.mark.asyncio
async def test_wave_end_to_end_writes_pairs_and_progress_digest() -> None:
    """A completed wave records per-step pairs and refreshes prior_progress."""

    async def fake_collect(
        step: StepAction,
        thread_id: str,
        workspace: str | None = None,
        *,
        live_event_queue: Any | None = None,
        **kwargs: Any,
    ) -> _ExecuteStepResult:
        del thread_id, workspace, live_event_queue, kwargs
        return _ok_result(step.id)

    ce = _make_ce()
    state = _bound_state(ce)
    executor = Executor(MagicMock(), max_parallel_steps=4, context_engine=ce)
    executor._run_step = fake_collect  # type: ignore[method-assign]
    executor._step_report_card = AsyncMock(return_value=(None, None))  # type: ignore[method-assign]

    steps = [
        StepAction(id="s1", description="first step", expected_output="a"),
        StepAction(id="s2", description="second step", expected_output="b"),
    ]
    async for _ in executor._run_wave(steps, state):
        pass

    msgs = ce.ledger.get_messages()
    assert len(msgs) == 4
    assert [getattr(m, "step_id", None) for m in msgs] == ["s1", "s1", "s2", "s2"]
    assert state.prior_progress is not None
    assert state.prior_progress.steps_completed == 2
