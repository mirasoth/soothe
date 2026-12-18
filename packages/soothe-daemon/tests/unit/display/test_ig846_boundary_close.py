"""IG-846: one goal boundary per real goal; parked cards read as paused.

Loop 7e4b evidence: every clarification answer committed a ghost
`goal_boundary` whose `goal_text` was the answer itself, and each resume turn
re-created step cards in a fresh segment. A resume turn now closes the parked
boundary in place (original goal text kept, card segments merged), and
`step_card_reconcile` maps parked cards to a paused phase.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from soothe.display.card_ledger import (
    cards_to_mutations,
)
from soothe.display.transcript_types import MessageData, MessageType

from soothe_daemon.display.loop_card_manager import LoopCardManager
from soothe_daemon.display.step_card_reconcile import (
    StepOutcome,
    StepStatusContext,
    reconcile_step_cards,
)


def _step_card(step_id: str, *, phase: str = "running", card_id: str | None = None) -> MessageData:
    return MessageData(
        type=MessageType.STEP_PROGRESS,
        content="",
        id=card_id,
        step_progress_id=step_id,
        step_progress_description=f"step {step_id}",
        step_progress_phase=phase,
    )


def _step_started_event(step_id: str) -> dict:
    return {
        "kind": "event",
        "timestamp": "2026-12-17T09:57:45.000000+00:00",
        "data": {
            "type": "soothe.cognition.strange_loop.step.started",
            "step_id": step_id,
            "description": f"step {step_id}",
        },
    }


async def _seed_log_events(manager: LoopCardManager, loop_id: str, events: list[dict]) -> None:
    state = manager._buffers[loop_id]  # noqa: SLF001
    state.log_events = list(events)
    await manager._flush_buffers_to_ledger(loop_id, state)  # noqa: SLF001


@pytest.mark.asyncio
async def test_resume_turn_closes_parked_boundary_instead_of_appending(isolated_display_db) -> None:
    manager = LoopCardManager(SimpleNamespace(_runner=None))
    loop_id = "ig846_close"
    await manager.record_user_prompt(loop_id, "Build the rust overlay")

    # Pre-park step card (running), then the park boundary (IG-812 intact).
    # `append_mutations` is INSERT OR IGNORE on (loop_id, seq), so the create
    # must start from the ledger's live next_seq to land at all.
    ledger = await manager.ensure_for_loop(loop_id)
    pre_park = cards_to_mutations(
        [_step_card("VKV-01", card_id="msg-pre")], start_seq=ledger.next_seq()
    )
    await ledger.append_many(pre_park)
    await manager.commit_goal_boundary(
        loop_id,
        goal_text="Build the rust overlay",
        goal_completion="",
        status="awaiting_clarification",
        started_at="2026-12-17T09:39:00+00:00",
        duration_ms=1000,
        tokens_used=10,
    )
    assert len(ledger.boundaries) == 1

    # The resumed turn flips the step card to the paused phase (the binder's
    # IG-846 clarification-requested branch) — pre-fix this landed as a fresh
    # duplicate create in a new segment.
    await _seed_log_events(
        manager,
        loop_id,
        [
            {
                "kind": "event",
                "timestamp": "2026-12-17T09:57:45.000000+00:00",
                "data": {
                    "type": "soothe.loop.clarification.requested",
                    "step_id": "VKV-01",
                    "origin_node": "execute",
                    "mode": "manual",
                },
            }
        ],
    )

    # Answer turn terminal: closes the parked boundary with the original
    # goal text, not the answer text.
    closed = await manager.close_parked_boundary(
        loop_id,
        goal_completion="report body",
        status="completed",
        duration_ms=5000,
        tokens_used=2,
    )
    assert closed is True

    # One boundary per real goal; ghost goal text is gone.
    assert len(ledger.boundaries) == 1
    boundary = ledger.boundaries[0]
    assert boundary.data["goal_text"] == "Build the rust overlay"
    assert boundary.data["status"] == "completed"
    assert boundary.data["duration_ms"] == 6000
    assert boundary.data["tokens_used"] == 12
    assert boundary.data["goal_index"] == 0

    # Segments merged: the archived segment holds one card per step id and
    # the resumed turn's paused transition became an update of the pre-park
    # card (no duplicate create).
    archived, live = ledger.history_segments()
    assert len(archived) == 1
    boundary_cards = archived[0][1]
    step_cards = [c for c in boundary_cards if c.type is MessageType.STEP_PROGRESS]
    assert [c.id for c in step_cards] == ["msg-pre"]
    assert [c.step_progress_phase for c in step_cards] == ["paused"]
    assert live == []

    ops = [row.op for row in isolated_display_db.list_mutations(loop_id)]
    assert ops.count("goal_boundary") == 1
    # header, user create, step create, boundary, update (merged), boundary.
    assert ops.count("create") == 2
    assert "update" in ops


@pytest.mark.asyncio
async def test_close_parked_boundary_requires_a_parked_boundary(isolated_display_db) -> None:
    """Not parked → returns False; the caller (query engine) falls back to
    the append path (orphan answers are converted to continuation goals
    upstream and never reach the close call)."""
    manager = LoopCardManager(SimpleNamespace(_runner=None))
    loop_id = "ig846_fallback"
    await manager.record_user_prompt(loop_id, "first goal")
    # No boundary yet → nothing parked.
    assert await manager.close_parked_boundary(loop_id, goal_completion="done") is False
    await manager.commit_goal_boundary(
        loop_id,
        goal_text="first goal",
        goal_completion="done",
        status="completed",
    )
    ledger = await manager.ensure_for_loop(loop_id)
    assert len(ledger.boundaries) == 1
    # A completed boundary is not parked either — close refuses.
    assert await manager.close_parked_boundary(loop_id, goal_completion="done") is False
    assert len(ledger.boundaries) == 1


@pytest.mark.asyncio
async def test_resume_close_keeps_park_status_when_turn_parks_again(isolated_display_db) -> None:
    """A resume turn that parks again rewrites the same boundary — the ghost
    goal_index inflation from loop 7e4b (0,1,2,3 per answer cycle) is gone."""
    manager = LoopCardManager(SimpleNamespace(_runner=None))
    loop_id = "ig846_repark"
    await manager.record_user_prompt(loop_id, "original goal")
    await manager.commit_goal_boundary(
        loop_id,
        goal_text="original goal",
        goal_completion="",
        status="awaiting_clarification",
    )
    closed = await manager.close_parked_boundary(
        loop_id,
        goal_completion="",
        status="awaiting_clarification",
    )
    assert closed is True
    ledger = await manager.ensure_for_loop(loop_id)
    assert len(ledger.boundaries) == 1
    boundary = ledger.boundaries[0]
    assert boundary.data["status"] == "awaiting_clarification"
    assert boundary.data["goal_text"] == "original goal"
    assert boundary.data["goal_index"] == 0


class TestReconcilePausedCards:
    def _running_card(self) -> MessageData:
        return _step_card("VKV-01", phase="running", card_id="card-1")

    def test_parked_card_reads_paused_while_clarification_pending(self) -> None:
        context = StepStatusContext(
            outcomes={"VKV-01": StepOutcome(status="active", paused=True)},
            runner_active=False,
            clarification_pending=True,
        )
        result = reconcile_step_cards([self._running_card()], context, allow_running=True)
        assert result[0].step_progress_phase == "paused"
        assert result[0].step_summary == "Paused - awaiting clarification"

    def test_parked_card_interrupted_when_no_pending_clarification(self) -> None:
        context = StepStatusContext(
            outcomes={"VKV-01": StepOutcome(status="active", paused=True)},
            runner_active=False,
            clarification_pending=False,
        )
        result = reconcile_step_cards([self._running_card()], context, allow_running=True)
        assert result[0].step_progress_phase == "interrupted"

    def test_parked_card_stays_running_while_runner_active(self) -> None:
        context = StepStatusContext(
            outcomes={"VKV-01": StepOutcome(status="active", paused=True)},
            runner_active=True,
            clarification_pending=True,
        )
        result = reconcile_step_cards([self._running_card()], context, allow_running=True)
        assert result[0].step_progress_phase == "running"

    def test_unpaused_active_step_keeps_existing_semantics(self) -> None:
        context = StepStatusContext(
            outcomes={"VKV-01": StepOutcome(status="active", paused=False)},
            runner_active=False,
            clarification_pending=False,
        )
        result = reconcile_step_cards([self._running_card()], context, allow_running=True)
        assert result[0].step_progress_phase == "interrupted"
