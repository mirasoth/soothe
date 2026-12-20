"""Host-injected kill_process guards for the live Soothe daemon."""

from __future__ import annotations

import subprocess
from pathlib import Path

from soothe_nano.toolkits.shell import register_protected_kill_hook

from soothe.config import SOOTHE_HOME

# Matches ``soothe_daemon`` / CLI default WebSocket port.
PRODUCTION_DAEMON_WS_PORT = 8765

_installed = False
# The hook is registered once; a later host install binds its configured port.
_current_port = PRODUCTION_DAEMON_WS_PORT


def _soothed_pid_from_pidfile() -> int | None:
    """Return the host daemon PID from `SOOTHE_HOME/soothed.pid` when present."""
    try:
        pf = Path(SOOTHE_HOME).expanduser() / "soothed.pid"
        if not pf.is_file():
            return None
        return int(pf.read_text(encoding="utf-8").strip())
    except (OSError, ValueError, TypeError):
        return None


def _pid_listening_on_port(port: int) -> int | None:
    """Best-effort PID of the process listening on `port` (macOS/Linux `lsof`)."""
    if port <= 0:
        return None
    try:
        completed = subprocess.run(  # noqa: S603
            ["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"],
            check=False,
            capture_output=True,
            text=True,
            timeout=2,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return None
    for line in (completed.stdout or "").splitlines():
        token = line.strip()
        if token.isdigit():
            return int(token)
    return None


def daemon_protected_kill_refusal(pid: int, *, port: int = PRODUCTION_DAEMON_WS_PORT) -> str | None:
    """Refuse killing the live host daemon (pidfile or configured WS listener).

    Args:
        pid: PID the agent wants to kill.
        port: Configured WebSocket port of the live daemon.

    Returns:
        Refusal message, or `None` when the PID is not protected.
    """
    daemon_pid = _soothed_pid_from_pidfile()
    if daemon_pid is not None and pid == daemon_pid:
        return (
            f"Error: refusing to kill Soothe daemon PID {pid} (soothed.pid). "
            "Stop the host daemon from an outside shell with `soothed stop`, "
            "not via agent tools."
        )

    listener = _pid_listening_on_port(port)
    if listener is not None and pid == listener:
        return (
            f"Error: refusing to kill PID {pid} listening on "
            f"ws://127.0.0.1:{port} (live Soothe daemon). "
            "kill_process is only for PIDs returned by run_background."
        )
    return None


def ensure_daemon_kill_guards_installed(*, port: int | None = None) -> None:
    """Idempotently register host daemon kill guards into nano's hook registry.

    The first install binds the default port; a later call that passes a
    configured port rebinds the single registered hook. A call without a port
    never downgrades a configured port back to the default.

    Args:
        port: Configured WebSocket port of the live daemon, when known.
    """
    global _installed, _current_port
    if port is not None:
        _current_port = port
    if _installed:
        return
    register_protected_kill_hook(lambda pid: daemon_protected_kill_refusal(pid, port=_current_port))
    _installed = True


__all__ = [
    "PRODUCTION_DAEMON_WS_PORT",
    "daemon_protected_kill_refusal",
    "ensure_daemon_kill_guards_installed",
]
