"""Goal-runtime shell drain — kill a goal's spawned shell process groups."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import signal
import time
from pathlib import Path

from soothe_nano.toolkits.shell import PROCESS_META_SCHEMA, process_start_token

logger = logging.getLogger(__name__)

# Default SIGTERM→SIGKILL grace period when draining shell spawns.
_DRAIN_GRACE_SECONDS = 2.0
_BG_LOG_PID_RE = re.compile(r"bg-(\d+)\.log$")
_FG_SESSION_PID_RE = re.compile(r"fg-(\d+)\.session$")
# Bound on the ancestor walk (cycle / runaway guards).
_MAX_ANCESTOR_STEPS = 64
_POLL_INTERVAL_SECONDS = 0.05


def _process_group_id(pid: int) -> int | None:
    """Return `pid`'s process group id, or `None` if it cannot be resolved."""
    try:
        return os.getpgid(pid)
    except OSError:
        return None


def _parent_of(pid: int) -> int | None:
    """Return `pid`'s parent PID; `None` when the walk cannot continue.

    Uses `/proc/<pid>/status` (Linux) or `ps -o ppid=` (macOS/BSD) so the
    walk covers grandparents too — a drain must never kill the process
    ancestry of the runner itself (the daemon and its launcher).
    """
    proc_stat = Path("/proc") / str(pid) / "status"
    if proc_stat.is_file():
        try:
            for line in proc_stat.read_text(encoding="utf-8").splitlines():
                if line.startswith("PPid:"):
                    return int(line.split()[1])
        except (OSError, ValueError, IndexError):
            return None
        return None
    try:
        import subprocess

        out = subprocess.run(  # noqa: S603 — fixed argv, no shell
            ["ps", "-o", "ppid=", "-p", str(pid)],
            capture_output=True,
            text=True,
            check=True,
            timeout=2.0,
        ).stdout.strip()
        return int(out) if out.isdigit() else None
    except Exception:  # noqa: BLE001 — `ps` missing or PID gone
        return None


def protected_process_ids() -> set[int]:
    """PIDs/PGIDs that a workspace drain must never signal.

    Covers this process, its process group, and the full parent chain (with
    each ancestor's group). Marker files live inside the agent workspace, so
    their content is untrusted input: without this guard a forged marker
    naming the daemon (or its launcher) would make the drain kill the very
    process running it — the one kill path the agent's own `kill_process`
    guards already block.
    """
    protected: set[int] = set()
    for pid in (os.getpid(), os.getpgrp(), os.getppid()):
        protected.add(pid)
        pgid = _process_group_id(pid)
        if pgid is not None:
            protected.add(pgid)
    parent = os.getppid()
    seen: set[int] = set()
    steps = 0
    while parent > 1 and parent not in seen and steps < _MAX_ANCESTOR_STEPS:
        seen.add(parent)
        protected.add(parent)
        pgid = _process_group_id(parent)
        if pgid is not None:
            protected.add(pgid)
        nxt = _parent_of(parent)
        if nxt is None:
            break
        parent = nxt
        steps += 1
    return protected


def _kill_pgid(pgid: int, *, sig: int) -> bool:
    """Send `sig` to a process group. True if delivered, False if gone."""
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        return False
    except PermissionError:
        logger.warning("drain_goal_runtime: no permission to signal pgid=%d", pgid)
        return False
    except OSError as exc:
        logger.debug("drain_goal_runtime: killpg(%d, %d) failed: %s", pgid, sig, exc)
        return False
    return True


