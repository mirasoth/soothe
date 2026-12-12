"""Tests for ApprovalDockBar (IG-796) and the submit-relocation wiring."""

from __future__ import annotations

from typing import Any

import pytest
from textual.app import App, ComposeResult
from textual.containers import Vertical
from textual.widgets import Static

from soothe_cli.tui.focus import FocusCoordinator
from soothe_cli.tui.widgets.approval_dock import ApprovalDockBar
from soothe_cli.tui.widgets.messages.structured_ask_user import StructuredAskUserWidget


def _card(name: str, idx: int = 0, origin: str = "tool_approval") -> StructuredAskUserWidget:
    return StructuredAskUserWidget(
        step_id=f"step-{idx}",
        questions=[
            {
                "question": f"Approve {name} (arg=1)?",
                "header": f"Approve {name} (arg=1)",
                "options": [{"label": "Approve"}, {"label": "Reject"}],
            }
        ],
        widget_id=f"card-{idx}",
        id=f"card-{idx}",
        origin_node=origin,
        allow_custom=False,
    )


class _DockApp(App[None]):
    """Minimal harness hosting the approval dock (coordinator bound like SootheApp)."""

    def __init__(self) -> None:
        super().__init__()
        self.dock = ApprovalDockBar(id="approval-dock")
        self._focus_coordinator = FocusCoordinator(self)
        self._composer_mode = "auto"

    def compose(self) -> ComposeResult:
        with Vertical():
            yield self.dock


# ---------------------------------------------------------------------------
# Dock lifecycle
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_push_first_card_is_head_and_visible() -> None:
    app = _DockApp()
    async with app.run_test() as pilot:
        await pilot.pause()
        dock = app.dock
        assert dock.pending_count == 0
        assert dock.display is False

        card = _card("run_command", 0)
        assert await dock.push_card(card) is True
        await pilot.pause()

        assert dock.pending_count == 1
        assert dock.head_widget is card
        assert dock.display is True
        assert card.is_mounted
        header = dock.query_one("#approval-dock-header")
        assert "1 pending" in str(header.render())


@pytest.mark.asyncio
async def test_push_second_card_renders_waiting_row_head_first() -> None:
    app = _DockApp()
    async with app.run_test() as pilot:
        await pilot.pause()
        dock = app.dock
        card_a = _card("run_command", 0)
        card_b = _card("write_file", 1)
        assert await dock.push_card(card_a) is True
        assert await dock.push_card(card_b) is True
        await pilot.pause()

        assert dock.pending_count == 2
        assert dock.head_widget is card_a
        # Only the head card is mounted; the queued one is a waiting row.
        assert card_a.is_mounted
        assert not card_b.is_mounted
        rows = list(dock.query(".approval-dock-waiting"))
        assert len(rows) == 1
        # Waiting rows use the short tool label, not the full header.
        assert "write_file" in str(rows[0].render())
        assert "arg=1" not in str(rows[0].render())
        header = dock.query_one("#approval-dock-header")
        assert "2 pending" in str(header.render())


@pytest.mark.asyncio
async def test_push_same_card_twice_is_deduped() -> None:
    app = _DockApp()
    async with app.run_test() as pilot:
        await pilot.pause()
        dock = app.dock
        card = _card("run_command", 0)
        assert await dock.push_card(card) is True
        assert await dock.push_card(card) is False
        await pilot.pause()
        assert dock.pending_count == 1


