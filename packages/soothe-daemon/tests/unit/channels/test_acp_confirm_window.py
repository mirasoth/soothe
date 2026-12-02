"""IG-SLP-017: the ACP channel applies a veritas proposal when nobody answers."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from soothe_daemon.channels import acp as acp_mod
from soothe_daemon.channels.acp import ACPChannel, _auto_answer_from_event


class _Manager:
    def __init__(self) -> None:
        self.submitted: list[dict[str, Any]] = []

    async def submit_loop_input(self, loop_id: str, text: str, **kwargs: Any) -> None:
        self.submitted.append({"loop_id": loop_id, "text": text, **kwargs})


def _channel() -> tuple[ACPChannel, _Manager]:
    channel = ACPChannel.__new__(ACPChannel)
    manager = _Manager()
    channel._manager = manager  # type: ignore[attr-defined]
    return channel, manager


def _event(**overrides: Any) -> dict[str, Any]:
    event: dict[str, Any] = {
        "type": "soothe.loop.clarification.requested",
        "origin_node": "execute",
        "questions": [{"question": "Q?"}],
        "mode": "auto_confirm",
        "auto_answer": ["yes"],
        "confidence": 0.8,
        "confirm_timeout_s": 10.0,
    }
    event.update(overrides)
    return event


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        (_event(), (["yes"], 10.0)),
        (_event(mode="manual"), (None, 0.0)),  # no proposal → human gate
        (_event(confirm_timeout_s=0), (None, 0.0)),  # window disabled
        (_event(auto_answer=["yes", "extra"]), (None, 0.0)),  # arity mismatch
        (_event(auto_answer=["  "]), (None, 0.0)),  # blank answer
        (_event(auto_answer=[1]), (None, 0.0)),  # non-string
    ],
)
def test_auto_answer_from_event(event: dict[str, Any], expected: tuple[Any, float]) -> None:
    assert _auto_answer_from_event(event, 1) == expected


async def _submit(channel: ACPChannel, fut: asyncio.Future[dict[str, Any]], **kwargs: Any) -> None:
    await channel._submit_clarification_answer(
        fut=fut,
        session_id="s1",
        loop_id="loop-1",
        questions=[{"question": "Q?"}],
        origin_node="execute",
        plan_path="",
        **kwargs,
    )


@pytest.mark.asyncio
async def test_confirm_window_expiry_applies_the_proposal() -> None:
    channel, manager = _channel()
    fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
    await _submit(channel, fut, auto_answer=["yes"], confirm_timeout_s=0.01)
    assert len(manager.submitted) == 1
    assert manager.submitted[0]["clarification_answers"] == ["yes"]


@pytest.mark.asyncio
async def test_reply_inside_the_window_is_the_human_answer() -> None:
    channel, manager = _channel()
    loop = asyncio.get_running_loop()
    fut: asyncio.Future[dict[str, Any]] = loop.create_future()
    loop.call_later(0.001, fut.set_result, {"action": "accept", "content": {"answer_0": "no"}})
    await _submit(channel, fut, auto_answer=["yes"], confirm_timeout_s=5.0)
    assert manager.submitted[0]["clarification_answers"] == ["no"]


@pytest.mark.asyncio
async def test_human_gate_without_a_proposal_never_submits_on_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(acp_mod, "_PERMISSION_TIMEOUT_S", 0.01)
    channel, manager = _channel()
    fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
    await _submit(channel, fut)
    assert manager.submitted == []
