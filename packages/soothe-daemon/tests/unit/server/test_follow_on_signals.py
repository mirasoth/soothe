"""Unit tests for the follow-on handoff control signals.

The loop worker's control-plane branch (`follow_on_park` / `follow_on_confirm`
/ `follow_on_dismiss`) never starts a model turn: park records the handoff,
confirm validates and enqueues the continuation goal, dismiss drops it. An
organic user input starting a new goal turn voids the parked handoff.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from soothe_daemon.runtime.loop_dispatcher import LoopInputMessage
from soothe_daemon.server.handlers import DaemonHandlersMixin

_HANDOFF = {
    "follow_on_id": "fol_abc123",
    "kind": "exec",
    "goal_prompt": "do the thing",
    "plan_path": None,
    "origin_mode": "agent",
    "confirmation": "user",
}


class _StubDaemonHandlers:
    """Minimal stand-in exposing the mixin's follow-on signal handler."""

    def __init__(self) -> None:
        self._pending_follow_ons: dict[str, dict[str, Any]] = {}
        self._loop_input_dispatcher = AsyncMock()
        self._loop_input_dispatcher.enqueue = AsyncMock()
        self._query_engine = MagicMock()
        self._query_engine.hydrate_loop_seq = AsyncMock()
        self._query_engine.mark_loop_turn_starting = MagicMock()
        self._query_engine._loop_scoped_client_message = MagicMock(
            return_value={"type": "status", "state": "running", "loop_id": "loop-1"}
        )
        self._query_engine.run_query = AsyncMock()
        self._query_engine.clear_loop_turn_starting = MagicMock()
        self._convert_orphan_clarification_answer = AsyncMock(return_value=None)

    _handle_follow_on_signal = DaemonHandlersMixin._handle_follow_on_signal
    _delete_follow_on_park_rows = DaemonHandlersMixin._delete_follow_on_park_rows
    _void_parked_follow_on = DaemonHandlersMixin._void_parked_follow_on
    _process_loop_input_message = DaemonHandlersMixin._process_loop_input_message

    async def _broadcast(self, _msg: dict[str, Any]) -> None:
        return None


def _stub() -> _StubDaemonHandlers:
    return _StubDaemonHandlers()


async def test_park_records_valid_handoff() -> None:
    h = _stub()
    await h._handle_follow_on_signal("loop-1", "follow_on_park", {"follow_on": dict(_HANDOFF)})
    assert h._pending_follow_ons["loop-1"] == _HANDOFF
    h._loop_input_dispatcher.enqueue.assert_not_called()


async def test_park_ignores_malformed_handoff() -> None:
    h = _stub()
    await h._handle_follow_on_signal("loop-1", "follow_on_park", {"follow_on": {}})
    await h._handle_follow_on_signal("loop-1", "follow_on_park", {})
    await h._handle_follow_on_signal(
        "loop-1", "follow_on_park", {"follow_on": {"follow_on_id": "fol_x"}}
    )
    assert h._pending_follow_ons == {}
    h._loop_input_dispatcher.enqueue.assert_not_called()


async def test_confirm_enqueues_agent_continuation_and_consumes() -> None:
    h = _stub()
    h._pending_follow_ons["loop-1"] = dict(_HANDOFF)
    await h._handle_follow_on_signal(
        "loop-1",
        "follow_on_confirm",
        {"follow_on_id": "fol_abc123", "as_mode": "agent", "client_id": "c1"},
    )
    h._loop_input_dispatcher.enqueue.assert_awaited_once()
    loop_id, payload = h._loop_input_dispatcher.enqueue.await_args.args
    assert loop_id == "loop-1"
    assert isinstance(payload, LoopInputMessage)
    assert payload.type == "input"
    assert payload.text == "do the thing"
    assert payload.interaction_mode is None
    assert payload._follow_on_id == "fol_abc123"
    assert payload._auto_enqueued_exec is True
    assert "loop-1" not in h._pending_follow_ons


async def test_confirm_as_plan_sets_plan_interaction_mode() -> None:
    h = _stub()
    h._pending_follow_ons["loop-1"] = dict(_HANDOFF)
    await h._handle_follow_on_signal(
        "loop-1",
        "follow_on_confirm",
        {"follow_on_id": "fol_abc123", "as_mode": "plan"},
    )
    _, payload = h._loop_input_dispatcher.enqueue.await_args.args
    assert payload.interaction_mode == "plan"