@pytest.mark.asyncio
async def test_pop_head_keeps_next_card_waiting_until_promote() -> None:
    app = _DockApp()
    async with app.run_test() as pilot:
        await pilot.pause()
        dock = app.dock
        card_a = _card("run_command", 0)
        card_b = _card("write_file", 1)
        card_c = _card("read_file", 2)
        await dock.push_card(card_a)
        await dock.push_card(card_b)
        await dock.push_card(card_c)
        await pilot.pause()

        assert await dock.pop_card(card_a) is True
        await pilot.pause()

        # The resume turn owns promotion: both remaining cards stay queued.
        assert dock.pending_count == 2
        assert dock.head_widget is card_b
        assert not card_b.is_mounted
        assert not card_c.is_mounted
        assert len(list(dock.query(".approval-dock-waiting"))) == 2

        assert await dock.promote_next() is True
        await pilot.pause()
        assert card_b.is_mounted
        assert not card_c.is_mounted
        assert len(list(dock.query(".approval-dock-waiting"))) == 1
        children = [c.id or type(c).__name__ for c in dock.children]
        assert (
            children.index("approval-dock-header")
            < children.index("card-1")
            < children.index("_WaitingRow")
        )
        assert await dock.pop_card(card_a) is False


@pytest.mark.asyncio
async def test_promote_next_is_noop_without_waiting_cards() -> None:
    app = _DockApp()
    async with app.run_test() as pilot:
        await pilot.pause()
        dock = app.dock
        card = _card("run_command", 0)
        await dock.push_card(card)
        await pilot.pause()
        assert await dock.promote_next() is False
        # Empty dock: also a no-op.
        await dock.pop_card(card)
        assert await dock.promote_next() is False


@pytest.mark.asyncio
async def test_clear_pending_empties_the_dock() -> None:
    app = _DockApp()
    async with app.run_test() as pilot:
        await pilot.pause()
        dock = app.dock
        await dock.push_card(_card("run_command", 0))
        await dock.push_card(_card("write_file", 1))
        await pilot.pause()
        assert dock.pending_count == 2

        dock.clear_pending()
        await pilot.pause()

        assert dock.pending_count == 0
        assert dock.head_widget is None
        assert dock.display is False
        assert not list(dock.query(".approval-dock-waiting"))


@pytest.mark.asyncio
async def test_push_autofocuses_head_card() -> None:
    """Any docked head card takes focus on push, regardless of mode/origin."""
    app = _DockApp()
    async with app.run_test() as pilot:
        await pilot.pause()
        dock = app.dock
        card = _card("run_command", 0)
        await dock.push_card(card)
        await dock.push_card(_card("write_file", 1))
        await pilot.pause()
        assert app.focused is dock.head_widget


@pytest.mark.asyncio
async def test_tool_approval_autofocuses_head() -> None:
    """Tool approval head card takes focus on push (mode-independent)."""
    app = _DockApp()
    async with app.run_test() as pilot:
        await pilot.pause()
        dock = app.dock
        card = _card("run_command", 0)
        await dock.push_card(card)
        await pilot.pause()
        assert app.focused is card


@pytest.mark.asyncio
async def test_ask_user_card_autofocuses() -> None:
    """A generic ask_user card also takes focus on push."""
    app = _DockApp()
    async with app.run_test() as pilot:
        await pilot.pause()
        dock = app.dock
        card = _card("Which option?", 0, origin="execute")
        await dock.push_card(card)
        await pilot.pause()
        assert app.focused is card


@pytest.mark.asyncio
async def test_submitted_card_repush_does_not_steal_focus() -> None:
    """A late re-emit that re-pushes an already-submitted card must not
    yank focus (the card is a record, not a pending decision)."""
    app = _DockApp()
    async with app.run_test() as pilot:
        await pilot.pause()
        dock = app.dock
        card = _card("run_command", 0)
        card._submitted = True  # noqa: SL001
        await dock.push_card(card)
        await pilot.pause()
        assert app.focused is not card


@pytest.mark.asyncio
async def test_promoted_card_autofocuses() -> None:
    """promote_next re-focuses the new head card."""
    app = _DockApp()
    async with app.run_test() as pilot:
        await pilot.pause()
        dock = app.dock
        card_a = _card("run_command", 0)
        card_b = _card("write_file", 1)
        await dock.push_card(card_a)
        await dock.push_card(card_b)
        await pilot.pause()
        assert app.focused is card_a

        await dock.pop_card(card_a)
        await pilot.pause()
        assert dock.head_widget is card_b
        assert not card_b.is_mounted

        # The resume-turn cleanup promotes; that is when focus moves.
        assert await dock.promote_next() is True
        await pilot.pause()
        assert app.focused is card_b


