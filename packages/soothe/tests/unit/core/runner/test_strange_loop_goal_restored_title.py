"""Clarification-resume turns retitle step cards.

The resume turn's input is the *answer*; the step-card title must compose
from the restored original goal once the loop emits `goal_restored`. The
event is consumed by the runner and never forwarded to the wire.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from soothe.events import STRANGE_LOOP_STEP_STARTED
from soothe.runner._runner_strange_loop import StrangeLoopMixin
from soothe.sloop.utils.step_title import ROOT_STEP_TITLE


class _BareStrangeLoopMixin(StrangeLoopMixin):
    """Minimal mixin host for ``_run_strange_loop`` unit tests."""

    def __init__(self) -> None:
        self._agent = MagicMock()
        self._planner = MagicMock()
        self._config = MagicMock()
        self._current_thread_id = "thread-1"
        self._client_loop_id_for_stream = "loop-1"
        self._intent_classifier = None
        self._materialize_core_agent = AsyncMock(return_value=self._agent)
        self.get_sloop_shared_pool = AsyncMock(return_value=None)


class _ResumeRetitleStrangeLoop:
    """Fake StrangeLoop: goal_restored then one step_started event."""

    def __init__(self, **_kwargs: Any) -> None:
        pass

    async def run_with_progress(self, **_kwargs: Any):
        yield ("goal_restored", {"goal": "discuss the dashboard redesign"})
        yield (
            "step_started",
            {
                "step_id": "SYR-01",
                "description": ROOT_STEP_TITLE,
                "context_percentage_consumed": 0.0,
            },
        )


class _NoRestoreStrangeLoop:
    """Fake StrangeLoop: step_started without any goal_restored event."""

    def __init__(self, **_kwargs: Any) -> None:
        pass

    async def run_with_progress(self, **_kwargs: Any):
        yield (
            "step_started",
            {
                "step_id": "SYR-01",
                "description": ROOT_STEP_TITLE,
                "context_percentage_consumed": 0.0,
            },
        )


def _extract_custom_data(chunks: list[tuple]) -> list[dict[str, Any]]:
    return [
        chunk[2]
        for chunk in chunks
        if isinstance(chunk, tuple) and len(chunk) >= 3 and chunk[1] == "custom"
    ]


async def _run(mixin: StrangeLoopMixin, fake: type, text: str) -> list[tuple]:
    heartbeat = MagicMock()
    heartbeat.stop = AsyncMock()
    with (
        patch("soothe.sloop.strange_loop.StrangeLoop", fake),
        patch(
            "soothe.sloop.clarification.runtime_factory.build_clarification_policy_for_runner",
            return_value=MagicMock(),
        ),
        patch(
            "soothe.runner._runner_strange_loop._start_loop_heartbeat",
            return_value=heartbeat,
        ),
    ):
        return [c async for c in mixin._run_strange_loop(text, thread_id="t1")]


@pytest.mark.asyncio
async def test_step_title_composes_from_restored_goal() -> None:
    """After goal_restored, the step card shows the original goal, not the answer."""
    chunks = await _run(_BareStrangeLoopMixin(), _ResumeRetitleStrangeLoop, "Rust→WASM web UI")
    step_events = [
        d for d in _extract_custom_data(chunks) if d.get("type") == STRANGE_LOOP_STEP_STARTED
    ]
    assert step_events, "Expected a step_started event in output"
    assert step_events[0]["description"] == (f"{ROOT_STEP_TITLE}: discuss the dashboard redesign")
    # The internal goal_restored event is consumed, never forwarded.
    assert not any(d.get("type") == "goal_restored" for d in _extract_custom_data(chunks))


@pytest.mark.asyncio
async def test_step_title_without_restore_uses_turn_input() -> None:
    """No goal_restored event — the turn input remains the title goal."""
    chunks = await _run(_BareStrangeLoopMixin(), _NoRestoreStrangeLoop, "build an autopilot engine")
    step_events = [
        d for d in _extract_custom_data(chunks) if d.get("type") == STRANGE_LOOP_STEP_STARTED
    ]
    assert step_events
    assert step_events[0]["description"] == f"{ROOT_STEP_TITLE}: build an autopilot engine"
