"""`/goals` history renders goal-boundary telemetry (IG-836)."""

from __future__ import annotations

from typing import Any

import pytest

from soothe_cli.tui.app._history import _HistoryMixin
from soothe_cli.tui.app._types import _LoopHistoryPayload


class _GoalHistoryHost(_HistoryMixin):
    """Minimal host capturing the mounted `/goals` message."""

    def __init__(self, goals: tuple[dict[str, Any], ...]) -> None:
        self._lc_loop_id = "loop-1"
        self._session_state = None
        self._daemon_session = None
        self.mounted: list[str] = []
        self._payload = _LoopHistoryPayload([], 0, goals)

    async def _fetch_loop_history_data(self, loop_id: str) -> _LoopHistoryPayload:  # noqa: ARG002
        return self._payload

    async def _mount_message(self, message: Any) -> Any:
        self.mounted.append(str(getattr(message, "_content", message)))
        return message


@pytest.mark.asyncio
async def test_goal_history_shows_duration_and_tokens() -> None:
    host = _GoalHistoryHost(
        (
            {
                "goal_text": "read 10 lines of readme",
                "status": "completed",
                "card_count": 3,
                "duration_ms": 1500,
                "tokens_used": 12_500,
                "goal_completion": "done",
            },
        )
    )

    await host._show_goal_history()

    rendered = host.mounted[-1]
    assert "duration: 1.5s" in rendered
    assert "tokens: 12.5K" in rendered
    assert "cards: 3" in rendered


@pytest.mark.asyncio
async def test_goal_history_omits_telemetry_when_absent() -> None:
    host = _GoalHistoryHost(
        (
            {
                "goal_text": "legacy goal",
                "status": "completed",
                "card_count": 1,
            },
        )
    )

    await host._show_goal_history()

    rendered = host.mounted[-1]
    assert "duration:" not in rendered
    assert "tokens:" not in rendered