@pytest.mark.asyncio
async def test_focus_returns_to_input_via_tab() -> None:
    """The card joins the focus chain: Tab moves focus onward normally."""
    from textual.widgets import Input

    class _InputApp(_DockApp):
        def compose(self) -> ComposeResult:
            with Vertical():
                yield self.dock
                yield Input(id="chat-input")

    app = _InputApp()
    async with app.run_test() as pilot:
        await pilot.pause()
        dock = app.dock
        card = _card("run_command", 0)
        await dock.push_card(card)
        await pilot.pause()
        assert app.focused is card
        await pilot.press("tab")
        await pilot.pause()
        assert app.focused is not card


@pytest.mark.asyncio
async def test_pop_releases_head_claim_so_chat_input_can_refocus() -> None:
    """Regression (Critical): the popped head's APPROVAL_HEAD claim must be
    released before the card is removed from the dock list.

    The answered card is re-mounted into the transcript (still mounted), so
    the coordinator's unmounted-claim pruning never fires. If pop_card keeps
    the claim, every later CHAT_INPUT refocus is silently dropped forever.
    """
    from textual.widgets import TextArea

    from soothe_cli.tui.focus import FocusPriority

    class _ClaimApp(_DockApp):
        def compose(self) -> ComposeResult:
            with Vertical():
                yield self.dock
                yield TextArea(id="chat-input")

    app = _ClaimApp()
    async with app.run_test() as pilot:
        await pilot.pause()
        dock = app.dock
        coordinator = app._focus_coordinator
        card = _card("run_command", 0)
        await dock.push_card(card)
        await pilot.pause()

        # While pending, the strong claim blocks the weak chat-input request.
        chat = app.query_one("#chat-input", TextArea)
        assert not coordinator.request_focus(chat, FocusPriority.CHAT_INPUT, reason="test")

        # Answer: pop the head, then re-mount it into the transcript (the
        # production relocation in _handle_clarification_submitted).
        assert await dock.pop_card(card) is True
        await app.mount(card)
        await pilot.pause()
        assert card.is_mounted

        # The claim is gone: the weaker chat-input refocus is no longer blocked.
        assert coordinator.request_focus(chat, FocusPriority.CHAT_INPUT, reason="test")
        for _ in range(3):
            await pilot.pause(0.05)
        assert app.focused is chat


# ---------------------------------------------------------------------------
# Focus restoration vs. autofocus: cursor reactivation must not steal
# ---------------------------------------------------------------------------


class _FakeAdapter:
    """Adapter stand-in exposing only the dock (matches app attribute usage)."""

    def __init__(self, dock: ApprovalDockBar) -> None:
        self._approval_dock = dock


class _StealApp(App[None]):
    """Harness with a real ChatTextArea + coordinator-bound approval dock."""

    def __init__(self) -> None:
        super().__init__()
        self.dock = ApprovalDockBar(id="approval-dock")
        self._focus_coordinator = FocusCoordinator(self)
        self._composer_mode = "auto"
        self._ui_adapter = _FakeAdapter(self.dock)

    def compose(self) -> ComposeResult:
        from soothe_cli.tui.widgets.chat_input import ChatTextArea

        with Vertical():
            yield self.dock
            yield ChatTextArea(id="chat-input")


@pytest.mark.asyncio
async def test_cursor_reactivation_keeps_card_focus() -> None:
    """Turn teardown (set_cursor_active(True)) must not steal card focus."""
    from soothe_cli.tui.widgets.chat_input import ChatTextArea

    app = _StealApp()
    async with app.run_test() as pilot:
        await pilot.pause()
        dock = app.dock
        card = _card("run_command", 0)
        await dock.push_card(card)
        await pilot.pause()
        assert app.focused is card

        text_area = app.query_one("#chat-input", ChatTextArea)
        text_area.set_app_focus(has_focus=True)
        await pilot.pause()
        assert app.focused is card


