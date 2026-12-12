"""Stale multiprocessing.spawn worker + orphaned worktree-grandchild cleanup."""

from __future__ import annotations

import signal
from pathlib import Path
from unittest.mock import patch

from soothe_daemon.persistence.process_cleanup import (
    _looks_like_orphaned_worktree_spawn,
    _looks_like_soothe_spawn,
    reap_stale_soothe_worker_processes,
)


def test_looks_like_soothe_spawn() -> None:
    cmd = (
        "/Users/x/Workspace/Soothe/.venv/bin/python -c from multiprocessing.spawn "
        "import spawn_main; spawn_main(tracker_fd=12) --multiprocessing-fork"
    )
    assert _looks_like_soothe_spawn(cmd, None) is True
    assert _looks_like_soothe_spawn("python -c 'print(1)'", None) is False


def test_looks_like_soothe_spawn_requires_positive_evidence() -> None:
    """A bare multiprocessing spawn worker without soothe evidence is not matched."""
    bare_spawn = (
        "/opt/otherapp/.venv/bin/python -c from multiprocessing.spawn "
        "import spawn_main; spawn_main(tracker_fd=12) --multiprocessing-fork"
    )
    assert _looks_like_soothe_spawn(bare_spawn, None) is False
    # Configured project root on the cmdline is positive evidence on its own.
    assert (
        _looks_like_soothe_spawn(
            "/opt/otherapp/.venv/bin/python -c from multiprocessing.spawn import spawn_main",
            Path("/opt/otherapp"),
        )
        is True
    )
    # A soothe brand marker (venv path) is positive evidence.
    assert (
        _looks_like_soothe_spawn(
            "/Users/x/Workspace/Soothe/.venv/bin/python -c "
            "from multiprocessing.spawn import spawn_main",
            None,
        )
        is True
    )


def test_looks_like_orphaned_worktree_spawn() -> None:
    assert (
        _looks_like_orphaned_worktree_spawn(
            "/bin/sh -c cd /repo/.soothe/worktrees/w1-auth && npm test"
        )
        is True
    )
    assert (
        _looks_like_orphaned_worktree_spawn("node /repo/.soothe/background/bg-123.log jest") is True
    )
    assert _looks_like_orphaned_worktree_spawn("python -c 'print(1)'") is False


# ps -ax -o pid=,pgid=,ppid=,command=  → 4 fields per row.


def test_reap_skips_live_daemon_child() -> None:
    ps_out = " 100 100 50 /venv/python -m soothe_daemon --detached\n"
    ps_out += (
        " 200 200 100 /venv/python -c from multiprocessing.spawn import spawn_main soothe_daemon\n"
    )

    with (
        patch(
            "soothe_daemon.persistence.process_cleanup.subprocess.run",
            side_effect=[
                type("R", (), {"stdout": ps_out, "returncode": 0})(),
                type("R", (), {"stdout": "soothe_daemon", "returncode": 0})(),
            ],
        ),
        patch("soothe_daemon.persistence.process_cleanup.os.killpg") as mock_kill,
        patch("soothe_daemon.persistence.process_cleanup._parent_alive", return_value=True),
    ):
        count = reap_stale_soothe_worker_processes(dry_run=False)
    assert count == 0
    mock_kill.assert_not_called()


def test_reap_skips_worker_whose_parent_is_daemon_pid() -> None:
    ps_out = (
        " 200 200 100 /venv/python -c from multiprocessing.spawn import spawn_main soothe_daemon\n"
    )

    with (
        patch(
            "soothe_daemon.persistence.process_cleanup.subprocess.run",
            return_value=type("R", (), {"stdout": ps_out, "returncode": 0})(),
        ),
        patch("soothe_daemon.persistence.process_cleanup.os.killpg") as mock_kill,
    ):
        count = reap_stale_soothe_worker_processes(daemon_pid=100, dry_run=False)
    assert count == 0
    mock_kill.assert_not_called()


def test_reap_skips_protect_pids() -> None:
    ps_out = (
        " 300 300 1 /venv/python -c from multiprocessing.spawn import spawn_main soothe_daemon\n"
    )

    with (
        patch(
            "soothe_daemon.persistence.process_cleanup.subprocess.run",
            return_value=type("R", (), {"stdout": ps_out, "returncode": 0})(),
        ),
        patch("soothe_daemon.persistence.process_cleanup.os.killpg") as mock_kill,
        patch("soothe_daemon.persistence.process_cleanup._parent_alive", return_value=False),
    ):
        count = reap_stale_soothe_worker_processes(
            protect_pids=frozenset({300}),
            dry_run=False,
        )
    assert count == 0
    mock_kill.assert_not_called()


def test_reap_orphan_spawn_worker() -> None:
    ps_out = (
        " 300 300 1 /venv/python -c from multiprocessing.spawn import spawn_main soothe_daemon\n"
    )

    with (
        patch(
            "soothe_daemon.persistence.process_cleanup.subprocess.run",
            return_value=type("R", (), {"stdout": ps_out, "returncode": 0})(),
        ),
        patch("soothe_daemon.persistence.process_cleanup.os.killpg") as mock_kill,
        patch("soothe_daemon.persistence.process_cleanup._parent_alive", return_value=False),
    ):
        count = reap_stale_soothe_worker_processes(dry_run=False)
    assert count == 1
    assert mock_kill.call_args_list[0].args == (300, signal.SIGTERM)
    assert mock_kill.call_args_list[-1].args == (300, signal.SIGKILL)


