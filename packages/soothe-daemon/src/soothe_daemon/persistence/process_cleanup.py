"""Reap orphaned soothe multiprocessing worker processes."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

from soothe.runner.shell_drain import marker_owner_valid, protected_process_ids

logger = logging.getLogger(__name__)

_SPAWN_MARKERS = ("multiprocessing.spawn", "spawn_main")
_SOOTHE_MARKERS = ("soothe_daemon", "Soothe")
# Paths that mark a process as a worktree/background spawn of a soothe job.
_WORKTREE_PATH_MARKERS = (".soothe/worktrees/", ".soothe/background/bg-")
_BG_MARKER_RE = re.compile(r"(?P<path>[^\s'\"]*\.soothe/background/bg-(?P<pid>\d+)\.log)")
_REAP_GRACE_SECONDS = 0.5
_REAP_POLL_SECONDS = 0.05


def _read_cmdline(pid: int) -> str:
    """Best-effort process command line for *pid*."""
    try:
        out = subprocess.run(
            ["ps", "-p", str(pid), "-o", "command="],
            capture_output=True,
            text=True,
            check=False,
            timeout=2,
        )
        return (out.stdout or "").strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _parent_alive(pid: int) -> bool:
    """Return whether *pid* exists."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    else:
        return True


def _looks_like_soothe_spawn(cmdline: str, soothe_root: Path | None) -> bool:
    """Classify a spawn process as a soothe worker using positive evidence only.

    A process is considered a soothe spawn worker only when its command line
    carries explicit soothe evidence: the configured soothe project root, the
    interpreter that launched this daemon/CLI (`multiprocessing` spawn children
    always reuse `sys.executable`, so pool_runner workers match), or a soothe
    module/brand marker (`soothe_daemon`, `Soothe`). The bare `spawn_main`
    fallback is deliberately absent — every spawn-based Python app uses it, and
    matching on it alone killed unrelated host process groups.
    """
    if not any(marker in cmdline for marker in _SPAWN_MARKERS):
        return False
    if "multiprocessing" not in cmdline:
        return False
    if soothe_root is not None and str(soothe_root) in cmdline:
        return True
    executable = sys.executable or ""
    if executable and executable in cmdline:
        return True
    return any(marker in cmdline for marker in _SOOTHE_MARKERS)


def _looks_like_orphaned_worktree_spawn(cmdline: str) -> bool:
    """True when a process references a leaked worktree/background path."""
    return any(marker in cmdline for marker in _WORKTREE_PATH_MARKERS)


def _background_marker(cmdline: str) -> tuple[Path, int] | None:
    """Resolve the `bg-<pid>.log` marker named in a command line.

    Args:
        cmdline: Best-effort process command line.

    Returns:
        Marker path and its PID, or `None` when no background marker appears.
    """
    match = _BG_MARKER_RE.search(cmdline)
    if match is None:
        return None
    return Path(match.group("path")), int(match.group("pid"))


def _kill_group(pgid: int) -> bool:
    """SIGTERM a process group, escalating to SIGKILL after a short grace."""
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return False
    except PermissionError:
        logger.warning("No permission to terminate pgid=%d", pgid)
        return False
    deadline = time.monotonic() + _REAP_GRACE_SECONDS
    while time.monotonic() < deadline:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return True
        time.sleep(_REAP_POLL_SECONDS)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError:
        logger.warning("No permission to SIGKILL pgid=%d", pgid)
    return True


def reap_stale_soothe_worker_processes(
    *,
    dry_run: bool = False,
    soothe_project_root: Path | None = None,
    daemon_pid: int | None = None,
    protect_pids: frozenset[int] | None = None,
) -> int:
    """Terminate orphaned `multiprocessing.spawn` workers from old daemon runs."""
    root = soothe_project_root
    if root is None:
        root = Path(__file__).resolve().parents[4]

    effective_daemon_pid = os.getpid() if daemon_pid is None else daemon_pid
    protected = set(protect_pids or frozenset()) | protected_process_ids()

    try:
        out = subprocess.run(
            ["ps", "-ax", "-o", "pid=,pgid=,ppid=,command="],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("Could not list processes for stale worker cleanup: %s", exc)
        return 0

    current_pid = os.getpid()
    reaped = 0

    for line in out.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 3)
        if len(parts) < 4:
            continue
        try:
            pid = int(parts[0])
            pgid = int(parts[1])
            ppid = int(parts[2])
        except ValueError:
            continue
        cmd = parts[3]
        if pid == current_pid or pid <= 1:
            continue
        if pid in protected or pgid in protected:
            continue

        is_spawn = _looks_like_soothe_spawn(cmd, root)
        is_wt_spawn = _looks_like_orphaned_worktree_spawn(cmd)
        if not is_spawn and not is_wt_spawn:
            continue

        # Worktree/background grandchildren are only reaped when orphaned
        # (parent dead / reparented to init) so live workers are untouched.
        if is_wt_spawn:
            parent_dead = not _parent_alive(ppid)
            if not parent_dead and ppid != 1:
                continue
            resolved = _background_marker(cmd)
            if resolved is not None:
                marker, marker_pid = resolved
                if marker_pid != pid or not marker_owner_valid(marker, pid=pid, pgid=pgid):
                    continue
        else:
            if ppid == effective_daemon_pid:
                continue
            parent_cmd = _read_cmdline(ppid) if _parent_alive(ppid) else ""
            parent_is_daemon = "soothe_daemon" in parent_cmd
            parent_dead = not _parent_alive(ppid)
            if parent_is_daemon and not parent_dead:
                continue

        if dry_run:
            logger.info(
                "Would reap stale soothe process pid=%d pgid=%d ppid=%d cmd=%s",
                pid,
                pgid,
                ppid,
                cmd[:120],
            )
            continue
        # Kill the whole process group — run_background spawns with
        # start_new_session=True, so the shell leader and its children
        # (jest workers, pytest, node) share the pgid.
        if _kill_group(pgid):
            reaped += 1
            logger.info("Reaped stale soothe process pid=%d pgid=%d", pid, pgid)

    if reaped:
        logger.info("Reaped %d stale soothe process(es)", reaped)
    return reaped


async def periodic_stale_worker_reap(
    *,
    is_running: Callable[[], bool],
    interval_s: int,
    daemon_pid: int | None = None,
    protect_pids: frozenset[int] | None = None,
) -> None:
    """Reap orphaned spawn workers on a fixed interval without blocking the event loop."""
    while is_running():
        await asyncio.sleep(interval_s)
        if not is_running():
            break
        try:
            await asyncio.to_thread(
                reap_stale_soothe_worker_processes,
                daemon_pid=daemon_pid,
                protect_pids=protect_pids,
            )
        except Exception:
            logger.debug("Periodic stale worker reap failed", exc_info=True)


def reap_from_cli() -> None:
    """CLI entry: `python -m soothe_daemon.persistence`."""
    count = reap_stale_soothe_worker_processes(dry_run="--dry-run" in sys.argv)
    print(f"reaped={count}")
