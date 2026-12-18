"""Regression tests: clarification answer resumes the parked goal in place.

Bug (2026-12-02, loop 01a234b8): a ``coverage_gate`` clarification parked the
goal (record status ``awaiting_clarification``, checkpoint idle). When the
human answer arrived, ``strange_loop`` minted a NEW goal record
(``…_goal_1``) before the clarification-resume branch ran, while the relay
inbox entry and the scratch projection stayed tagged with the parked goal's
id (``…_goal_0``). The relay's stale-goal filters then dropped both on
hydration, so ``node_execute`` ran with no decision and the graph cascaded
three fatal errors ("Execute without decision" → "Record iteration without
plan/decision" → "Goal completion reached without plan result") and the
human answer was discarded.

The fix: a clarification answer reuses the parked goal record in place, so
the relay hydration goal filter passes and the parked clarification +
scratch survive.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from soothe.config import SootheConfig
from soothe.sloop import StrangeLoop
from soothe.sloop.state.execution_checkpoint import GoalIndexEntry
from soothe.sloop.utils.structural_continuation import has_parked_goal_record


def _goal(*, status: str = "awaiting_clarification", goal_id: str = "goal-0") -> GoalIndexEntry:
    return GoalIndexEntry(
        goal_id=goal_id,
        status=status,  # type: ignore[arg-type]
        thread_id="loop-1",
        started_at=datetime.now(UTC),
        completed_at=None,
        duration_ms=0,
        tokens_used=0,
    )


def test_has_parked_goal_record_predicate() -> None:
    assert has_parked_goal_record(
        SimpleNamespace(status="idle", current_goal_index=0, goal_history=[_goal()])
    )
    # Non-parked statuses and missing/invalid goal records are not resumable
    # through the clarification branch — they fall through to start_new_goal.
    assert not has_parked_goal_record(
        SimpleNamespace(status="idle", current_goal_index=0, goal_history=[_goal(status="running")])
    )
    assert not has_parked_goal_record(
        SimpleNamespace(status="idle", current_goal_index=-1, goal_history=[_goal()])
    )
    assert not has_parked_goal_record(None)


def _make_mock_ce() -> Mock:
    mock_ce = Mock()
    mock_ce.create_goal = AsyncMock(return_value=Mock(id="ce-goal"))
    mock_ce.activate_goal = AsyncMock()
    mock_ce.save = AsyncMock()
    mock_ce.load = AsyncMock(return_value=False)
    mock_ce.get_all_goals = Mock(return_value=[])
    mock_ce.ledger = Mock()
    return mock_ce


@pytest.mark.asyncio
async def test_clarification_answer_reuses_parked_goal_record() -> None:
    """A clarification answer on an idle checkpoint must NOT mint a new goal.

    The parked goal record (status ``awaiting_clarification``) is reactivated
    in place with its original id — the id the relay inbox entry and the
    scratch projection are tagged with.
    """
    parked_goal = _goal(goal_id="01a234b8-6c0e-78d0-b9ce-01561751743c_goal_0")
    parked_checkpoint = SimpleNamespace(
        status="idle",
        current_goal_index=0,
        goal_history=[parked_goal],
        current_thread_id="loop-clarif",
        execution_checkpoint={"iteration": 1},
        total_goals_completed=0,
        thread_ids=[],
        loop_messages=[],
    )

    captured: dict[str, object | None] = {}
    real_runtime_context_cls: type

    def _capturing_runtime_context(*args, **kwargs):
        captured["goal_record"] = kwargs.get("goal_record")
        return real_runtime_context_cls(*args, **kwargs)

    from soothe.sloop.orchestrator import runtime_context as rtx_mod

    real_runtime_context_cls = rtx_mod.LoopRuntimeContext

    mock_core = Mock()
    mock_graph = Mock()
    mock_graph.checkpointer = AsyncMock(return_value=None)
    mock_core.graph = mock_graph

    async def noop_astream(*_args, **_kwargs):
        if False:
            yield None

    mock_core.astream = noop_astream

    mock_sm = Mock()
    mock_sm.loop_id = "loop-clarif"
    mock_sm.load = AsyncMock(return_value=parked_checkpoint)
    mock_sm.initialize = AsyncMock(return_value=parked_checkpoint)
    mock_sm.start_new_goal = Mock(return_value=Mock(goal_id="should-not-be-created"))
    # Goal-boundary rituals run through the manager (begin/reactivate); the
    # stub applies the real reactivation contract so the end-to-end assertion
    # on the reused record still verifies behavior, not the mock.
    mock_sm.begin_goal = AsyncMock()

    async def _faithful_reactivate(checkpoint, goal_record):
        goal_record.status = "running"
        goal_record.completed_at = None
        checkpoint.status = "running"

    mock_sm.reactivate_goal = AsyncMock(side_effect=_faithful_reactivate)
    mock_sm.save = AsyncMock()
    mock_sm.record_iteration = AsyncMock()
    mock_sm.finalize_goal = AsyncMock()
    mock_sm.close = AsyncMock()
    mock_ce = _make_mock_ce()

    with (
        patch(
            "soothe.sloop.strange_loop.StrangeLoopStateManager",
            return_value=mock_sm,
        ),
        patch(
            "soothe.context.engine.ContextEngine",
            return_value=mock_ce,
        ),
        patch(
            "soothe.sloop.strange_loop.LoopRuntimeContext",
            side_effect=_capturing_runtime_context,
        ),
        patch(
            "soothe.sloop.orchestrator.runner.invoke_strange_loop_graph",
            new_callable=AsyncMock,
        ),
    ):
        loop = StrangeLoop(mock_core, SootheConfig())

        _ = [
            evt
            async for evt in loop.run_with_progress(
                goal="Bridge appro",
                thread_id="t",
                clarification_answer=True,
                clarification_answers=["Bridge appro → Extend server + migrate"],
            )
        ]

    # The parked goal record is reused — start_new_goal never runs, so the
    # goal id stays the one the relay entries are tagged with.
    mock_sm.start_new_goal.assert_not_called()
    ctx_goal = captured["goal_record"]
    assert ctx_goal is parked_goal
    assert ctx_goal.goal_id == "01a234b8-6c0e-78d0-b9ce-01561751743c_goal_0"
    assert ctx_goal.status == "running"
    assert ctx_goal.completed_at is None