@pytest.mark.asyncio
async def test_chat_refocus_loses_when_it_races_card_convergence() -> None:
    """Cursor reactivation racing the card's convergence request cannot win.

    This is the reported failure mode: the teardown refocus used to land after
    the card's fire-once autofocus and steal focus back. The card's protected
    region claim drops the weaker CHAT_INPUT request outright.
    """
    from soothe_cli.tui.widgets.chat_input import ChatTextArea

    app = _StealApp()
    async with app.run_test() as pilot:
        await pilot.pause()
        dock = app.dock
        card = _card("run_command", 0)
        await dock.push_card(card)
        text_area = app.query_one("#chat-input", ChatTextArea)
        text_area.set_app_focus(has_focus=True)
        for _ in range(4):
            await pilot.pause(0.05)
        assert app.focused is card


@pytest.mark.asyncio
async def test_cursor_reactivation_steals_when_no_approval_pending() -> None:
    """Without a pending card, cursor reactivation focuses the input as before."""
    from soothe_cli.tui.widgets.chat_input import ChatTextArea

    app = _StealApp()
    async with app.run_test() as pilot:
        await pilot.pause()
        dock = app.dock
        card = _card("run_command", 0)
        await dock.push_card(card)
        await pilot.pause()
        assert app.focused is card

        # Card answered → dock empty → input convenience restored.
        await dock.pop_card(card)
        await pilot.pause()

        text_area = app.query_one("#chat-input", ChatTextArea)
        text_area.set_app_focus(has_focus=True)
        await pilot.pause()
        assert app.focused is text_area


@pytest.mark.asyncio
async def test_cursor_reactivation_blocked_by_pending_card_in_auto_mode() -> None:
    """Auto mode cards also autofocus; reactivation cannot steal focus back."""
    from soothe_cli.tui.widgets.chat_input import ChatTextArea

    app = _StealApp()
    app._composer_mode = "auto"
    async with app.run_test() as pilot:
        await pilot.pause()
        dock = app.dock
        card = _card("run_command", 0)
        await dock.push_card(card)
        await pilot.pause()
        assert app.focused is card

        text_area = app.query_one("#chat-input", ChatTextArea)
        text_area.set_app_focus(has_focus=True)
        await pilot.pause()
        assert app.focused is card


# ---------------------------------------------------------------------------
# Submit handler wiring: decided card relocates dock → transcript
# ---------------------------------------------------------------------------


class _FakeDock:
    """Records pop_card calls from the submit handler."""

    def __init__(self) -> None:
        self.popped: list[Any] = []
        self.has_pending = False
        self.promoted = 0

    async def pop_card(self, widget: Any) -> bool:  # noqa: ANN401
        self.popped.append(widget)
        return True

    async def promote_next(self) -> bool:
        self.promoted += 1
        return False


class _AdapterWithDock:
    """Fake adapter with a bound dock and a recording transcript mount."""

    def __init__(self) -> None:
        self._current_step_messages: dict = {}
        self._clarification_input_by_step: dict = {}
        self._clarification_answers_pending: list[str] | None = None
        self._clarification_pending = False
        self._approval_dock = _FakeDock()
        self.mounted_to_transcript: list[Any] = []

    async def _mount_message(self, widget: Any) -> None:  # noqa: ANN401
        self.mounted_to_transcript.append(widget)


class _RelocationHarness:
    """Minimal stand-in exercising _handle_clarification_submitted with a dock."""

    def __init__(self) -> None:
        self._composer_mode = "ask"
        self._status_bar = None
        self._ui_adapter = _AdapterWithDock()
        self.sent: list[str] = []
        self._agent_running = False

    def notify(self, *_args: Any, **_kwargs: Any) -> None:  # noqa: ANN401
        pass

    async def _set_spinner(self, status: Any, **_kwargs: Any) -> None:  # noqa: ANN401
        pass

    async def _resolve_default_clarification_mode(self) -> str:
        return "auto"

    async def _send_to_agent(self, message: str, **_kwargs: Any) -> None:  # noqa: ANN401
        self.sent.append(message)