async def test_confirm_without_parked_handoff_is_rejected() -> None:
    h = _stub()
    await h._handle_follow_on_signal("loop-1", "follow_on_confirm", {"follow_on_id": "fol_abc123"})
    h._loop_input_dispatcher.enqueue.assert_not_called()


async def test_confirm_with_id_mismatch_is_rejected() -> None:
    h = _stub()
    h._pending_follow_ons["loop-1"] = dict(_HANDOFF)
    await h._handle_follow_on_signal("loop-1", "follow_on_confirm", {"follow_on_id": "fol_other"})
    h._loop_input_dispatcher.enqueue.assert_not_called()
    assert h._pending_follow_ons["loop-1"] == _HANDOFF


async def test_dismiss_drops_matching_handoff() -> None:
    h = _stub()
    h._pending_follow_ons["loop-1"] = dict(_HANDOFF)
    await h._handle_follow_on_signal("loop-1", "follow_on_dismiss", {"follow_on_id": "fol_abc123"})
    assert "loop-1" not in h._pending_follow_ons
    h._loop_input_dispatcher.enqueue.assert_not_called()


async def test_dismiss_without_parked_handoff_is_noop() -> None:
    h = _stub()
    await h._handle_follow_on_signal("loop-1", "follow_on_dismiss", {"follow_on_id": "fol_abc123"})
    h._loop_input_dispatcher.enqueue.assert_not_called()


# ---------------------------------------------------------------------------
# Supersession void on organic input (loop 6f79)
# ---------------------------------------------------------------------------


async def test_void_drops_parked_handoff() -> None:
    h = _stub()
    h._pending_follow_ons["loop-1"] = dict(_HANDOFF)
    await h._void_parked_follow_on("loop-1", reason="organic input")
    assert h._pending_follow_ons == {}
    # The durable park row is voided at the dispatcher layer too, so a
    # restart cannot replay the superseded handoff (INV-3).
    h._loop_input_dispatcher.delete_parked_follow_on.assert_awaited_once_with("loop-1")


async def test_void_without_registry_still_clears_durable_rows() -> None:
    """RFC-LOOP-031 D6: park rows are sticky, so an empty registry does not
    mean an empty durable queue — a row enqueued but not yet replayed must be
    voided too."""
    h = _stub()
    await h._void_parked_follow_on("loop-1", reason="organic input")
    assert h._pending_follow_ons == {}
    h._loop_input_dispatcher.delete_parked_follow_on.assert_awaited_once_with("loop-1")


# ---------------------------------------------------------------------------
# Sticky park rows: consume / replace by handoff id (RFC-LOOP-031 D6/D9)
# ---------------------------------------------------------------------------


async def test_confirm_deletes_only_the_consumed_park_row() -> None:
    h = _stub()
    h._pending_follow_ons["loop-1"] = dict(_HANDOFF)
    await h._handle_follow_on_signal("loop-1", "follow_on_confirm", {"follow_on_id": "fol_abc123"})
    h._loop_input_dispatcher.delete_parked_follow_on_by_id.assert_awaited_once_with(
        "loop-1", "fol_abc123"
    )
    h._loop_input_dispatcher.delete_other_parked_follow_on.assert_not_awaited()


async def test_dismiss_deletes_only_the_consumed_park_row() -> None:
    h = _stub()
    h._pending_follow_ons["loop-1"] = dict(_HANDOFF)
    await h._handle_follow_on_signal("loop-1", "follow_on_dismiss", {"follow_on_id": "fol_abc123"})
    h._loop_input_dispatcher.delete_parked_follow_on_by_id.assert_awaited_once_with(
        "loop-1", "fol_abc123"
    )


async def test_rejected_confirm_keeps_durable_park_row() -> None:
    """A mismatched confirm consumed nothing — the park must stay replayable."""
    h = _stub()
    h._pending_follow_ons["loop-1"] = dict(_HANDOFF)
    await h._handle_follow_on_signal("loop-1", "follow_on_confirm", {"follow_on_id": "fol_other"})
    h._loop_input_dispatcher.delete_parked_follow_on_by_id.assert_not_awaited()
    h._loop_input_dispatcher.delete_parked_follow_on.assert_not_awaited()


async def test_dismiss_without_parked_handoff_keeps_durable_rows() -> None:
    h = _stub()
    await h._handle_follow_on_signal("loop-1", "follow_on_dismiss", {"follow_on_id": "fol_abc123"})
    h._loop_input_dispatcher.delete_parked_follow_on_by_id.assert_not_awaited()


