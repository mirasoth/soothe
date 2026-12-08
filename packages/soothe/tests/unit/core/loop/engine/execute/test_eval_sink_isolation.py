"""Step-scoped decompose sinks isolate eval steps from each other."""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from langchain_core.messages import AIMessage

from soothe.config import SootheConfig
from soothe.context.engine import ContextEngine
from soothe.context.models import GoalNode
from soothe.context.store_sqlite import SqliteContextPersistence
from soothe.sloop.engine.execute.executor import Executor, _ExecuteStepResult
from soothe.sloop.eval.verdict_tool import _run_coverage_verdict
from soothe.sloop.state.schemas import AgentDecision, LoopState, StepAction, StepExecutionRecord


def _make_ce() -> ContextEngine:
    return ContextEngine(
        persistence=SqliteContextPersistence(loop_id="test", db_path=Path(":memory:"))
    )


def _make_eval_step(step_id: str) -> StepAction:
    return StepAction(
        id=step_id,
        description="Evaluate goal coverage",
        kind="eval",
        expected_output="verdict",
        dependencies=[],
    )


class _VerdictAgent:
    """CoreAgent stand-in whose stream queues a coverage verdict mid-stream.

    The generator body runs inside the step collector's context, where the
    step-scoped sinks are bound — so a queued verdict lands in the sink of
    the step consuming this stream, and no other.
    """

    def __init__(self, *, verdict_reason: str | None, subtask: bool = False) -> None:
        self._reason = verdict_reason
        self._subtask = verdict_reason is not None and subtask

    def execution_astream(self, *_a: object, **_k: object) -> Any:
        reason = self._reason
        subtask = self._subtask

        async def _gen() -> Any:
            if reason is not None:
                _run_coverage_verdict(
                    complete=not subtask,
                    reasoning=reason,
                    remaining_subtasks=(
                        [{"description": "Continue the work", "expected_output": "done"}]
                        if subtask
                        else None
                    ),
                )
            text = f"eval step finished; verdict={reason}"
            yield (
                (),
                "messages",
                (AIMessage(content=text + "; " + "detail " * 12), {}),
            )

        return _gen()

    async def aget_state(self, config: Any = None) -> Any:
        return SimpleNamespace(interrupts=(), tasks=(), values={})

    async def execution_aget_state(self, config: Any = None) -> Any:
        return await self.aget_state(config)


def _make_executor(agent: Any) -> Executor:
    return Executor(
        agent,
        max_parallel_steps=1,
        config=SootheConfig(),
        context_engine=_make_ce(),
    )


async def _run_eval_wave(ex: Executor, step: StepAction) -> list[Any]:
    ce = ex._context_engine
    state = LoopState(goal="g", thread_id="t", max_iterations=3)
    goal = GoalNode(description="test")
    ce._dag.add_goal(goal)
    state.bind_ce(ce, goal.id)
    decision = AgentDecision(
        type="execute_steps",
        steps=[step],
        execution_mode="parallel",
        reasoning="",
    )
    return [item async for item in ex.execute(decision, state)]


def _record_of(out: list[Any]) -> StepExecutionRecord:
    records = [x for x in out if isinstance(x, StepExecutionRecord)]
    assert len(records) == 1
    return records[0]


def test_executor_has_no_shared_verdict_sink() -> None:
    """The executor-level verdict accumulator is gone; merge targets remain."""
    ex = _make_executor(MagicMock())
    assert not hasattr(ex, "coverage_verdicts")
    assert ex.decompose_proposals == []
    assert ex.coverage_clarifications == []


@pytest.mark.asyncio
async def test_verdict_reaches_only_its_own_step_outcome() -> None:
    """A later eval step without a verdict does not inherit the earlier one."""
    ex_a = _make_executor(_VerdictAgent(verdict_reason="goal covered by A"))
    out_a = await _run_eval_wave(ex_a, _make_eval_step("e1"))
    verdict_a = _record_of(out_a).outcome.get("coverage_verdict")
    assert verdict_a is not None
    assert verdict_a["reasoning"] == "goal covered by A"

    ex_b = _make_executor(_VerdictAgent(verdict_reason=None))
    out_b = await _run_eval_wave(ex_b, _make_eval_step("e2"))
    assert "coverage_verdict" not in _record_of(out_b).outcome


@pytest.mark.asyncio
async def test_continuation_proposals_drain_to_executor_merge_targets() -> None:
    """A step-local proposal is drained into the executor-level merge list."""
    ex = _make_executor(_VerdictAgent(verdict_reason="split needed", subtask=True))
    out = await _run_eval_wave(ex, _make_eval_step("e1"))

    assert ex.decompose_proposals, "proposal drained into executor merge target"
    assert ex.decompose_proposals[0].parent_step_id == "e1"
    assert ex.decompose_proposals[0].subtasks[0].description == "Continue the work"
    # The verdict was queued on the same step, but the record is a split verdict.
    verdict = _record_of(out).outcome.get("coverage_verdict")
    assert verdict is not None
    assert verdict["complete"] is False


@pytest.mark.asyncio
async def test_parallel_double_eval_wave_logs_scheduler_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """More than one eval step in a single wave chunk logs a debug warning."""

    class _CollectCalls:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def __call__(
            self,
            step: StepAction,
            thread_id: str,
            workspace: str | None = None,
            *,
            live_event_queue: Any = None,
            **kwargs: Any,
        ) -> _ExecuteStepResult:
            del thread_id, workspace, live_event_queue, kwargs
            self.calls.append(step.id)
            return _ExecuteStepResult(
                step_result=StepExecutionRecord(
                    step_id=step.id,
                    success=True,
                    outcome={"type": "generic"},
                    duration_ms=10,
                    thread_id="t",
                    tool_call_count=0,
                )
            )

    cfg = SootheConfig()
    cfg.agent.loop.step_retry_max_attempts = 0
    ex = Executor(MagicMock(), max_parallel_steps=2, config=cfg, context_engine=_make_ce())
    calls = _CollectCalls()
    ex._run_step = calls  # type: ignore[method-assign]

    state = LoopState(goal="g", thread_id="t", iteration=0, max_iterations=4)
    with caplog.at_level(logging.DEBUG, logger="soothe.sloop.engine.execute.executor"):
        results = [
            item
            async for item in ex._run_waves([_make_eval_step("e1"), _make_eval_step("e2")], state)
        ]

    assert calls.calls == ["e1", "e2"]
    records = [r for r in results if isinstance(r, StepExecutionRecord)]
    assert len(records) == 2
    assert "expected at most one" in caplog.text
