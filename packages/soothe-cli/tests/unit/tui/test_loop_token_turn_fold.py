"""Regression tests for the accumulated loop-token total across turn boundaries.

Providers that ignore `stream_options.include_usage` never attach
`usage_metadata` to stream chunks, so the TUI's stream-derived turn stats are
zero for every turn. The accumulated status-bar total must still survive the
turn boundary by folding the authoritative per-goal total (learned from
StrangeLoop lifecycle events) into the baseline at turn end — otherwise
`_begin_loop_turn_tokens` wipes it and the bar falls back to 0.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from soothe_cli.runtime.state.session_stats import SessionStats
from soothe_cli.runtime.token_usage import TokenUsage
from soothe_cli.tui.app._history import _HistoryMixin
from soothe_cli.tui.app._ui import _UIMixin
from soothe_cli.tui.textual_adapter import _report_and_persist_tokens


class _FoldApp(_UIMixin):
    """Minimal host object wiring the app-level token callbacks for real."""

    def __init__(self) -> None:
        self._lc_loop_id = "loop-a"
        self._loop_token_scope_id = None
        self._loop_baseline_tokens = 0
        self._loop_goal_run_tokens = 0
        self._loop_turn_committed = False
        self._tokens_approximate = False
        self._inflight_turn_stats = None
        self._loading_widget = None
        self._status_bar = SimpleNamespace(
            set_tokens=lambda count, approximate=False: None,
        )
        self._ui_adapter = None
        # App-level callbacks (wired in `_startup` for the real app).
        self._on_turn_tokens = self._record_loop_turn_tokens
        self._get_loop_token_total = self._loop_token_total
        self._get_loop_token_breakdown = self._loop_token_breakdown
        self._token_event_trace = MagicMock()
        self._on_refresh_token_displays = MagicMock()


def _daemon_session() -> MagicMock:
    session = MagicMock()
    session.loop_id = "loop-a"
    session.aupdate_loop_state = AsyncMock(return_value={})
    return session


@pytest.mark.asyncio
async def test_turn_end_folds_authoritative_goal_run_without_stream_usage() -> None:
    """Zero stream stats must still commit the learned goal total to baseline."""
    app = _FoldApp()
    # Authoritative lifecycle events during the turn (step.completed /
    # strange_loop.completed carry cumulative per-goal totals).
    app._apply_authoritative_loop_tokens(73455)
    assert app._loop_token_total() == 73455

    await _report_and_persist_tokens(
        app,
        {"configurable": {"thread_id": "loop-a"}},
        daemon_session=_daemon_session(),
        turn_stats=SessionStats(),
    )

    assert app._loop_baseline_tokens == 73455
    assert app._loop_goal_run_tokens == 0
    assert app._loop_turn_committed is True

    # The next turn resets the per-goal counter but keeps the accumulation.
    app._begin_loop_turn_tokens()
    assert app._loop_token_total() == 73455


@pytest.mark.asyncio
async def test_interrupted_turn_folds_authoritative_total_as_approximate() -> None:
    """The interrupt path (approximate=True) folds the learned total too."""
    app = _FoldApp()
    app._apply_authoritative_loop_tokens(41405)

    await _report_and_persist_tokens(
        app,
        {"configurable": {"thread_id": "loop-a"}},
        daemon_session=_daemon_session(),
        shield=True,
        approximate=True,
        turn_stats=SessionStats(),
    )

    assert app._loop_baseline_tokens == 41405
    assert app._loop_token_total() == 41405
    assert app._tokens_approximate is True


@pytest.mark.asyncio
async def test_turn_end_without_learned_tokens_still_seeds_conversation_estimate() -> None:
    """Nothing learned anywhere: the conversation-estimate seed still fires."""
    app = _FoldApp()

    with patch(
        "soothe_cli.tui.textual_adapter.fetch_conversation_token_count",
        new=AsyncMock(return_value=500),
    ) as fetch:
        await _report_and_persist_tokens(
            app,
            {"configurable": {"thread_id": "loop-a"}},
            daemon_session=_daemon_session(),
            turn_stats=SessionStats(),
        )

    fetch.assert_awaited_once()
    assert app._loop_token_total() == 500
    assert app._tokens_approximate is True


@pytest.mark.asyncio
async def test_turn_end_with_stream_usage_still_folds_stream_stats() -> None:
    """Providers that stream usage keep the original fold path untouched."""
    app = _FoldApp()
    stats = SessionStats()
    stats.record_request(
        "test-model", TokenUsage(input_tokens=250, output_tokens=50, total_tokens=300)
    )

    await _report_and_persist_tokens(
        app,
        {"configurable": {"thread_id": "loop-a"}},
        daemon_session=_daemon_session(),
        turn_stats=stats,
    )

    assert app._loop_baseline_tokens == 300
    assert app._loop_goal_run_tokens == 0


def _viewer_app_with_recording_adapter() -> tuple[object, list[tuple[int, str, str]]]:
    """Build a bare app whose adapter records authoritative merges."""
    merges: list[tuple[int, str, str]] = []

    adapter = SimpleNamespace(
        _token_event_trace=MagicMock(),
        _apply_authoritative_loop_tokens=lambda total, *, source, token_source="": merges.append(
            (total, source, token_source)
        ),
    )
    app = object.__new__(_HistoryMixin)
    app._ui_adapter = adapter  # type: ignore[attr-defined]
    return app, merges


def test_viewer_merges_step_completed_token_total() -> None:
    app, merges = _viewer_app_with_recording_adapter()

    app._merge_stream_token_event(  # type: ignore[attr-defined]
        (),
        "custom",
        {
            "type": "soothe.cognition.strange_loop.step.completed",
            "step_id": "RZR-01",
            "total_tokens_used": 16254,
            "token_usage_source": "actual",
        },
    )

    assert merges == [(16254, "step_completed", "actual")]


def test_viewer_merges_completed_and_plan_phase_totals() -> None:
    app, merges = _viewer_app_with_recording_adapter()
    merge = app._merge_stream_token_event  # type: ignore[attr-defined]

    merge(
        (),
        "custom",
        {"type": "soothe.cognition.strange_loop.completed", "total_tokens_used": 73455},
    )
    merge(
        (),
        "custom",
        {
            "type": "soothe.cognition.strange_loop.plan.phase",
            "label": "Finalizing goal",
            "total_tokens_used": 73455,
        },
    )

    assert merges == [(73455, "completed", ""), (73455, "plan_phase", "")]


def test_viewer_ignores_non_token_frames() -> None:
    app, merges = _viewer_app_with_recording_adapter()
    merge = app._merge_stream_token_event  # type: ignore[attr-defined]

    # Namespaced (subgraph) frames are never authoritative loop totals.
    merge(
        ("sub",),
        "custom",
        {"type": "soothe.cognition.strange_loop.step.completed", "total_tokens_used": 1},
    )
    # Non-custom modes and non-dict payloads carry no totals.
    merge((), "messages", (MagicMock(), {}))
    merge((), "custom", "not-a-dict")
    # Unrelated custom event types are untouched.
    merge((), "custom", {"type": "soothe.card.updated"})

    assert merges == []
