"""Tests for workspace-scoped shell draining and spawn-marker GC.

Covers ``drain_goal_runtime`` (kill a goal's spawned shell process groups on
cancel) and ``gc_goal_runtime_markers`` (unlink-only cleanup of stale markers).
"""

from __future__ import annotations

import json
import os
import signal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from soothe.runner.shell_drain import (
    drain_goal_runtime,
    gc_goal_runtime_markers,
)

_START_TOKEN = "Sat Dec 12 06:00:00 2026"


def _write_meta(
    marker: Path,
    *,
    pid: int,
    pgid: int | None = None,
    start_time: object = _START_TOKEN,
    omit_pgid: bool = False,
    omit_start_time: bool = False,
) -> None:
    """Write the ownership sidecar the spawning tools record (schema 1)."""
    meta: dict[str, object] = {"schema": 1, "pid": pid}
    if not omit_pgid:
        meta["pgid"] = pgid if pgid is not None else pid
    if not omit_start_time:
        meta["start_time"] = start_time
    marker.with_name(marker.name + ".meta").write_text(
        json.dumps(meta, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _make_bg_logs(workspace: Path, pids: list[int], *, meta: bool = True) -> Path:
    """Create {workspace}/.soothe/background/bg-{pid}.log for each pid."""
    bg_dir = workspace / ".soothe" / "background"
    bg_dir.mkdir(parents=True, exist_ok=True)
    for pid in pids:
        marker = bg_dir / f"bg-{pid}.log"
        marker.write_text(f"[soothe] command: sleep {pid}\n")
        if meta:
            _write_meta(marker, pid=pid, pgid=pid)
    return bg_dir


def _make_fg_sessions(workspace: Path, pids: list[int], *, meta: bool = True) -> Path:
    """Create {workspace}/.soothe/foreground/fg-{pid}.session for each pid."""
    fg_dir = workspace / ".soothe" / "foreground"
    fg_dir.mkdir(parents=True, exist_ok=True)
    for pid in pids:
        marker = fg_dir / f"fg-{pid}.session"
        marker.write_text("[soothe] run_command started\n")
        if meta:
            _write_meta(marker, pid=pid, pgid=pid)
    return fg_dir


def _valid_drain_patches() -> tuple:
    """Patches modelling valid sidecars with alive, isolated process groups."""
    return (
        patch("soothe.runner.shell_drain.os.getpgid", side_effect=lambda p: p),
        patch("soothe.runner.shell_drain._pid_alive", return_value=True),
        patch(
            "soothe.runner.shell_drain.process_start_token",
            return_value=_START_TOKEN,
        ),
    )


def test_drain_no_workspace_returns_zero() -> None:
    assert drain_goal_runtime("") == 0


def test_drain_missing_background_dir_returns_zero(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    assert drain_goal_runtime(str(workspace)) == 0


def test_drain_no_bg_logs_returns_zero(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    _make_bg_logs(workspace, [])
    assert drain_goal_runtime(str(workspace)) == 0


def test_drain_kills_process_groups_sigterm_then_sigkill(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    _make_bg_logs(workspace, [111, 222])

    killpg_calls: list[tuple[int, int]] = []

    def _fake_killpg(pgid: int, sig: int) -> None:
        killpg_calls.append((pgid, sig))

    def _pid_alive(pid: int) -> bool:
        # Pretend SIGTERM doesn't kill, SIGKILL does.
        already_killed = any(p == pid and s == signal.SIGKILL for p, s in killpg_calls)
        return not already_killed

    with (
        patch("soothe.runner.shell_drain.os.getpgid", side_effect=lambda p: p),
        patch("soothe.runner.shell_drain.os.killpg", side_effect=_fake_killpg),
        patch("soothe.runner.shell_drain._pid_alive", side_effect=_pid_alive),
        patch(
            "soothe.runner.shell_drain.process_start_token",
            return_value=_START_TOKEN,
        ),
        patch("soothe.runner.shell_drain.time.sleep"),
    ):
        reaped = drain_goal_runtime(str(workspace), grace_seconds=0.0)

    assert reaped == 2
    term_calls = [c for c in killpg_calls if c[1] == signal.SIGTERM]
    kill_calls = [c for c in killpg_calls if c[1] == signal.SIGKILL]
    assert {c[0] for c in term_calls} == {111, 222}
    assert {c[0] for c in kill_calls} == {111, 222}
    bg_dir = workspace / ".soothe" / "background"
    assert not (bg_dir / "bg-111.log").exists()
    assert not (bg_dir / "bg-111.log.meta").exists()
    assert not (bg_dir / "bg-222.log").exists()
    assert not (bg_dir / "bg-222.log.meta").exists()


def test_drain_kills_foreground_run_command_sessions(tmp_path: Path) -> None:
    """In-flight run_command markers are reaped the same way as bg logs."""
    workspace = tmp_path / "ws"
    _make_fg_sessions(workspace, [777, 888])

    killpg_calls: list[tuple[int, int]] = []

    def _fake_killpg(pgid: int, sig: int) -> None:
        killpg_calls.append((pgid, sig))

    def _pid_alive(pid: int) -> bool:
        return not any(p == pid and s == signal.SIGKILL for p, s in killpg_calls)

    with (
        patch("soothe.runner.shell_drain.os.getpgid", side_effect=lambda p: p),
        patch("soothe.runner.shell_drain.os.killpg", side_effect=_fake_killpg),
        patch("soothe.runner.shell_drain._pid_alive", side_effect=_pid_alive),
        patch(
            "soothe.runner.shell_drain.process_start_token",
            return_value=_START_TOKEN,
        ),
        patch("soothe.runner.shell_drain.time.sleep"),
    ):
        reaped = drain_goal_runtime(str(workspace), grace_seconds=0.0)

    assert reaped == 2
    assert {c[0] for c in killpg_calls if c[1] == signal.SIGTERM} == {777, 888}
    fg_dir = workspace / ".soothe" / "foreground"
    assert not (fg_dir / "fg-777.session").exists()
    assert not (fg_dir / "fg-888.session").exists()


def test_drain_reaps_foreground_and_background_together(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    _make_fg_sessions(workspace, [101])
    _make_bg_logs(workspace, [202])

    killed: list[int] = []

    def _fake_killpg(pgid: int, sig: int) -> None:
        if sig == signal.SIGTERM:
            killed.append(pgid)

    def _pid_alive(pid: int) -> bool:
        return pid not in killed

    with (
        patch("soothe.runner.shell_drain.os.getpgid", side_effect=lambda p: p),
        patch("soothe.runner.shell_drain.os.killpg", side_effect=_fake_killpg),
        patch("soothe.runner.shell_drain._pid_alive", side_effect=_pid_alive),
        patch(
            "soothe.runner.shell_drain.process_start_token",
            return_value=_START_TOKEN,
        ),
        patch("soothe.runner.shell_drain.time.sleep"),
    ):
        reaped = drain_goal_runtime(str(workspace), grace_seconds=0.0)

    assert reaped == 2
    assert set(killed) == {101, 202}


def test_drain_skips_dead_processes(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    _make_bg_logs(workspace, [333])

    with (
        patch("soothe.runner.shell_drain.os.getpgid", return_value=333),
        patch("soothe.runner.shell_drain._pid_alive", return_value=False),
        patch("soothe.runner.shell_drain.os.killpg") as mock_killpg,
    ):
        reaped = drain_goal_runtime(str(workspace), grace_seconds=0.0)

    assert reaped == 0
    mock_killpg.assert_not_called()


def test_drain_process_lookup_error_is_swallowed(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    _make_bg_logs(workspace, [444])

    def _fake_killpg(pgid: int, sig: int) -> None:
        raise ProcessLookupError

    with (
        patch("soothe.runner.shell_drain.os.getpgid", return_value=444),
        patch("soothe.runner.shell_drain._pid_alive", return_value=True),
        patch(
            "soothe.runner.shell_drain.process_start_token",
            return_value=_START_TOKEN,
        ),
        patch("soothe.runner.shell_drain.os.killpg", side_effect=_fake_killpg),
        patch("soothe.runner.shell_drain.time.sleep"),
    ):
        reaped = drain_goal_runtime(str(workspace), grace_seconds=0.0)

    # killpg raised ProcessLookupError → counts as not delivered → not reaped.
    assert reaped == 0


def test_drain_only_touches_workspace_bg_logs(tmp_path: Path) -> None:
    """A PID whose bg-log is NOT under this workspace is never touched."""
    workspace = tmp_path / "ws"
    other = tmp_path / "other-ws"
    _make_bg_logs(workspace, [555])
    _make_bg_logs(other, [666])

    killed: list[int] = []

    def _fake_killpg(pgid: int, sig: int) -> None:
        killed.append(pgid)

    with (
        patch("soothe.runner.shell_drain.os.getpgid", side_effect=lambda p: p),
        patch("soothe.runner.shell_drain._pid_alive", return_value=False),
        patch("soothe.runner.shell_drain.os.killpg", side_effect=_fake_killpg),
    ):
        drain_goal_runtime(str(workspace), grace_seconds=0.0)

    assert 666 not in killed


def test_drain_refuses_to_kill_this_process_group(tmp_path: Path) -> None:
    """A forged marker naming THIS process is refused.

    Markers live in the agent-writable workspace, so their PIDs are
    untrusted input: without the protected-set guard a forged marker
    naming the daemon (the process running the drain) would kill it.
    """
    workspace = tmp_path / "ws"
    bg_dir = workspace / ".soothe" / "background"
    bg_dir.mkdir(parents=True)
    (bg_dir / f"bg-{os.getpid()}.log").write_text("[soothe] forged marker\n")

    killed: list[int] = []

    def _fake_killpg(pgid: int, sig: int) -> None:
        killed.append(pgid)

    with patch("soothe.runner.shell_drain.os.killpg", side_effect=_fake_killpg):
        reaped = drain_goal_runtime(str(workspace), grace_seconds=0.0)

    assert reaped == 0
    assert killed == []
    assert (bg_dir / f"bg-{os.getpid()}.log").exists()


def test_drain_refuses_kill_without_ownership_sidecar(tmp_path: Path) -> None:
    """A marker with no ``.meta`` sidecar never authorizes a kill."""
    workspace = tmp_path / "ws"
    _make_bg_logs(workspace, [900], meta=False)

    killed: list[int] = []

    def _fake_killpg(pgid: int, sig: int) -> None:
        killed.append(pgid)

    with (
        patch("soothe.runner.shell_drain.os.killpg", side_effect=_fake_killpg),
        patch("soothe.runner.shell_drain.os.getpgid", side_effect=lambda p: p),
        patch("soothe.runner.shell_drain._pid_alive", return_value=True),
        patch(
            "soothe.runner.shell_drain.process_start_token",
            return_value=_START_TOKEN,
        ),
    ):
        reaped = drain_goal_runtime(str(workspace), grace_seconds=0.0)

    assert reaped == 0
    assert killed == []
    assert (workspace / ".soothe" / "background" / "bg-900.log").exists()


def test_drain_refuses_kill_on_forged_sidecar_pid(tmp_path: Path) -> None:
    """A sidecar copied from another marker fails the pid cross-check."""
    workspace = tmp_path / "ws"
    bg_dir = _make_bg_logs(workspace, [901])
    _write_meta(bg_dir / "bg-901.log", pid=555, pgid=555)

    killed: list[int] = []

    def _fake_killpg(pgid: int, sig: int) -> None:
        killed.append(pgid)

    with (
        patch("soothe.runner.shell_drain.os.killpg", side_effect=_fake_killpg),
    ):
        reaped = drain_goal_runtime(str(workspace), grace_seconds=0.0)

    assert reaped == 0
    assert killed == []


def test_drain_refuses_kill_on_start_time_mismatch(tmp_path: Path) -> None:
    """A recycled PID (or a forged sidecar) fails the start-time cross-check."""
    workspace = tmp_path / "ws"
    bg_dir = _make_bg_logs(workspace, [902])
    _write_meta(bg_dir / "bg-902.log", pid=902, pgid=902, start_time="recorded-at-spawn")

    killed: list[int] = []

    def _fake_killpg(pgid: int, sig: int) -> None:
        killed.append(pgid)

    with (
        patch("soothe.runner.shell_drain.os.getpgid", side_effect=lambda p: p),
        patch("soothe.runner.shell_drain._pid_alive", return_value=True),
        patch(
            "soothe.runner.shell_drain.process_start_token",
            return_value="different-start-time",
        ),
        patch("soothe.runner.shell_drain.os.killpg", side_effect=_fake_killpg),
    ):
        reaped = drain_goal_runtime(str(workspace), grace_seconds=0.0)

    assert reaped == 0
    assert killed == []


def test_drain_refuses_sidecar_with_omitted_pgid(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    bg_dir = _make_bg_logs(workspace, [904])
    _write_meta(bg_dir / "bg-904.log", pid=904, omit_pgid=True)

    with (
        patch("soothe.runner.shell_drain.os.killpg") as mock_killpg,
        patch("soothe.runner.shell_drain.os.getpgid", side_effect=lambda p: p),
        patch("soothe.runner.shell_drain._pid_alive", return_value=True),
        patch(
            "soothe.runner.shell_drain.process_start_token",
            return_value=_START_TOKEN,
        ),
    ):
        assert drain_goal_runtime(str(workspace), grace_seconds=0.0) == 0

    mock_killpg.assert_not_called()
    assert (bg_dir / "bg-904.log").exists()


def test_drain_refuses_sidecar_with_omitted_start_time(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    bg_dir = _make_bg_logs(workspace, [905])
    _write_meta(bg_dir / "bg-905.log", pid=905, omit_start_time=True)

    with (
        patch("soothe.runner.shell_drain.os.killpg") as mock_killpg,
        patch("soothe.runner.shell_drain.os.getpgid", side_effect=lambda p: p),
        patch("soothe.runner.shell_drain._pid_alive", return_value=True),
        patch(
            "soothe.runner.shell_drain.process_start_token",
            return_value=_START_TOKEN,
        ),
    ):
        assert drain_goal_runtime(str(workspace), grace_seconds=0.0) == 0

    mock_killpg.assert_not_called()


def test_drain_refuses_when_start_token_unavailable(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    _make_bg_logs(workspace, [906])

    with (
        patch("soothe.runner.shell_drain.os.getpgid", side_effect=lambda p: p),
        patch("soothe.runner.shell_drain._pid_alive", return_value=True),
        patch("soothe.runner.shell_drain.process_start_token", return_value=None),
        patch("soothe.runner.shell_drain.os.killpg") as mock_killpg,
    ):
        assert drain_goal_runtime(str(workspace), grace_seconds=0.0) == 0

    mock_killpg.assert_not_called()


def test_drain_unlinks_marker_and_sidecar_for_dead_pids(tmp_path: Path) -> None:
    """A dead PID's marker AND its sidecar are cleaned up together."""
    workspace = tmp_path / "ws"
    bg_dir = _make_bg_logs(workspace, [903])

    with (
        patch("soothe.runner.shell_drain.os.getpgid", side_effect=lambda p: p),
        patch("soothe.runner.shell_drain._pid_alive", return_value=False),
        patch("soothe.runner.shell_drain.os.killpg"),
    ):
        drain_goal_runtime(str(workspace), grace_seconds=0.0)

    assert not (bg_dir / "bg-903.log").exists()
    assert not (bg_dir / "bg-903.log.meta").exists()


def test_drain_uses_one_shared_grace_window(tmp_path: Path) -> None:
    """N stragglers cost one grace window, not N serial blocking loops."""
    workspace = tmp_path / "ws"
    _make_bg_logs(workspace, [1001, 1002, 1003])

    # Module-scoped fake clock: patching the stdlib `time` attribute would let
    # any other in-process caller consume the scripted ticks.
    clock = iter([0.0, 0.0, 0.1, 10.0])
    fake_time = SimpleNamespace(monotonic=lambda: next(clock), sleep=MagicMock())

    with (
        patch("soothe.runner.shell_drain.os.killpg") as mock_killpg,
        patch("soothe.runner.shell_drain.time", fake_time),
        patch("soothe.runner.shell_drain.os.getpgid", side_effect=lambda p: p),
        patch("soothe.runner.shell_drain._pid_alive", return_value=True),
        patch(
            "soothe.runner.shell_drain.process_start_token",
            return_value=_START_TOKEN,
        ),
    ):
        reaped = drain_goal_runtime(str(workspace), grace_seconds=1.0)

    assert reaped == 3
    # One shared grace window: a single poll pass, then SIGKILL for stragglers.
    fake_time.sleep.assert_called_once_with(0.05)
    assert [c.args[1] for c in mock_killpg.call_args_list].count(signal.SIGTERM) == 3
    assert [c.args[1] for c in mock_killpg.call_args_list].count(signal.SIGKILL) == 3


def test_drain_computes_protected_set_once(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    _make_bg_logs(workspace, [1004])

    with (
        patch("soothe.runner.shell_drain.os.killpg"),
        patch("soothe.runner.shell_drain.time.sleep"),
        patch("soothe.runner.shell_drain.protected_process_ids") as mock_protected,
    ):
        mock_protected.return_value = set()
        drain_goal_runtime(str(workspace), grace_seconds=0.0)

    mock_protected.assert_called_once_with()


def test_gc_no_workspace_returns_zero() -> None:
    assert gc_goal_runtime_markers("") == 0


def test_gc_unlinks_dead_pid_and_invalid_sidecar_markers(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    bg_dir = _make_bg_logs(workspace, [2001, 2002, 2003])
    fg_dir = _make_fg_sessions(workspace, [2004])
    _write_meta(bg_dir / "bg-2003.log", pid=2003, omit_pgid=True)

    with (
        patch("soothe.runner.shell_drain.os.killpg") as mock_killpg,
        patch("soothe.runner.shell_drain.os.getpgid", side_effect=lambda p: p),
        patch("soothe.runner.shell_drain._pid_alive", side_effect=lambda p: p == 2002),
        patch(
            "soothe.runner.shell_drain.process_start_token",
            return_value=_START_TOKEN,
        ),
    ):
        removed = gc_goal_runtime_markers(str(workspace))

    assert removed == 3
    mock_killpg.assert_not_called()
    assert not (bg_dir / "bg-2001.log").exists()
    assert not (bg_dir / "bg-2001.log.meta").exists()
    assert (bg_dir / "bg-2002.log").exists()
    assert not (bg_dir / "bg-2003.log").exists()
    assert not (fg_dir / "fg-2004.session.meta").exists()


def test_gc_never_unlinks_live_valid_marker(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    bg_dir = _make_bg_logs(workspace, [2005])

    with (
        patch("soothe.runner.shell_drain.os.killpg") as mock_killpg,
        patch("soothe.runner.shell_drain.os.getpgid", side_effect=lambda p: p),
        patch("soothe.runner.shell_drain._pid_alive", return_value=True),
        patch(
            "soothe.runner.shell_drain.process_start_token",
            return_value=_START_TOKEN,
        ),
    ):
        assert gc_goal_runtime_markers(str(workspace)) == 0

    mock_killpg.assert_not_called()
    assert (bg_dir / "bg-2005.log").exists()
