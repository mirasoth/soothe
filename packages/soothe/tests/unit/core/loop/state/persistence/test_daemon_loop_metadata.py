"""Tests for daemon loop metadata preservation across checkpoint writes."""

from __future__ import annotations

import pytest

from soothe.sloop.checkpoints.daemon_loop_metadata import (
    extract_daemon_loop_metadata,
    merge_daemon_loop_metadata,
)


def test_extract_daemon_loop_metadata_filters_strange_loop_fields() -> None:
    data = {
        "loop_id": "loop-1",
        "status": "running",
        "current_workspace": "/var/lib/soothe/workspaces/project",
        "client_workspace": "/Users/me/project",
        "workspace_mapping": {
            "host_root": "/Users/me",
            "container_root": "/var/lib/soothe/workspaces",
        },
        "resume_topic": "Explicit work request: file counting operation.",
        "goal_history": [{"goal_id": "g1"}],
    }
    extracted = extract_daemon_loop_metadata(data)
    assert extracted == {
        "current_workspace": "/var/lib/soothe/workspaces/project",
        "client_workspace": "/Users/me/project",
        "workspace_mapping": {
            "host_root": "/Users/me",
            "container_root": "/var/lib/soothe/workspaces",
        },
        "resume_topic": "Explicit work request: file counting operation.",
    }


def test_merge_daemon_loop_metadata_overlays_preserved_fields() -> None:
    checkpoint_data = {
        "loop_id": "loop-1",
        "status": "running",
        "goal_history": [],
    }
    preserved = {
        "current_workspace": "/var/lib/soothe/workspaces/project",
        "client_workspace": "/Users/me/project",
        "resume_topic": "Auth module build",
    }
    merged = merge_daemon_loop_metadata(checkpoint_data, preserved)
    assert merged["current_workspace"] == "/var/lib/soothe/workspaces/project"
    assert merged["client_workspace"] == "/Users/me/project"
    assert merged["resume_topic"] == "Auth module build"
    assert merged["goal_history"] == []


def test_merge_daemon_loop_metadata_noop_when_empty() -> None:
    checkpoint_data = {"loop_id": "loop-1", "status": "idle"}
    assert merge_daemon_loop_metadata(checkpoint_data, {}) is checkpoint_data


@pytest.mark.asyncio
async def test_load_preserved_daemon_metadata_reads_only_metadata_keys() -> None:
    from unittest.mock import AsyncMock

    from soothe.sloop.checkpoints.daemon_loop_metadata import (
        load_preserved_daemon_metadata,
    )

    cur = AsyncMock()
    cur.fetchone = AsyncMock(
        return_value={
            "current_workspace": "/var/lib/soothe/workspaces/project",
            "client_workspace": "/Users/me/project",
            "is_ephemeral": False,
            "resume_topic": "Count production files per package",
            "client_workspace_fallback": "/fallback/workspace",
            "user_id": None,
        }
    )
    preserved = await load_preserved_daemon_metadata(cur, "loop-1")
    assert preserved["current_workspace"] == "/var/lib/soothe/workspaces/project"
    assert preserved["client_workspace"] == "/Users/me/project"
    assert preserved["resume_topic"] == "Count production files per package"
    # JSON false is a real value and must survive the None filter.
    assert preserved["is_ephemeral"] is False
    # Bare-column fallback only applies when the payload key is absent.
    assert "user_id" not in preserved
    # Must extract keys via JSONB access, never select the full blob.
    sql = cur.execute.call_args[0][0]
    assert "checkpoint_data->" in sql
    assert "checkpoint_data," not in sql
    assert "client_workspace_fallback" in sql


@pytest.mark.asyncio
async def test_load_preserved_daemon_metadata_falls_back_to_bare_column() -> None:
    from unittest.mock import AsyncMock

    from soothe.sloop.checkpoints.daemon_loop_metadata import (
        load_preserved_daemon_metadata,
    )

    cur = AsyncMock()
    cur.fetchone = AsyncMock(
        return_value={
            "client_workspace": None,
            "client_workspace_fallback": "/fallback/workspace",
        }
    )
    preserved = await load_preserved_daemon_metadata(cur, "loop-1")
    assert preserved == {"client_workspace": "/fallback/workspace"}


@pytest.mark.asyncio
async def test_merge_checkpoint_with_preserved_metadata_overlays_existing_row() -> None:
    from unittest.mock import AsyncMock

    from soothe.sloop.checkpoints.daemon_loop_metadata import (
        merge_checkpoint_with_preserved_metadata,
    )

    cur = AsyncMock()
    cur.fetchone = AsyncMock(
        return_value={
            "current_workspace": "/var/lib/soothe/workspaces/project",
            "client_workspace": "/Users/me/project",
            "resume_topic": "Count production files per package",
            "client_workspace_fallback": None,
        }
    )
    merged = await merge_checkpoint_with_preserved_metadata(
        cur,
        "loop-1",
        {"loop_id": "loop-1", "status": "running", "goal_history": []},
    )
    assert merged["current_workspace"] == "/var/lib/soothe/workspaces/project"
    assert merged["resume_topic"] == "Count production files per package"
    assert merged["goal_history"] == []
