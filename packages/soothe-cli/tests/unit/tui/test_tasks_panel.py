"""Tests for the `/tasks` background-task panel (IG-836)."""

from __future__ import annotations

from typing import Any

import pytest
from textual.app import App, ComposeResult
from textual.content import Content
from textual.widgets import Static

from soothe_cli.tui.widgets import tasks_panel


class _Session:
    """Minimal `TuiDaemonSession` stand-in for the panel."""

    def __init__(self, snapshot: dict[str, Any] | None, *, cancel_result: bool = True) -> None:
        self.snapshot = snapshot
        self.fetch_calls = 0
        self.cancel_calls: list[str] = []
        self._cancel_result = cancel_result

    async def fetch_task_snapshot(self, *, limit: int = 50) -> dict[str, Any] | None:  # noqa: ARG002
        self.fetch_calls += 1
        return self.snapshot

    async def cancel_cron_job(self, job_id: str) -> bool:
        self.cancel_calls.append(job_id)
        return self._cancel_result


def _snapshot() -> dict[str, Any]:
    return {
        "daemon_id": "daemon-1",
        "generated_at": "2026-12-12T00:00:00+00:00",
        "tasks": [
            {
                "task_id": "cron:job-1",
                "kind": "cron_job",
                "job_id": "job-1",
                "status": "running",
                "title": "nightly backup",
                "schedule_kind": "cron",
                "schedule_value": "0 3 * * *",
                "recurring": True,
                "next_run": "2026-12-13T03:00:00+00:00",
                "last_run": None,
                "run_count": 4,
                "priority": 50,
                "loop_id": "019f17e6-5432-4a91-b6f2-f265c9876543",
                "loop_live": True,
                "updated_at": "2026-12-12T00:00:00+00:00",
            },
            {
                "task_id": "loop:019f17e6-5432-4a91-b6f2-f265c9876543",
                "kind": "loop",
                "loop_id": "019f17e6-5432-4a91-b6f2-f265c9876543",
                "status": "running",
                "title": "refactor auth",
                "live": True,
                "goals": 2,
                "duration_ms": 1500,
                "human_messages": 1,
                "ai_messages": 3,
                "updated_at": "2026-12-12T00:00:00+00:00",
            },
        ],
        "totals": {"jobs": 1, "loops": 1, "live_loops": 1},
    }


class _HostApp(App):
    def compose(self) -> ComposeResult:
        yield Static("host")


def test_build_task_line_renders_cron_job() -> None:
    task = _snapshot()["tasks"][0]

    plain = tasks_panel.build_task_line(task).plain

    assert "running" in plain
    assert "cron" in plain
    assert "nightly backup" in plain
    assert "cron 0 3 * * *" in plain
    assert "runs 4" in plain
    assert "live" in plain


def test_build_task_line_renders_loop_with_duration() -> None:
    task = _snapshot()["tasks"][1]

    plain = tasks_panel.build_task_line(task).plain

    assert "loop" in plain
    assert "refactor auth" in plain
    assert "goals 2" in plain
    assert "1.5s" in plain
    assert "msgs 1/3" in plain


def test_build_task_line_keeps_markup_like_titles_literal() -> None:
    task = dict(_snapshot()["tasks"][0], title="fix [bold]auth[/] then [/]")

    plain = tasks_panel.build_task_line(task).plain

    assert "fix [bold]auth[/] then [/]" in plain


def test_build_task_line_falls_back_to_loop_id() -> None:
    task = dict(_snapshot()["tasks"][1], title="")

    plain = tasks_panel.build_task_line(task).plain

    assert "019f17e6" in plain


@pytest.mark.asyncio
async def test_panel_renders_rows_and_summary() -> None:
    session = _Session(_snapshot())
    app = _HostApp()

    async with app.run_test(size=(120, 40)) as pilot:
        screen = tasks_panel.TasksScreen(daemon_session=session)
        app.push_screen(screen)
        await pilot.pause()
        await screen._async_refresh()

        assert len(screen._rows) == 2
        assert screen._rows[0].has_class("task-row-selected")
        assert not screen._rows[1].has_class("task-row-selected")
        summary = screen.query_one("#tasks-summary", Static)
        assert "1 jobs" in Content.from_markup(str(summary.render())).plain


