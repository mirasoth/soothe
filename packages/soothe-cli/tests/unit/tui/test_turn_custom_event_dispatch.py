"""Tests for the custom-event dispatch slice of the TUI turn loop."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from soothe_client.core.events import (
    LOOP_CLARIFICATION_ANSWERED,
    STRANGE_LOOP_PLAN_DECISION,
    STRANGE_LOOP_STEP_COMPLETED,
    STRANGE_LOOP_STEP_QUEUED,
    STRANGE_LOOP_STEP_STARTED,
)

from soothe_cli.runtime.state.session_stats import SessionStats, TurnEventStats
from soothe_cli.runtime.state.step_router import StepTaskRouter
from soothe_cli.runtime.turn import events as ev
from soothe_cli.runtime.turn.events import (
    LLM_CALL_BOUNDARY,
    STRANGE_LOOP_REASONED,
    TurnEventContext,
    dispatch_custom_event,
)
from soothe_cli.tui import textual_adapter
from soothe_cli.tui.textual_adapter import TextualUIAdapter, TurnToolUiCoalescer


def _make_ctx(
    *,
    event_type: str,
    data: dict | None = None,
    ns_key: tuple = (),
    clarification_pending: bool = False,
) -> tuple[TextualUIAdapter, TurnEventContext]:
    adapter = TextualUIAdapter(mount_message=AsyncMock(), update_status=MagicMock())
    adapter._set_spinner = AsyncMock()
    ctx = TurnEventContext(
        adapter=adapter,
        data=data if data is not None else {},
        event_type=event_type,
        ns_key=ns_key,
        router=StepTaskRouter(),
        ui_coalesce=TurnToolUiCoalescer(),
        file_op_tracker=MagicMock(),
        ev_stats=TurnEventStats(),
        turn_stats=SessionStats(),
        daemon_session=MagicMock(),
        start_time=0.0,
        pending_text_by_namespace={},
        assistant_message_by_namespace={},
        goal_completion_stream_by_namespace={},
        pending_tool_calls_lc={},
        streaming_overlay={},
        clarification_mode=None,
        helpers=textual_adapter,
        clarification_pending=clarification_pending,
    )
    return adapter, ctx


def test_registry_covers_all_exact_event_types() -> None:
    """The 21 event branches are split into exact handlers and generic appliers."""
    exact_types = set(ev._EXACT_HANDLERS)
    # 17 exact-type branches; heartbeat/retry, card frames, tool-call wire
    # updates (batch + single) and error frames are generic/prefix appliers.
    assert len(exact_types) == 17
    assert "soothe.error" not in exact_types
    assert ev.TOOL_CALL_UPDATES_BATCH not in exact_types
    assert ev.STEP_HEARTBEAT_EVENT not in exact_types
    assert ev.STEP_DISPATCH_RETRY_EVENT not in exact_types
    assert LLM_CALL_BOUNDARY in exact_types
    assert STRANGE_LOOP_REASONED in exact_types
    assert LOOP_CLARIFICATION_ANSWERED in exact_types


@pytest.mark.asyncio
async def test_card_wire_frame_runs_before_exact_handler() -> None:
    """A card frame consumes the event before the exact-type handler runs."""
    adapter, ctx = _make_ctx(event_type=STRANGE_LOOP_STEP_QUEUED)
    ctx.data = {"type": STRANGE_LOOP_STEP_QUEUED, "step_id": "S1", "description": "x"}
    adapter._apply_card_wire_frame = AsyncMock(return_value=True)

    await dispatch_custom_event(ctx)

    adapter._apply_card_wire_frame.assert_awaited_once_with(ctx.data)
    assert ctx.handled
    # The exact handler must not have synced the goal tree.
    assert adapter._goal_tree_message is None


@pytest.mark.asyncio
async def test_step_queued_syncs_goal_tree_phase() -> None:
    """A main-namespace step-queued event marks the tree step queued."""
    adapter, ctx = _make_ctx(
        event_type=STRANGE_LOOP_STEP_QUEUED,
        data={"type": STRANGE_LOOP_STEP_QUEUED, "step_id": "S1", "description": "Review"},
    )
    sync = MagicMock()
    ctx.helpers._sync_goal_tree_step_phase = sync

    await dispatch_custom_event(ctx)

    sync.assert_called_once_with(adapter, "S1", "queued", description="Review")
    assert ctx.handled


@pytest.mark.asyncio
async def test_clarification_answered_clears_pending_flag() -> None:
    """The answered handler clears the per-turn clarification flag."""
    adapter, ctx = _make_ctx(
        event_type=LOOP_CLARIFICATION_ANSWERED,
        data={"type": LOOP_CLARIFICATION_ANSWERED, "answers": ["yes"]},
        clarification_pending=True,
    )
    adapter._clarification_input_by_step = {}
    adapter._resume_spinner = AsyncMock()

    await dispatch_custom_event(ctx)

    assert ctx.clarification_pending is False
    assert adapter._clarification_pending is False
    assert ctx.handled


@pytest.mark.asyncio
async def test_error_event_finalizes_and_mounts_message() -> None:
    """An error frame finalizes pending tools/steps and mounts its text."""
    adapter, ctx = _make_ctx(
        event_type="soothe.error.runtime",
        data={"type": "soothe.error.runtime", "error": "boom"},
    )
    adapter.finalize_pending_tools_with_error = MagicMock()
    adapter.finalize_pending_steps_with_error = MagicMock()

    await dispatch_custom_event(ctx)

    adapter.finalize_pending_tools_with_error.assert_called_once_with("boom")
    adapter.finalize_pending_steps_with_error.assert_called_once_with("boom")
    adapter._mount_message.assert_awaited_once()
    assert ctx.handled


@pytest.mark.asyncio
async def test_error_event_mounts_exact_repeat_banner_once() -> None:
    """A cascading failure repeats its banner only once per turn."""
    adapter, ctx = _make_ctx(
        event_type="soothe.error.runtime",
        data={"type": "soothe.error.runtime", "error": "boom"},
    )
    adapter.finalize_pending_tools_with_error = MagicMock()
    adapter.finalize_pending_steps_with_error = MagicMock()

    await dispatch_custom_event(ctx)
    ctx.handled = False
    await dispatch_custom_event(ctx)

    adapter._mount_message.assert_awaited_once()
    assert ctx.handled


@pytest.mark.asyncio
async def test_error_event_mounts_every_distinct_error() -> None:
    """A different error text still gets its own banner."""
    adapter, ctx = _make_ctx(
        event_type="soothe.error.runtime",
        data={"type": "soothe.error.runtime", "error": "boom"},
    )
    adapter.finalize_pending_tools_with_error = MagicMock()
    adapter.finalize_pending_steps_with_error = MagicMock()

    await dispatch_custom_event(ctx)
    ctx.handled = False
    ctx.data = {"type": "soothe.error.runtime", "error": "different failure"}
    await dispatch_custom_event(ctx)

    assert adapter._mount_message.await_count == 2
    assert ctx.handled


@pytest.mark.asyncio
async def test_plan_decision_skipped_for_subgraph_namespace() -> None:
    """A plan decision in a subgraph namespace falls through, not consumed."""
    adapter, ctx = _make_ctx(
        event_type=STRANGE_LOOP_PLAN_DECISION,
        data={"type": STRANGE_LOOP_PLAN_DECISION, "steps": [{"step_id": "S1"}]},
        ns_key=("tools", "task:abc"),
    )
    ctx.helpers._record_plan_step_dag = MagicMock()

    await dispatch_custom_event(ctx)

    ctx.helpers._record_plan_step_dag.assert_not_called()
    assert not ctx.handled


@pytest.mark.asyncio
async def test_step_started_without_step_id_falls_through() -> None:
    """A step-started frame with no step id is not consumed by the handler."""
    adapter, ctx = _make_ctx(
        event_type=STRANGE_LOOP_STEP_STARTED,
        data={"type": STRANGE_LOOP_STEP_STARTED, "step_id": ""},
    )
    ctx.helpers._sync_goal_tree_step_phase = MagicMock()

    await dispatch_custom_event(ctx)

    ctx.helpers._sync_goal_tree_step_phase.assert_not_called()
    assert not ctx.handled


@pytest.mark.asyncio
async def test_step_completed_without_step_id_falls_through() -> None:
    """A step-completed frame with no step id is not consumed by the handler."""
    adapter, ctx = _make_ctx(
        event_type=STRANGE_LOOP_STEP_COMPLETED,
        data={"type": STRANGE_LOOP_STEP_COMPLETED, "step_id": ""},
    )
    ctx.helpers._apply_backend_loop_tokens_event = MagicMock()
    ctx.helpers._finalize_task_rows_for_step = MagicMock()

    await dispatch_custom_event(ctx)

    ctx.helpers._finalize_task_rows_for_step.assert_not_called()
    assert not ctx.handled


@pytest.mark.asyncio
async def test_unknown_event_reaches_fallthrough() -> None:
    """An unmatched event type is offered to the subagent-wire fallthrough."""
    from types import SimpleNamespace

    adapter, ctx = _make_ctx(
        event_type="soothe.subagent.planner.progress",
        data={"type": "soothe.subagent.planner.progress"},
    )
    route_orphan = MagicMock(return_value=False)
    route_subagent = MagicMock(return_value=False)
    wire_update = AsyncMock(return_value=False)
    ctx.helpers = SimpleNamespace(
        logger=MagicMock(),
        apply_tool_call_wire_update=wire_update,
        _route_orphan_wire_event=route_orphan,
        _route_subagent_wire_event=route_subagent,
    )
    ctx.router.resolve_task_scope = MagicMock(return_value=None)

    await dispatch_custom_event(ctx)

    route_orphan.assert_called_once()
    assert not ctx.handled


@pytest.mark.asyncio
async def test_step_queued_handler_calls_real_goal_tree_helper() -> None:
    """A handler resolves helpers through the real adapter module (no import cycle)."""
    adapter, ctx = _make_ctx(
        event_type=STRANGE_LOOP_STEP_QUEUED,
        data={"type": STRANGE_LOOP_STEP_QUEUED, "step_id": "S1", "description": "Do it"},
    )
    sync_phase = MagicMock()
    original = textual_adapter._sync_goal_tree_step_phase
    textual_adapter._sync_goal_tree_step_phase = sync_phase
    try:
        await dispatch_custom_event(ctx)
    finally:
        textual_adapter._sync_goal_tree_step_phase = original

    sync_phase.assert_called_once_with(adapter, "S1", "queued", description="Do it")
    assert ctx.handled