@pytest.mark.asyncio
async def test_submit_relocates_card_from_dock_to_transcript() -> None:
    from soothe_cli.tui.app._execution import _ExecutionMixin

    class _Harness(_RelocationHarness, _ExecutionMixin):
        pass

    app = _Harness()
    adapter = app._ui_adapter
    card = _card("run_command", 0)
    adapter._clarification_input_by_step["step-0"] = card

    event = StructuredAskUserWidget.Submitted(
        step_id="step-0",
        questions=card._questions,
        answers=["Approve"],
        widget_id="card-0",
        origin_node="tool_approval",
    )
    await app.on_structured_ask_user_widget_submitted(event)

    # Decided card left the dock and became the transcript record.
    assert adapter._approval_dock.popped == [card]
    assert adapter.mounted_to_transcript == [card]
    # Answer still forwarded to the daemon.
    assert len(app.sent) == 1
    assert adapter._clarification_answers_pending == ["Approve"]
    # Promotion waits for the resume turn's cleanup.
    assert adapter._approval_dock.promoted == 0


@pytest.mark.asyncio
async def test_abandon_relocates_card_without_sending() -> None:
    from soothe_cli.tui.app._execution import _ExecutionMixin

    class _Harness(_RelocationHarness, _ExecutionMixin):
        pass

    app = _Harness()
    adapter = app._ui_adapter
    card = _card("run_command", 0)
    adapter._clarification_input_by_step["step-0"] = card
    # A live review card leaves the resume flag set on the adapter.
    adapter._clarification_pending = True
    adapter._clarification_answers_pending = ["stale answer"]

    event = StructuredAskUserWidget.Submitted(
        step_id="step-0",
        questions=card._questions,
        answers=[],  # abandon posts nothing
        widget_id="card-0",
        origin_node="tool_approval",
    )
    await app.on_structured_ask_user_widget_submitted(event)

    # Dismissed card still lands in the transcript (no-send semantics kept).
    assert adapter._approval_dock.popped == [card]
    assert adapter.mounted_to_transcript == [card]
    assert app.sent == []
    assert adapter._clarification_pending is False
    assert adapter._clarification_answers_pending is None
    # No resume turn is sent, so the next card is promoted here.
    assert adapter._approval_dock.promoted == 1


@pytest.mark.asyncio
async def test_abandon_keeps_resume_pending_while_another_card_waits() -> None:
    from soothe_cli.tui.app._execution import _ExecutionMixin

    class _Harness(_RelocationHarness, _ExecutionMixin):
        pass

    app = _Harness()
    adapter = app._ui_adapter
    card = _card("run_command", 0)
    adapter._clarification_input_by_step["step-0"] = card
    adapter._clarification_pending = True
    adapter._approval_dock.has_pending = True

    event = StructuredAskUserWidget.Submitted(
        step_id="step-0",
        questions=card._questions,
        answers=[],
        widget_id="card-0",
        origin_node="tool_approval",
    )
    await app.on_structured_ask_user_widget_submitted(event)

    assert app.sent == []
    assert adapter._clarification_pending is True
    assert adapter._approval_dock.promoted == 1


@pytest.mark.asyncio
async def test_second_answer_during_resume_turn_is_rejected() -> None:
    from soothe_cli.tui.app._execution import _ExecutionMixin

    class _Harness(_RelocationHarness, _ExecutionMixin):
        pass

    app = _Harness()
    app._agent_running = True
    adapter = app._ui_adapter
    card = _card("run_command", 0)
    adapter._clarification_input_by_step["step-0"] = card
    adapter._clarification_pending = True

    event = StructuredAskUserWidget.Submitted(
        step_id="step-0",
        questions=card._questions,
        answers=["Approve"],
        widget_id="card-0",
        origin_node="tool_approval",
    )
    await app.on_structured_ask_user_widget_submitted(event)

    assert app.sent == []
    assert adapter._approval_dock.popped == []
    assert adapter._clarification_pending is True


