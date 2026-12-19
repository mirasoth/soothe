"""Nails for the retired job RPC rejection texts."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from soothe_daemon.protocol.error_codes import ErrorCode
from soothe_daemon.protocol.router import _REMOVED_JOB_RPC_MESSAGES, MessageRouter


@pytest.mark.asyncio
@pytest.mark.parametrize("method", sorted(_REMOVED_JOB_RPC_MESSAGES))
async def test_removed_job_rpc_keeps_its_message(method: str) -> None:
    daemon = MagicMock()
    daemon._send_client_message = AsyncMock()
    router = MessageRouter(daemon)

    await router._reject_removed_job_rpc(
        "client-1", {"type": method, "job_id": "job-1", "request_id": "rid-1"}
    )

    response = daemon._send_client_message.await_args.args[1]
    assert response["error"]["code"] == int(ErrorCode.AUTOPILOT_NOT_READY)
    assert response["error"]["message"] == _REMOVED_JOB_RPC_MESSAGES[method]


@pytest.mark.asyncio
async def test_removed_job_rpc_requires_job_id() -> None:
    daemon = MagicMock()
    daemon._send_client_message = AsyncMock()
    router = MessageRouter(daemon)

    await router._reject_removed_job_rpc("client-1", {"type": "job_status"})

    response = daemon._send_client_message.await_args.args[1]
    assert response["error"]["code"] == int(ErrorCode.INVALID_REQUEST)
    assert response["error"]["message"] == "job_id is required"