async def test_new_park_voids_the_superseded_handoff_explicitly() -> None:
    """D9: a replacement never silently overwrites an unconfirmed park."""
    h = _stub()
    h._pending_follow_ons["loop-1"] = dict(_HANDOFF)
    newer = dict(_HANDOFF, follow_on_id="fol_new")
    await h._handle_follow_on_signal("loop-1", "follow_on_park", {"follow_on": newer})
    assert h._pending_follow_ons["loop-1"] == newer
    h._loop_input_dispatcher.delete_other_parked_follow_on.assert_awaited_once_with(
        "loop-1", "fol_new"
    )


async def test_reparking_the_same_handoff_deletes_nothing() -> None:
    """A replayed park row (restart recovery) must not void itself."""
    h = _stub()
    h._pending_follow_ons["loop-1"] = dict(_HANDOFF)
    await h._handle_follow_on_signal("loop-1", "follow_on_park", {"follow_on": dict(_HANDOFF)})
    h._loop_input_dispatcher.delete_other_parked_follow_on.assert_not_awaited()
    h._loop_input_dispatcher.delete_parked_follow_on.assert_not_awaited()


async def test_organic_input_voids_parked_handoff() -> None:
    """Loop 6f79 regression: the operator's typed "go" must void the park."""
    h = _stub()
    h._pending_follow_ons["loop-1"] = dict(_HANDOFF)
    with patch(
        "soothe_daemon.runtime.loop_dispatcher.bind_execution_thread_for_loop",
        return_value=AsyncMock(),
    ):
        await h._process_loop_input_message("loop-1", LoopInputMessage(text="go", client_id="c1"))
    assert h._pending_follow_ons == {}
    h._query_engine.run_query.assert_awaited_once()


async def test_enqueue_originated_input_keeps_parked_handoff() -> None:
    """Follow-on / fol_clar enqueued inputs carry follow_on_id — not organic."""
    h = _stub()
    h._pending_follow_ons["loop-1"] = dict(_HANDOFF)
    with patch(
        "soothe_daemon.runtime.loop_dispatcher.bind_execution_thread_for_loop",
        return_value=AsyncMock(),
    ):
        await h._process_loop_input_message(
            "loop-1",
            LoopInputMessage(text="continuation", _follow_on_id="fol_clar_other"),
        )
    assert h._pending_follow_ons["loop-1"] == _HANDOFF


async def test_clarification_answer_input_keeps_parked_handoff() -> None:
    """An in-place clarification answer resumes the same goal — no supersession."""
    h = _stub()
    h._pending_follow_ons["loop-1"] = dict(_HANDOFF)
    with patch(
        "soothe_daemon.runtime.loop_dispatcher.bind_execution_thread_for_loop",
        return_value=AsyncMock(),
    ):
        await h._process_loop_input_message(
            "loop-1",
            LoopInputMessage(
                text="Approve",
                clarification_answer=True,
                clarification_answers=["Approve"],
            ),
        )
    assert h._pending_follow_ons["loop-1"] == _HANDOFF
    h._convert_orphan_clarification_answer.assert_awaited_once()


async def test_auto_enqueued_exec_input_keeps_parked_handoff() -> None:
    """An enqueue-originated exec input carrying `_auto_enqueued_exec` but no
    `_follow_on_id` is not organic — it must not void a legitimate park."""
    h = _stub()
    h._pending_follow_ons["loop-1"] = dict(_HANDOFF)
    with patch(
        "soothe_daemon.runtime.loop_dispatcher.bind_execution_thread_for_loop",
        return_value=AsyncMock(),
    ):
        await h._process_loop_input_message(
            "loop-1",
            LoopInputMessage(text="continuation", _auto_enqueued_exec=True),
        )
    assert h._pending_follow_ons["loop-1"] == _HANDOFF


async def test_auto_resume_input_keeps_parked_handoff() -> None:
    """A synthetic auto-resume turn (`resume_interrupted`) is not an operator
    starting a new goal — the parked handoff must survive a daemon restart."""
    h = _stub()
    h._pending_follow_ons["loop-1"] = dict(_HANDOFF)
    with patch(
        "soothe_daemon.runtime.loop_dispatcher.bind_execution_thread_for_loop",
        return_value=AsyncMock(),
    ):
        await h._process_loop_input_message(
            "loop-1",
            LoopInputMessage(text="resume", resume_interrupted=True),
        )
    assert h._pending_follow_ons["loop-1"] == _HANDOFF