@pytest.mark.asyncio
async def test_panel_selection_moves_with_keys() -> None:
    session = _Session(_snapshot())
    app = _HostApp()

    async with app.run_test(size=(120, 40)) as pilot:
        screen = tasks_panel.TasksScreen(daemon_session=session)
        app.push_screen(screen)
        await pilot.pause()
        await screen._async_refresh()

        await pilot.press("down")
        assert screen._selected_index == 1
        assert screen._rows[1].has_class("task-row-selected")
        assert not screen._rows[0].has_class("task-row-selected")

        await pilot.press("up")
        assert screen._selected_index == 0
        assert screen._rows[0].has_class("task-row-selected")


@pytest.mark.asyncio
async def test_panel_cancel_key_cancels_selected_cron_job() -> None:
    session = _Session(_snapshot())
    app = _HostApp()

    async with app.run_test(size=(120, 40)) as pilot:
        screen = tasks_panel.TasksScreen(daemon_session=session)
        app.push_screen(screen)
        await pilot.pause()
        await screen._async_refresh()

        screen.action_cancel_job()
        await pilot.pause()
        await pilot.pause()

        assert session.cancel_calls == ["job-1"]


@pytest.mark.asyncio
async def test_panel_cancel_key_ignores_loop_rows() -> None:
    session = _Session(_snapshot())
    app = _HostApp()

    async with app.run_test(size=(120, 40)) as pilot:
        screen = tasks_panel.TasksScreen(daemon_session=session)
        app.push_screen(screen)
        await pilot.pause()
        await screen._async_refresh()

        await pilot.press("down")
        screen.action_cancel_job()
        await pilot.pause()

        assert session.cancel_calls == []


@pytest.mark.asyncio
async def test_panel_cancel_key_skips_terminal_jobs() -> None:
    snapshot = _snapshot()
    snapshot["tasks"][0]["status"] = "completed"
    session = _Session(snapshot)
    app = _HostApp()

    async with app.run_test(size=(120, 40)) as pilot:
        screen = tasks_panel.TasksScreen(daemon_session=session)
        app.push_screen(screen)
        await pilot.pause()
        await screen._async_refresh()

        screen.action_cancel_job()
        await pilot.pause()

        assert session.cancel_calls == []


@pytest.mark.asyncio
async def test_panel_degrades_when_snapshot_unavailable() -> None:
    session = _Session(None)
    app = _HostApp()

    async with app.run_test(size=(120, 40)) as pilot:
        screen = tasks_panel.TasksScreen(daemon_session=session)
        app.push_screen(screen)
        await pilot.pause()
        await screen._async_refresh()

        assert screen._rows == []
        assert screen._degraded is True
        summary = screen.query_one("#tasks-summary", Static)
        assert "unavailable" in Content.from_markup(str(summary.render())).plain


@pytest.mark.asyncio
async def test_panel_close_key_dismisses() -> None:
    session = _Session(_snapshot())
    app = _HostApp()

    async with app.run_test(size=(120, 40)) as pilot:
        screen = tasks_panel.TasksScreen(daemon_session=session)
        app.push_screen(screen)
        await pilot.pause()

        await pilot.press("q")
        await pilot.pause()

        assert app.screen is not screen


@pytest.mark.asyncio
async def test_panel_without_session_shows_empty_state() -> None:
    app = _HostApp()

    async with app.run_test(size=(120, 40)) as pilot:
        screen = tasks_panel.TasksScreen(daemon_session=None)
        app.push_screen(screen)
        await pilot.pause()
        await screen._async_refresh()

        assert screen._rows == []
        assert screen._degraded is True