def _pid_alive(pid: int) -> bool:
    """True if `pid` exists."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    else:
        return True


def _unlink_marker(marker: Path) -> None:
    """Remove a spawn marker together with its ownership sidecar."""
    with contextlib.suppress(OSError):
        marker.unlink(missing_ok=True)
        marker.with_name(marker.name + ".meta").unlink(missing_ok=True)


def marker_owner_valid(marker: Path, *, pid: int, pgid: int) -> bool:
    """True when the marker's ownership sidecar matches the live process.

    Marker filenames (and sidecars) live in the agent-writable workspace, so
    a name alone must never authorize a kill: the spawn-time identity —
    recorded pgid plus the OS start-time token — must match the process the
    marker names. Any missing, malformed, or unverifiable field refuses the
    kill; the marker is kept for inspection.

    Args:
        marker: Spawn marker whose `<marker>.meta` sidecar is checked.
        pid: PID named by the marker filename.
        pgid: Live process group id of `pid`.

    Returns:
        Whether the sidecar proves the marker names this live spawn.
    """
    meta_path = marker.with_name(marker.name + ".meta")
    try:
        raw = json.loads(meta_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        logger.warning(
            "drain_goal_runtime: refusing to reap pid=%d (marker=%s) — no "
            "ownership sidecar; the marker does not name a tool-spawned "
            "process",
            pid,
            marker.name,
        )
        return False
    except (OSError, ValueError):
        logger.warning(
            "drain_goal_runtime: refusing to reap pid=%d (marker=%s) — "
            "ownership sidecar is unreadable",
            pid,
            marker.name,
        )
        return False

    if not isinstance(raw, dict) or raw.get("schema") != PROCESS_META_SCHEMA:
        logger.warning(
            "drain_goal_runtime: refusing to reap pid=%d (marker=%s) — "
            "ownership sidecar schema mismatch",
            pid,
            marker.name,
        )
        return False
    if raw.get("pid") != pid:
        logger.warning(
            "drain_goal_runtime: refusing to reap pid=%d (marker=%s) — sidecar pid mismatch (%r)",
            pid,
            marker.name,
            raw.get("pid"),
        )
        return False
    recorded_pgid = raw.get("pgid")
    if not isinstance(recorded_pgid, int) or isinstance(recorded_pgid, bool):
        logger.warning(
            "drain_goal_runtime: refusing to signal pgid=%d (marker=%s) — "
            "sidecar pgid is missing or not an int",
            pgid,
            marker.name,
        )
        return False
    if recorded_pgid != pgid:
        logger.warning(
            "drain_goal_runtime: refusing to signal pgid=%d (marker=%s) — "
            "sidecar pgid mismatch (%d)",
            pgid,
            marker.name,
            recorded_pgid,
        )
        return False
    recorded_start = raw.get("start_time")
    if not isinstance(recorded_start, str) or not recorded_start:
        logger.warning(
            "drain_goal_runtime: refusing to reap pid=%d (marker=%s) — "
            "sidecar start_time is missing",
            pid,
            marker.name,
        )
        return False
    live_start = process_start_token(pid)
    if live_start is None or live_start != recorded_start:
        logger.warning(
            "drain_goal_runtime: refusing to reap pid=%d (marker=%s) — "
            "process start-time mismatch (PID recycled or forged marker)",
            pid,
            marker.name,
        )
        return False
    return True


def _marker_candidates(
    marker_dir: Path,
    *,
    glob_pattern: str,
    pid_re: re.Pattern[str],
    protected: set[int],
) -> list[tuple[Path, int, int]]:
    """Collect markers whose live process group is validated for signaling.

    Args:
        marker_dir: Directory holding spawn markers.
        glob_pattern: Filename pattern for this marker family.
        pid_re: Pattern extracting the PID from a marker filename.
        protected: PIDs/PGIDs that must never be signaled.

    Returns:
        Triples of marker, PID, and live pgid that passed every check.
    """
    if not marker_dir.is_dir():
        return []
    candidates: list[tuple[Path, int, int]] = []
    refused = 0
    for marker in marker_dir.glob(glob_pattern):
        match = pid_re.search(marker.name)
        if match is None:
            continue
        pid = int(match.group(1))
        if pid in protected:
            logger.warning(
                "drain_goal_runtime: refusing to reap protected pid=%d "
                "(marker=%s) — the marker does not name a spawned shell",
                pid,
                marker.name,
            )
            refused += 1
            continue
        try:
            pgid = os.getpgid(pid)
        except ProcessLookupError:
            _unlink_marker(marker)
            continue
        except OSError:
            refused += 1
            continue
        if pgid in protected:
            logger.warning(
                "drain_goal_runtime: refusing to signal protected pgid=%d "
                "(marker=%s) — the marker does not name a spawned shell",
                pgid,
                marker.name,
            )
            refused += 1
            continue
        if not _pid_alive(pid):
            _unlink_marker(marker)
            continue
        if not marker_owner_valid(marker, pid=pid, pgid=pgid):
            refused += 1
            continue
        candidates.append((marker, pid, pgid))
    if refused:
        logger.info("drain_goal_runtime: refused %d marker(s) under %s", refused, marker_dir)
    return candidates


def _reap_tracked_shell_pids(
    marker_dir: Path,
    *,
    glob_pattern: str,
    pid_re: re.Pattern[str],
    grace_seconds: float,
    protected: set[int],
) -> int:
    """SIGTERM→SIGKILL validated process groups in one shared grace window.

    Args:
        marker_dir: Directory holding spawn markers.
        glob_pattern: Filename pattern for this marker family.
        pid_re: Pattern extracting the PID from a marker filename.
        grace_seconds: Shared SIGTERM→SIGKILL grace period for this pass.
        protected: PIDs/PGIDs that must never be signaled.

    Returns:
        Count of process groups whose SIGTERM was delivered.
    """
    candidates = _marker_candidates(
        marker_dir,
        glob_pattern=glob_pattern,
        pid_re=pid_re,
        protected=protected,
    )
    signaled: list[tuple[Path, int, int]] = []
    failed = 0
    for marker, pid, pgid in candidates:
        if _kill_pgid(pgid, sig=signal.SIGTERM):
            signaled.append((marker, pid, pgid))
        else:
            failed += 1
    if failed:
        logger.info("drain_goal_runtime: failed to signal %d marker(s)", failed)

    pending = {pid for _, pid, _ in signaled}
    deadline = time.monotonic() + grace_seconds
    while pending and time.monotonic() < deadline:
        pending = {pid for pid in pending if _pid_alive(pid)}
        if pending:
            time.sleep(_POLL_INTERVAL_SECONDS)
    pending = {pid for pid in pending if _pid_alive(pid)}
    for marker, pid, pgid in signaled:
        if pid in pending:
            _kill_pgid(pgid, sig=signal.SIGKILL)
        _unlink_marker(marker)
    return len(signaled)


def drain_goal_runtime(workspace: str, *, grace_seconds: float = _DRAIN_GRACE_SECONDS) -> int:
    """Kill shell processes this goal spawned (`run_command` + `run_background`).

    Workspace-scoped: only touches PIDs whose markers live under THIS workspace.
    Not a global `ps` scan. Marker filenames are untrusted input (they live in
    the agent-writable workspace), so the drain refuses to signal this process
    or any of its ancestors/ancestor groups (see `protected_process_ids`) and
    requires the spawn-time ownership sidecar (pgid + start-time token,
    `marker_owner_valid`) to match before signaling. Both marker passes share
    one protected set and one grace window each.

    Args:
        workspace: Workspace path that owns the spawned shell markers.
        grace_seconds: SIGTERM→SIGKILL grace period per marker pass.

    Returns:
        Count of process groups reaped.
    """
    if not workspace:
        return 0
    root = Path(workspace).expanduser() / ".soothe"
    protected = protected_process_ids()
    reaped = _reap_tracked_shell_pids(
        root / "foreground",
        glob_pattern="fg-*.session",
        pid_re=_FG_SESSION_PID_RE,
        grace_seconds=grace_seconds,
        protected=protected,
    )
    reaped += _reap_tracked_shell_pids(
        root / "background",
        glob_pattern="bg-*.log",
        pid_re=_BG_LOG_PID_RE,
        grace_seconds=grace_seconds,
        protected=protected,
    )
    if reaped:
        logger.info(
            "drain_goal_runtime: reaped %d shell process group(s) under %s",
            reaped,
            workspace,
        )
    return reaped


def gc_goal_runtime_markers(workspace: str) -> int:
    """Unlink stale spawn markers under `workspace` without signaling anything.

    A marker is removed (with its sidecar) when its PID is dead or when the
    ownership sidecar cannot be validated; live, valid spawns are left alone.
    Safe to run alongside a drain: unlink-only and idempotent.

    Args:
        workspace: Workspace path that owns the spawned shell markers.

    Returns:
        Count of markers removed.
    """
    if not workspace:
        return 0
    root = Path(workspace).expanduser() / ".soothe"
    removed = 0
    for marker_dir, glob_pattern, pid_re in (
        (root / "foreground", "fg-*.session", _FG_SESSION_PID_RE),
        (root / "background", "bg-*.log", _BG_LOG_PID_RE),
    ):
        if not marker_dir.is_dir():
            continue
        for marker in marker_dir.glob(glob_pattern):
            match = pid_re.search(marker.name)
            if match is None:
                continue
            pid = int(match.group(1))
            if not _pid_alive(pid):
                _unlink_marker(marker)
                removed += 1
                continue
            try:
                pgid = os.getpgid(pid)
            except OSError:
                _unlink_marker(marker)
                removed += 1
                continue
            if not marker_owner_valid(marker, pid=pid, pgid=pgid):
                _unlink_marker(marker)
                removed += 1
    if removed:
        logger.info(
            "gc_goal_runtime_markers: removed %d stale marker(s) under %s",
            removed,
            workspace,
        )
    return removed


__all__ = [
    "drain_goal_runtime",
    "gc_goal_runtime_markers",
    "marker_owner_valid",
    "protected_process_ids",
]
