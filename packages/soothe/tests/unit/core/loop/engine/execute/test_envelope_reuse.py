"""Dispatch-time envelope reuse in ledger/report pairs (IG-831 P13).

`_ExecuteStepResult.envelope` carries the exact human input the CoreAgent
saw; the ledger pair and the report pair read it instead of recomposing.
Recomposition remains as the fallback for gather-failure slots and
direct-construction fixtures without an envelope.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

from langchain_core.messages import AIMessage

from soothe.context.engine import ContextEngine
from soothe.context.models import GoalNode
from soothe.context.store_sqlite import SqliteContextPersistence
from soothe.sloop.engine.execute.executor import Executor, _ExecuteStepResult
from soothe.sloop.state.schemas import LoopState, StepAction, StepExecutionRecord


def _make_ce() -> ContextEngine:
    return ContextEngine(
        persistence=SqliteContextPersistence(loop_id="test", db_path=Path(":memory:"))
    )


def _bound_state(ce: ContextEngine) -> LoopState:
    state = LoopState(goal="g", thread_id="t-env", iteration=0, max_iterations=4)
    goal = GoalNode(description="test")
    ce._dag.add_goal(goal)
    state.bind_ce(ce, goal.id)
    return state


def _make_executor(ce: ContextEngine) -> Executor:
    return Executor(MagicMock(), max_parallel_steps=1, context_engine=ce)


def _result_with_envelope(envelope: str) -> _ExecuteStepResult:
    return _ExecuteStepResult(
        step_result=StepExecutionRecord(
            step_id="s1",
            success=True,
            outcome={"type": "generic"},
            duration_ms=5,
            thread_id="t-env",
            tool_call_count=1,
        ),
        messages=[AIMessage(content="done")],
        output="done",
        final_assistant_text="done",
        envelope=envelope,
    )


def _bare_step() -> StepAction:
    """Step without its own description, so the envelope IS the task brief."""
    return StepAction(id="s1", description="")


def _ledger_human_row(ce: ContextEngine) -> Any:
    rows = [m for m in ce.ledger.get_messages() if type(m).__name__ == "LoopHumanMessage"]
    assert rows, "ledger pair must record a human row"
    return rows[-1]


def test_ledger_pair_uses_dispatch_envelope_without_recomposing() -> None:
    ce = _make_ce()
    state = _bound_state(ce)
    executor = _make_executor(ce)
    result = _result_with_envelope("DISPATCH-TIME ENVELOPE s1")

    with patch.object(
        executor,
        "_compose_execute_step_envelope",
        side_effect=AssertionError("envelope recomposed on the ledger path"),
    ):
        executor._append_step_ledger_pair(state, _bare_step(), result)

    assert "DISPATCH-TIME ENVELOPE s1" in _ledger_human_row(ce).content


def test_report_pair_uses_dispatch_envelope_without_recomposing() -> None:
    ce = _make_ce()
    state = _bound_state(ce)
    executor = _make_executor(ce)
    result = _result_with_envelope("DISPATCH-TIME ENVELOPE s1")

    with patch.object(
        executor,
        "_compose_execute_step_envelope",
        side_effect=AssertionError("envelope recomposed on the report path"),
    ):
        human, ai = executor._report_pair_content(_bare_step(), result, state)

    assert "DISPATCH-TIME ENVELOPE s1" in human
    assert ai == "done"


def test_empty_envelope_falls_back_to_recomposition() -> None:
    """Gather-failure slots and envelope-less fixtures recompose."""
    ce = _make_ce()
    state = _bound_state(ce)
    executor = _make_executor(ce)
    result = _result_with_envelope("")

    with patch.object(
        executor,
        "_compose_execute_step_envelope",
        return_value="RECOMPOSED",
    ) as mock_compose:
        executor._append_step_ledger_pair(state, _bare_step(), result)
        human, _ai = executor._report_pair_content(_bare_step(), result, state)

    assert mock_compose.call_count == 2
    assert "RECOMPOSED" in _ledger_human_row(ce).content
    assert "RECOMPOSED" in human


def test_ledger_pair_for_gather_failure_recomposes() -> None:
    """Exception gather slots have no result envelope and recompose."""
    ce = _make_ce()
    state = _bound_state(ce)
    executor = _make_executor(ce)

    with patch.object(
        executor, "_compose_execute_step_envelope", return_value="RECOMPOSED"
    ) as mock_compose:
        executor._append_step_ledger_pair(state, _bare_step(), RuntimeError("boom"))

    assert mock_compose.call_count == 1
    assert "RECOMPOSED" in _ledger_human_row(ce).content