@pytest.mark.asyncio
async def test_finalize_during_resume_turn_queues_the_decision() -> None:
    """A human submit during a resume turn is queued, never dropped.

    Goes through the real ``_finalize()`` path (which disables the widget and
    posts ``Submitted(widget=self)``), unlike the synthetic-event test above.
    Loop c5a4: the previous re-arm-and-drop guard silently swallowed an
    Approve clicked while the previous turn was still streaming. The decision
    is now queued and re-submitted as soon as the turn goes idle.
    """
    import asyncio

    from soothe_cli.tui.app._execution import _ExecutionMixin

    class _Harness(_RelocationHarness, _ExecutionMixin):
        pass

    app = _Harness()
    app._agent_running = True
    adapter = app._ui_adapter

    widget = StructuredAskUserWidget(
        step_id="step-0",
        questions=[
            {
                "question": "Approve this tool call?",
                "header": "Tool approval",
                "options": [{"label": "Approve"}, {"label": "Reject"}],
            }
        ],
        origin_node="tool_approval",
        allow_custom=False,
        id="card-0",
    )
    adapter._clarification_input_by_step["step-0"] = widget

    # _finalize sets the submitted/disabled state and posts Submitted(widget=self).
    widget._finalize()  # noqa: SLF001
    assert widget._submitted is True  # noqa: SLF001
    assert widget.has_class("is-submitted")

    event = StructuredAskUserWidget.Submitted(
        step_id="step-0",
        questions=widget._questions,  # noqa: SLF001
        answers=["Approve"],
        widget_id="card-0",
        origin_node="tool_approval",
        widget=widget,
    )
    await app.on_structured_ask_user_widget_submitted(event)

    # Nothing was sent while the turn is running; the decision waits in the queue.
    assert app.sent == []
    assert adapter._approval_dock.popped == []
    assert app.__dict__["_deferred_clarification_submissions"]

    # The turn goes idle → the watcher sends the queued answer.
    app._agent_running = False
    await asyncio.sleep(0.6)
    assert len(app.sent) == 1
    assert app.__dict__["_deferred_clarification_submissions"] == []


@pytest.mark.asyncio
async def test_dock_header_names_plan_review() -> None:
    app = _DockApp()
    async with app.run_test() as pilot:
        await pilot.pause()
        dock = app.dock
        await dock.push_card(_card("draft plan", 0, origin="plan_mode_review"))
        await pilot.pause()

        header = dock.query_one("#approval-dock-header")
        assert "Plan review" in str(header.render())
        assert "Tool approval" not in str(header.render())


class _TightDockApp(App[None]):
    """Dock sharing a 12-row screen with a tall sibling chrome element."""

    DEFAULT_CSS = """
    #filler { height: 10; }
    """

    def __init__(self) -> None:
        super().__init__()
        self.dock = ApprovalDockBar(id="approval-dock")
        self._focus_coordinator = FocusCoordinator(self)
        self._composer_mode = "auto"

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static("filler", id="filler")
            yield self.dock


@pytest.mark.asyncio
async def test_dock_shrinks_when_siblings_consume_the_screen() -> None:
    app = _TightDockApp()
    async with app.run_test(size=(80, 12)) as pilot:
        await pilot.pause()
        dock = app.dock
        await dock.push_card(_card("run_command", 0))
        await pilot.pause()

        assert float(dock.styles.max_height.value) <= 2


@pytest.mark.asyncio
async def test_dock_cap_never_exceeds_the_static_cap_on_tall_terminals() -> None:
    """The viewport clamp only shrinks; it never widens past the static cap."""
    app = _TightDockApp()
    async with app.run_test(size=(80, 80)) as pilot:
        await pilot.pause()
        dock = app.dock
        await dock.push_card(_card("run_command", 0))
        await pilot.pause()

        assert float(dock.styles.max_height.value) == 56
