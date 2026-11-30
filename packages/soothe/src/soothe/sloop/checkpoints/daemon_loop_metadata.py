"""Daemon-owned loop metadata preserved across StrangeLoop checkpoint writes."""

from __future__ import annotations

from typing import Any

DAEMON_LOOP_METADATA_KEYS = frozenset(
    {
        "current_workspace",
        "client_workspace",
        "client_workspace_id",
        "user_id",
        "workspace_mapping",
        "is_ephemeral",
        # Resume-picker label (written once at first goal intake; not part of
        # StrangeLoopCheckpoint). Must survive full checkpoint replaces.
        "resume_topic",
    }
)


def extract_daemon_loop_metadata(data: dict[str, Any] | None) -> dict[str, Any]:
    """Extract daemon-owned fields from a loop metadata dict."""
    if not data:
        return {}
    return {
        key: data[key] for key in DAEMON_LOOP_METADATA_KEYS if key in data and data[key] is not None
    }


def merge_daemon_loop_metadata(
    checkpoint_data: dict[str, Any],
    preserved: dict[str, Any],
) -> dict[str, Any]:
    """Overlay daemon-owned fields onto StrangeLoop checkpoint JSON."""
    if not preserved:
        return checkpoint_data
    merged = dict(checkpoint_data)
    merged.update(preserved)
    return merged


async def load_preserved_daemon_metadata(cur: Any, loop_id: str) -> dict[str, Any]:
    """Load daemon metadata for `loop_id` from `agentloop_checkpoints`.

    Extracts only the preserved keys via JSONB `->` access instead of
    deserializing the full checkpoint payload inside the durable
    goal-boundary transaction. Key names are static constants, never
    user input, so the identifier interpolation is safe.
    """
    keys = sorted(DAEMON_LOOP_METADATA_KEYS)
    columns = ", ".join(f"checkpoint_data->'{key}' AS {key}" for key in keys)
    await cur.execute(
        f"""
        SELECT {columns}, client_workspace AS client_workspace_fallback
        FROM agentloop_checkpoints WHERE loop_id = %s
        """,
        (loop_id,),
    )
    row = await cur.fetchone()
    if not row:
        return {}
    preserved = {key: row[key] for key in DAEMON_LOOP_METADATA_KEYS if row.get(key) is not None}
    client_ws = row.get("client_workspace_fallback")
    if client_ws is not None:
        preserved.setdefault("client_workspace", client_ws)
    return preserved


async def merge_checkpoint_with_preserved_metadata(
    cur: Any,
    loop_id: str,
    checkpoint_data: dict[str, Any],
) -> dict[str, Any]:
    """Overlay preserved daemon metadata onto a StrangeLoop checkpoint payload."""
    preserved = await load_preserved_daemon_metadata(cur, loop_id)
    return merge_daemon_loop_metadata(checkpoint_data, preserved)


__all__ = [
    "DAEMON_LOOP_METADATA_KEYS",
    "extract_daemon_loop_metadata",
    "load_preserved_daemon_metadata",
    "merge_checkpoint_with_preserved_metadata",
    "merge_daemon_loop_metadata",
]
