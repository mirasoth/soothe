"""Regression nails for WhatsApp bridge dedup and reconnect cadence."""

from __future__ import annotations

import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import soothe_daemon.channels.whatsapp as whatsapp_module
from soothe_daemon.channels.whatsapp import WhatsAppChannel, WhatsAppConfig


def _channel() -> WhatsAppChannel:
    channel = WhatsAppChannel(WhatsAppConfig(), MagicMock())
    channel.is_allowed = MagicMock(return_value=True)  # type: ignore[method-assign]
    channel._handle_message = AsyncMock()  # type: ignore[method-assign]
    return channel


@pytest.mark.asyncio
async def test_missing_bridge_message_id_still_deduplicates() -> None:
    channel = _channel()
    payload = {
        "type": "message",
        "pn": "12345@s.whatsapp.net",
        "sender": "12345@s.whatsapp.net",
        "content": "hello",
        "timestamp": 100,
    }

    await channel._handle_bridge_message(json.dumps(payload))
    await channel._handle_bridge_message(json.dumps(payload))

    assert channel._handle_message.await_count == 1
    assert len(channel._processed_message_ids) == 1


@pytest.mark.asyncio
async def test_distinct_content_without_id_is_not_deduplicated() -> None:
    channel = _channel()
    base = {
        "type": "message",
        "pn": "12345@s.whatsapp.net",
        "sender": "12345@s.whatsapp.net",
        "timestamp": 100,
    }

    await channel._handle_bridge_message(json.dumps({**base, "content": "one"}))
    await channel._handle_bridge_message(json.dumps({**base, "content": "two"}))

    assert channel._handle_message.await_count == 2


class _FakeWS:
    def __aiter__(self) -> _FakeWS:
        return self

    async def __anext__(self) -> str:
        raise StopAsyncIteration

    async def send(self, payload: str) -> None:
        pass


class _FakeConnect:
    async def __aenter__(self) -> _FakeWS:
        return _FakeWS()

    async def __aexit__(self, *_args: object) -> bool:
        return False


@pytest.mark.asyncio
async def test_normal_bridge_close_waits_before_reconnect() -> None:
    channel = _channel()
    observed: dict[str, object] = {}

    async def _stop_on_sleep(_seconds: float) -> None:
        observed["connected"] = channel._connected
        observed["ws"] = channel._ws
        channel._running = False

    fake_websockets = SimpleNamespace(connect=lambda _url: _FakeConnect())
    with (
        patch.dict(sys.modules, {"websockets": fake_websockets}),
        patch.object(whatsapp_module, "WEBSOCKETS_AVAILABLE", True),
        patch.object(
            whatsapp_module.asyncio, "sleep", new=AsyncMock(side_effect=_stop_on_sleep)
        ) as sleep,
    ):
        await channel.start()

    sleep.assert_awaited_once_with(5)
    assert observed == {"connected": False, "ws": None}
