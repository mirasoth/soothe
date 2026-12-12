"""Tests for the follow-on confirm → daemon-owned turn attach contract.

The follow-on confirm is a control-plane signal: the daemon enqueues and runs
the continuation goal (agent mode, or a plan-mode goal for "Draft a plan")
without a client `loop_input`. Two invariants keep the TUI honest about it:

* `confirm_pending_follow_on` reports whether the daemon accepted the signal, so
  a refused confirm keeps the decision surface mounted instead of pretending a
  turn is running.
* `attach_confirmed_follow_on_turn` starts an attach-only reader for that
  daemon-owned turn — otherwise its frames queue unread and the plan step only
  surfaces after the operator types again.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from soothe_cli.tui.app._execution import _ExecutionMixin
from soothe_cli.tui.app._messages_mixin import _MessagesMixin

_HANDOFF = {
    "follow_on_id": "fol_abc123",
    "kind": "exec",
    "goal_prompt": "do the thing",
    "confirmation": "user",
}


class _ConfirmApp(_MessagesMixin):
    """Minimal mixin host for `confirm_pending_follow_on`."""

    def __init__(self, session: Any = None) -> None:
        self._pending_follow_on: dict[str, Any] | None = None
        self._daemon_session = session
        self.notifications: list[tuple[str, str]] = []

    def notify(
        self,
        message: str,
        *,
        severity: str = "information",
        timeout: float | None = None,
        **kwargs: Any,
    ) -> None:
        self.notifications.append((message, severity))


class _AttachApp(_ExecutionMixin):
    """Minimal mixin host for `attach_confirmed_follow_on_turn`."""

    def __init__(self, *, running: bool = False, session: Any = object()) -> None:
        self._exit = False
        self._daemon_session = session
        self._agent_running = running
        self._ui_adapter = object()
        self._session_state = object()
        self.backend_ready = True
        self.spinners: list[str] = []
        self.sent: list[tuple[str, bool]] = []
        self.overrides: list[str | None] = []

    def _runtime_backend_ready(self) -> bool:
        return self.backend_ready

    async def _set_spinner(self, status: str, **kwargs: Any) -> None:
        self.spinners.append(status)

    async def _send_to_agent(self, message: str, **kwargs: Any) -> None:
        self.sent.append((message, bool(kwargs.get("skip_daemon_send_turn"))))
        self.overrides.append(kwargs.get("interaction_mode_override"))


@pytest.mark.asyncio
async def test_confirm_reports_daemon_acceptance() -> None:
    session = MagicMock()
    session.send_follow_on_confirm = AsyncMock()
    app = _ConfirmApp(session)
    app._pending_follow_on = dict(_HANDOFF)

    assert await app.confirm_pending_follow_on(dict(_HANDOFF), as_mode="plan") is True
    session.send_follow_on_confirm.assert_awaited_once_with("fol_abc123", as_mode="plan")
    assert app._pending_follow_on is None
    assert app.notifications == []


@pytest.mark.asyncio
async def test_confirm_falls_back_to_pending_state() -> None:
    session = MagicMock()
    session.send_follow_on_confirm = AsyncMock()
    app = _ConfirmApp(session)
    app._pending_follow_on = dict(_HANDOFF)

    assert await app.confirm_pending_follow_on(None) is True
    session.send_follow_on_confirm.assert_awaited_once_with("fol_abc123", as_mode="agent")


@pytest.mark.asyncio
async def test_confirm_reports_send_failure() -> None:
    session = MagicMock()
    session.send_follow_on_confirm = AsyncMock(side_effect=RuntimeError("wire down"))
    app = _ConfirmApp(session)

    assert await app.confirm_pending_follow_on(dict(_HANDOFF), as_mode="plan") is False
    assert [severity for _message, severity in app.notifications] == ["warning"]


@pytest.mark.asyncio
async def test_confirm_reports_missing_session() -> None:
    app = _ConfirmApp(None)

    assert await app.confirm_pending_follow_on(dict(_HANDOFF)) is False
    assert [severity for _message, severity in app.notifications] == ["warning"]


@pytest.mark.asyncio
async def test_confirm_reports_missing_handoff_id() -> None:
    session = MagicMock()
    session.send_follow_on_confirm = AsyncMock()
    app = _ConfirmApp(session)

    assert await app.confirm_pending_follow_on({"kind": "exec"}) is False
    session.send_follow_on_confirm.assert_not_awaited()
    assert [severity for _message, severity in app.notifications] == ["warning"]


@pytest.mark.asyncio
async def test_attach_starts_reader_without_sending_a_turn() -> None:
    """The daemon owns the goal — the TUI must attach, never re-send."""
    app = _AttachApp()

    await app.attach_confirmed_follow_on_turn()

    assert app.sent == [("", True)]
    assert app.spinners == ["Submitting"]
    # No continuation mode was confirmed → the sticky composer mode labels it.
    assert app.overrides == [None]


@pytest.mark.asyncio
async def test_attach_labels_a_plan_continuation() -> None:
    """RFC-LOOP-031 D10: a "Draft a plan" confirmation runs a daemon-owned
    plan-mode turn; the attach reader must not inherit the sticky composer
    mode (which is always reset to agent after a decision)."""
    app = _AttachApp()

    await app.attach_confirmed_follow_on_turn(as_mode="plan")

    assert app.sent == [("", True)]
    assert app.overrides == ["plan"]


@pytest.mark.asyncio
async def test_attach_labels_an_agent_continuation_without_override() -> None:
    app = _AttachApp()

    await app.attach_confirmed_follow_on_turn(as_mode="agent")

    assert app.overrides == [None]


@pytest.mark.asyncio
async def test_attach_skipped_while_a_turn_is_running() -> None:
    """An in-flight reader owns the socket; its teardown attaches instead."""
    app = _AttachApp(running=True)

    await app.attach_confirmed_follow_on_turn()

    assert app.sent == []
    assert app.spinners == []


@pytest.mark.asyncio
async def test_attach_skipped_without_daemon_session() -> None:
    app = _AttachApp(session=None)

    await app.attach_confirmed_follow_on_turn()

    assert app.sent == []
    assert app.spinners == []


@pytest.mark.asyncio
async def test_attach_skipped_when_backend_not_ready() -> None:
    app = _AttachApp()
    app.backend_ready = False

    await app.attach_confirmed_follow_on_turn()

    assert app.sent == []
    assert app.spinners == []
