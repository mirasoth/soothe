"""Detailed step reports persist as a typed field on execute-step ledger rows."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.messages import AIMessage

from soothe.context.engine import ContextEngine
from soothe.context.models import GoalNode
from soothe.context.store_sqlite import SqliteContextPersistence
from soothe.sloop.engine.execute.executor import Executor
from soothe.sloop.engine.execute.step_wave_types import _ExecuteStepResult
from soothe.sloop.state.schemas import LoopState, StepAction, StepExecutionRecord
from soothe.sloop.utils.messages import LoopAIMessage, _record_ledger_message

_BOUNDARY = "soothe.sloop.engine.execute.step_completion_report.ainvoke_structured_traced"


def _make_ce() -> ContextEngine:
    """Create a ContextEngine with sqlite :memory: backend for tests."""
    return ContextEngine(
        persistence=SqliteContextPersistence(loop_id="test", db_path=Path(":memory:"))
    )


def _bound_state(ce: ContextEngine) -> LoopState:
    """Return a loop state bound to a CE goal."""
    state = LoopState(goal="count readmes", thread_id="t1", iteration=1, max_iterations=8)
    goal = GoalNode(description="test")
    ce._dag.add_goal(goal)
    state.bind_ce(ce, goal.id)
    return state


def _ok_result(step_id: str) -> _ExecuteStepResult:
    """Return a successful tool-using step result."""
    return _ExecuteStepResult(
        events=[],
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


def test_step_report_survives_compaction_and_dump() -> None:
    """Write-side AI trimming uses model_copy, so the typed field is preserved."""
    ce = _make_ce()
    ce.execute_ai_ledger_max_tokens = 128
    msg = LoopAIMessage(
        content=" ".join(f"word{i}" for i in range(300)),
        phase="execute_step",
        step_report="Edited api.py; ran 3 tests, all passed.",
    )

    _record_ledger_message(ce, msg, "execute_step")

    recorded = ce.ledger.get_messages()[0]
    assert len(recorded.content) < len(msg.content)
    assert recorded.step_report == "Edited api.py; ran 3 tests, all passed."
    dump = ce.ledger.dump_entries()[0][0]
    assert dump["step_report"] == "Edited api.py; ran 3 tests, all passed."


def test_append_step_ledger_pair_attaches_step_report() -> None:
    """A step report is attached only to its own successful AI row."""
    ce = _make_ce()
    state = _bound_state(ce)
    ex = Executor(object(), max_parallel_steps=4, context_engine=ce)
    steps = [
        StepAction(id="s1", description="glob READMEs", expected_output="paths"),
        StepAction(id="s2", description="count them", expected_output="n"),
    ]
    report = "Listed a.md and b.md; no unresolved items."

    ex._append_step_ledger_pair(state, steps[0], _ok_result("s1"), step_report=report)
    ex._append_step_ledger_pair(state, steps[1], RuntimeError("disk full"))

    ledger_msgs = ce.ledger.get_messages()
    assert len(ledger_msgs) == 4
    _, a0, _, a1 = ledger_msgs
    assert a0.content == "a.md b.md"
    assert a0.step_report == report
    assert a1.step_report is None


def test_step_report_absent_without_wave_reports() -> None:
    """Existing callers with no report keep the old row shape."""
    ce = _make_ce()
    state = _bound_state(ce)
    ex = Executor(object(), max_parallel_steps=4, context_engine=ce)

    ex._append_step_ledger_pair(
        state,
        StepAction(id="s1", description="glob READMEs"),
        _ok_result("s1"),
    )

    assert ce.ledger.get_messages()[1].step_report is None


@pytest.mark.asyncio
async def test_failed_step_has_no_report() -> None:
    """A failed step keeps the deterministic card line and no ledger report."""
    config = MagicMock()
    config.agent.loop.step_completion_report_max_words = 50
    ex = Executor(MagicMock(), fast_model=MagicMock(), config=config)
    ex._compose_execute_step_envelope = lambda step, **_: "EXECUTION TASK:\nDo the work"
    result = _ExecuteStepResult(
        step_result=StepExecutionRecord(
            step_id="s1",
            success=False,
            error="disk full",
            duration_ms=10,
            thread_id="t1",
            tool_call_count=2,
        ),
        messages=[AIMessage(content="partial text")],
    )
    state = LoopState(thread_id="t1", goal="do work")

    invoke = AsyncMock()
    with patch(_BOUNDARY, new=invoke):
        report, step_report = await ex._step_report_card(
            StepAction(id="s1", description="Do the work", kind="action"), result, state
        )

    assert report is not None
    assert report.summary == "Step failed: disk full"
    assert step_report is None
    assert not hasattr(report, "step_report")
    invoke.assert_not_called()


@pytest.mark.asyncio
async def test_excluded_steps_have_no_report() -> None:
    """Eval and toolless steps produce neither a card nor a report."""
    config = MagicMock()
    config.agent.loop.step_completion_report_max_words = 50
    ex = Executor(MagicMock(), fast_model=MagicMock(), config=config)
    ex._compose_execute_step_envelope = lambda step, **_: "EXECUTION TASK:\nDo the work"
    state = LoopState(thread_id="t1", goal="do work")

    invoke = AsyncMock()
    with patch(_BOUNDARY, new=invoke):
        eval_output = await ex._summarize_step_report(
            StepAction(id="e1", description="audit", kind="eval"),
            _ok_result("e1"),
            state,
        )
        toolless = _ExecuteStepResult(
            step_result=StepExecutionRecord(
                step_id="s1",
                success=True,
                duration_ms=10,
                thread_id="t1",
                tool_call_count=0,
            ),
            messages=[AIMessage(content="direct answer")],
        )
        toolless_output = await ex._summarize_step_report(
            StepAction(id="s1", description="answer", kind="action"), toolless, state
        )
        display, step_report = await ex._step_report_card(
            StepAction(id="s1", description="answer", kind="action"), toolless, state
        )

    assert eval_output is None
    assert toolless_output is None
    assert display is None
    assert step_report is None
    invoke.assert_not_called()
