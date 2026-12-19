"""Regression nails for rail-goal loop creation workspace parity."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from soothe_daemon.protocol.error_codes import ErrorCode
from soothe_daemon.protocol.router import MessageRouter


def _make_daemon(*, mount: Any = None) -> MagicMock:
    daemon = MagicMock()
    daemon._config = SimpleNamespace(workspace_mount=mount)
    for name in (
        "_send_client_message",
        "register_loop",
        "update_loop_metadata",
        "subscribe_loop",
        "enqueue",
        "increment_loop_message_count",
    ):
        setattr(daemon, name, AsyncMock())
    daemon._persistence_manager = SimpleNamespace(
        register_loop=daemon.register_loop,
        update_loop_metadata=daemon.update_loop_metadata,
        increment_loop_message_count=daemon.increment_loop_message_count,
    )
    daemon._session_manager = SimpleNamespace(subscribe_loop=daemon.subscribe_loop)
    daemon._loop_input_dispatcher = SimpleNamespace(enqueue=daemon.enqueue)
    return daemon


async def _forward(daemon: MagicMock, msg: dict[str, Any]) -> None:
    router = MessageRouter(daemon)
    await router._forward_rail_goal_to_loop(
        "client-1",
        goal_text="do it",
        rail_id="rail-1",
        msg={**msg, "request_id": "rid-1"},
        request_id="rid-1",
    )


@pytest.mark.asyncio
async def test_rail_goal_rejects_workspace_uri_scheme() -> None:
    daemon = _make_daemon()

    await _forward(daemon, {"goal": "do it", "workspace": "s3://bucket/key"})

    response = daemon._send_client_message.await_args.args[1]
    assert response["error"]["code"] == int(ErrorCode.WORKSPACE_RESOLUTION_FAILED)
    daemon.register_loop.assert_not_awaited()


@pytest.mark.asyncio
async def test_rail_goal_rejects_workspace_sync_source() -> None:
    daemon = _make_daemon()

    await _forward(daemon, {"goal": "do it", "workspace_sync_source": "host"})

    response = daemon._send_client_message.await_args.args[1]
    assert response["error"]["code"] == int(ErrorCode.WORKSPACE_RESOLUTION_FAILED)
    daemon.register_loop.assert_not_awaited()


@pytest.mark.asyncio
async def test_rail_goal_persists_isolation_and_mapping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("soothe.config.SOOTHE_HOME", str(tmp_path / "soothe-home"))
    mount = SimpleNamespace(
        host_root=str(tmp_path / "host"),
        container_root="/workspace",
        is_configured=True,
    )
    daemon = _make_daemon(mount=mount)

    await _forward(
        daemon,
        {"goal": "do it", "user_id": "alice", "client_workspace_id": "cw-1"},
    )

    kwargs = daemon.update_loop_metadata.await_args.kwargs
    assert kwargs["user_id"] == "alice"
    assert kwargs["client_workspace_id"] == "cw-1"
    assert kwargs["workspace_mapping"] == {
        "host_root": mount.host_root,
        "container_root": mount.container_root,
    }