def test_reap_ignores_unrelated_spawn_worker() -> None:
    """A bare spawn worker (no soothe evidence) is never reaped."""
    ps_out = " 300 300 1 /opt/otherapp/.venv/bin/python -c 'spawn_main' --multiprocessing-fork\n"

    with (
        patch(
            "soothe_daemon.persistence.process_cleanup.subprocess.run",
            return_value=type("R", (), {"stdout": ps_out, "returncode": 0})(),
        ),
        patch("soothe_daemon.persistence.process_cleanup.os.killpg") as mock_kill,
        patch("soothe_daemon.persistence.process_cleanup._parent_alive", return_value=False),
    ):
        count = reap_stale_soothe_worker_processes(dry_run=False)
    assert count == 0
    mock_kill.assert_not_called()


def test_reap_orphaned_worktree_grandchild() -> None:
    """Orphaned jest/pytest whose parent is dead and cwd under a worktree."""
    ps_out = " 4230 4230 1 /bin/sh -c cd /repo/.soothe/worktrees/w1-auth && npm test\n"

    with (
        patch(
            "soothe_daemon.persistence.process_cleanup.subprocess.run",
            return_value=type("R", (), {"stdout": ps_out, "returncode": 0})(),
        ),
        patch("soothe_daemon.persistence.process_cleanup.os.killpg") as mock_kill,
        patch("soothe_daemon.persistence.process_cleanup._parent_alive", return_value=False),
    ):
        count = reap_stale_soothe_worker_processes(dry_run=False)
    assert count == 1
    assert mock_kill.call_args_list[0].args == (4230, signal.SIGTERM)
    assert mock_kill.call_args_list[-1].args == (4230, signal.SIGKILL)


def test_reap_skips_live_worktree_process() -> None:
    """A worktree process whose parent is alive is NOT reaped."""
    ps_out = " 4230 4230 200 /bin/sh -c cd /repo/.soothe/worktrees/w1-auth && npm test\n"

    with (
        patch(
            "soothe_daemon.persistence.process_cleanup.subprocess.run",
            return_value=type("R", (), {"stdout": ps_out, "returncode": 0})(),
        ),
        patch("soothe_daemon.persistence.process_cleanup.os.killpg") as mock_kill,
        patch("soothe_daemon.persistence.process_cleanup._parent_alive", return_value=True),
    ):
        count = reap_stale_soothe_worker_processes(dry_run=False)
    assert count == 0
    mock_kill.assert_not_called()


def test_reap_skips_worktree_spawn_without_ownership_sidecar(tmp_path: Path) -> None:
    """A bg-log candidate without a valid sidecar is skipped, not signalled."""
    bg_dir = tmp_path / ".soothe" / "background"
    bg_dir.mkdir(parents=True)
    (bg_dir / "bg-4230.log").write_text("[soothe] command: sleep 100\n")
    ps_out = f" 4230 4230 1 /bin/sh -c tail {bg_dir}/bg-4230.log\n"

    with (
        patch(
            "soothe_daemon.persistence.process_cleanup.subprocess.run",
            return_value=type("R", (), {"stdout": ps_out, "returncode": 0})(),
        ),
        patch("soothe_daemon.persistence.process_cleanup.os.killpg") as mock_kill,
        patch("soothe_daemon.persistence.process_cleanup._parent_alive", return_value=False),
        patch(
            "soothe_daemon.persistence.process_cleanup.protected_process_ids", return_value=set()
        ),
    ):
        count = reap_stale_soothe_worker_processes(dry_run=False)
    assert count == 0
    mock_kill.assert_not_called()


def test_reap_skips_worktree_spawn_in_protected_group(tmp_path: Path) -> None:
    bg_dir = tmp_path / ".soothe" / "background"
    bg_dir.mkdir(parents=True)
    marker = bg_dir / "bg-4230.log"
    marker.write_text("[soothe] command: sleep 100\n")
    (bg_dir / "bg-4230.log.meta").write_text(
        '{"schema":1,"pid":4230,"pgid":4230,"start_time":"recorded-at-spawn"}\n',
        encoding="utf-8",
    )
    ps_out = f" 4230 4230 1 /bin/sh -c tail {marker}\n"

    with (
        patch(
            "soothe_daemon.persistence.process_cleanup.subprocess.run",
            return_value=type("R", (), {"stdout": ps_out, "returncode": 0})(),
        ),
        patch("soothe_daemon.persistence.process_cleanup.os.killpg") as mock_kill,
        patch("soothe_daemon.persistence.process_cleanup._parent_alive", return_value=False),
        patch(
            "soothe_daemon.persistence.process_cleanup.protected_process_ids",
            return_value={4230},
        ),
    ):
        count = reap_stale_soothe_worker_processes(dry_run=False)
    assert count == 0
    mock_kill.assert_not_called()
