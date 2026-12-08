"""Failure classification convergence: one classifier, fatal wave-gather placeholder."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

import soothe.sloop.engine.execute.executor as executor_module
from soothe.context.engine import ContextEngine
from soothe.context.store_sqlite import SqliteContextPersistence
from soothe.sloop.engine.execute.executor import Executor, _ExecuteStepResult
from soothe.sloop.engine.execute.graph_interrupt import DispatchTimeoutError
from soothe.sloop.engine.execute.step_failure import (
    classify_error_severity,
    extract_error_message,
)
from soothe.sloop.state.schemas import LoopState, StepAction, StepExecutionRecord


def _make_ce() -> ContextEngine:
    return ContextEngine(
        persistence=SqliteContextPersistence(loop_id="test", db_path=Path(":memory:"))
    )


def test_executor_classifier_is_deleted() -> None:
    """The executor no longer carries its own severity classifier (rule 19)."""
    assert not hasattr(executor_module, "_classify_error_severity")
    assert not hasattr(Executor, "_classify_error_severity")


def test_timeout_error_classifies_as_timeout() -> None:
    exc = DispatchTimeoutError(timeout_seconds=30.0, step_id="s0")
    assert classify_error_severity(exc) == "timeout"


def test_type_error_in_cause_chain_classifies_as_fatal() -> None:
    try:
        try:
            raise TypeError("isinstance() arg 2 must be a type")
        except TypeError as inner:
            raise ValueError("request build failed") from inner
    except ValueError as exc:
        assert classify_error_severity(exc) == "fatal"


def test_status_code_auth_errors_classify_as_fatal() -> None:
    exc = RuntimeError("unauthorized")
    exc.status_code = 401  # type: ignore[attr-defined]
    assert classify_error_severity(exc) == "fatal"

    forbidden = RuntimeError("forbidden")
    forbidden.status_code = 403  # type: ignore[attr-defined]
    assert classify_error_severity(forbidden) == "fatal"


def test_invalid_parameter_error_classifies_as_fatal() -> None:
    exc = RuntimeError("bad request")
    exc.code = "invalid_parameter_error"  # type: ignore[attr-defined]
    assert classify_error_severity(exc) == "fatal"


def test_context_overflow_classifies_as_fatal() -> None:
    from langchain_core.exceptions import ContextOverflowError

    assert classify_error_severity(ContextOverflowError("too large")) == "fatal"


def test_enhanced_timeout_classifies_as_execution() -> None:
    from soothe_deepagents.middleware.llm_rate_limit import EnhancedTimeoutError

    exc = EnhancedTimeoutError(retries=3, timeout_seconds=60, prompt_chars=100, thread_id="t")
    assert classify_error_severity(exc) == "execution"


def test_plain_runtime_error_classifies_as_execution() -> None:
    assert classify_error_severity(RuntimeError("boom")) == "execution"


def test_extract_error_message_names_the_exception_type() -> None:
    msg = extract_error_message(RuntimeError("model pool exhausted"), "fallback")
    assert "RuntimeError" in msg
    assert "model pool exhausted" in msg


@pytest.mark.asyncio
async def test_wave_gather_placeholder_is_fatal() -> None:
    """An escaped raw exception finalizes as a single failed record, severity fatal."""

    async def exploding_collect(
        step: StepAction,
        thread_id: str,
        workspace: str | None = None,
        *,
        live_event_queue: asyncio.Queue[Any] | None = None,
        **kwargs: Any,
    ) -> _ExecuteStepResult:
        del step, thread_id, workspace, live_event_queue, kwargs
        raise RuntimeError("model pool exhausted")

    cfg = MagicMock()
    cfg.agent.loop.step_retry_max_attempts = 2
    cfg.agent.loop.step_retry_backoff_base_seconds = 0.01
    cfg.agent.loop.step_retry_backoff_max_seconds = 0.02
    ex = Executor(MagicMock(), max_parallel_steps=1, config=cfg, context_engine=_make_ce())
    ex._run_step = exploding_collect  # type: ignore[method-assign]

    state = LoopState(goal="g", thread_id="t-exc", iteration=0, max_iterations=4)
    step = StepAction(id="s0", description="explodes")
    results = [item async for item in ex._run_wave([step], state)]

    records = [r for r in results if isinstance(r, StepExecutionRecord)]
    assert len(records) == 1
    rec = records[0]
    assert rec.error_type == "fatal"
    assert "RuntimeError" in (rec.error or "")


def _station_harness(records: list[StepExecutionRecord]) -> tuple[MagicMock, dict]:
    """Build the station execution harness around a scripted executor stream."""
    from soothe.sloop.orchestrator.runtime_context import LoopRuntimeContext
    from soothe.sloop.state.schemas import AgentDecision, StepAction

    async def fake_execute_stream(*_args: Any, **_kwargs: Any):
        for rec in records:
            yield rec

    emitted: list[tuple[str, Any]] = []

    async def emit(event_type: str, event_data: Any) -> None:
        emitted.append((event_type, event_data))

    decision = AgentDecision(
        type="execute_steps",
        steps=[StepAction(id=r.step_id, description="step") for r in records],
        execution_mode="parallel",
    )
    loop_state = MagicMock()
    loop_state.dependency_completion_ids.return_value = set()
    loop_state.workspace = None
    loop_state.thread_id = "thread-1"
    loop_state.working_memory = None
    loop_state.add_step_result = MagicMock()

    scratch = MagicMock()
    scratch.decision = decision
    scratch.plan_result = MagicMock()

    strange_loop = MagicMock()
    strange_loop.config.agent.loop.concurrency.max_parallel_steps = 4

    ctx = LoopRuntimeContext(
        strange_loop=strange_loop,
        state_manager=MagicMock(loop_id="loop-1", save=AsyncMock()),
        plan_manager=MagicMock(),
        checkpoint=MagicMock(),
        goal_record=None,
        continue_loop_mode=False,
        recovery_valid_resume=False,
        loop_state=loop_state,
        emit=emit,
        scratch=scratch,
    )

    mock_executor = MagicMock()
    mock_executor.execute = fake_execute_stream

    import soothe.sloop.stations.execute.execute as mod

    mod.Executor = MagicMock(return_value=mock_executor)
    return ctx, {"emitted": emitted}


@pytest.mark.asyncio
async def test_station_aborts_on_fatal_error_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The station routes on `record.error_type` verbatim: fatal aborts the loop."""
    monkeypatch.setattr(
        "soothe.sloop.engine.completion.goal_interrupt_record.append_goal_interrupted_ledger_pair",
        AsyncMock(),
    )
    fatal = StepExecutionRecord(
        step_id="F-01",
        success=False,
        outcome={"type": "error", "error": "boom"},
        error="boom",
        error_type="fatal",
        duration_ms=10,
        thread_id="thread-1",
        tool_call_count=1,
    )
    ctx, harness = _station_harness([fatal])

    from soothe.sloop.stations.execute.execute import node_execute

    result = await node_execute(ctx, {})

    assert result == {"last_outcome": "fatal"}
    fatal_events = [e for e in harness["emitted"] if e[0] == "fatal_error"]
    assert len(fatal_events) == 1
    assert fatal_events[0][1]["step_id"] == "F-01"


@pytest.mark.asyncio
async def test_station_continues_past_non_fatal_error_type() -> None:
    """A failed record with a non-fatal error_type does not abort the loop."""
    recoverable = StepExecutionRecord(
        step_id="R-01",
        success=False,
        outcome={"type": "error", "error": "flaky"},
        error="flaky",
        error_type="execution",
        duration_ms=10,
        thread_id="thread-1",
        tool_call_count=1,
    )
    ctx, harness = _station_harness([recoverable])

    from soothe.sloop.stations.execute.execute import node_execute

    result = await node_execute(ctx, {})

    assert result != {"last_outcome": "fatal"}
    assert not [e for e in harness["emitted"] if e[0] == "fatal_error"]
