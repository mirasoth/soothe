"""Tests for folding unpaired tool messages at the model-call boundary."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from langchain.agents.middleware.types import ModelRequest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.graph.message import add_messages
from soothe_nano.llm.message import lc_to_litellm_messages

from soothe.coreagent.builder import AgentBuilder
from soothe.sloop.clarification.gate_kinds import AskUserResumeMarker
from soothe.sloop.middleware import OrphanToolMessageMiddleware
from soothe.sloop.middleware.tool_message_wire import legalize_tool_messages
from soothe.sloop.utils.config_keys import SOOTHE_ASK_USER_RESUME_KEY
from tests.unit.sloop.middleware.test_ask_user_gate import (
    _ask_tc,
    _gate,
    _runtime,
    _schema,
    _state,
    _stub_interrupt,
    _stub_writer,
    _Veritas,
)


def _call(name: str, call_id: str) -> dict[str, Any]:
    return {"type": "tool_call", "name": name, "args": {}, "id": call_id}


def _result(content: str, call_id: str) -> ToolMessage:
    return ToolMessage(content=content, tool_call_id=call_id)


def _request(messages: list[Any]) -> ModelRequest:
    return ModelRequest(
        model=GenericFakeChatModel(messages=iter([AIMessage(content="ok")])),
        messages=messages,
        system_message=SystemMessage(content="policy"),
        tools=[],
        state={},
    )


def _forwarded(request: ModelRequest) -> ModelRequest:
    seen: dict[str, ModelRequest] = {}

    async def handler(req: ModelRequest) -> str:
        seen["request"] = req
        return "response"

    asyncio.run(OrphanToolMessageMiddleware().awrap_model_call(request, handler))
    return seen["request"]


def test_paired_tool_messages_are_untouched() -> None:
    messages = [
        HumanMessage(content="task"),
        AIMessage(content="", tool_calls=[_call("read_file", "c1")]),
        _result("file", "c1"),
    ]
    assert legalize_tool_messages(messages) is messages


def test_orphan_tool_message_becomes_human_text() -> None:
    messages = [
        AIMessage(content="", tool_calls=[], id="ai-1"),
        _result("User answered:\nQ: ...\nA: yes", "ask-1"),
    ]
    out = legalize_tool_messages(messages)
    assert isinstance(out[1], HumanMessage)
    assert out[1].content == "User answered:\nQ: ...\nA: yes"
    assert [m["role"] for m in lc_to_litellm_messages(out)] == ["assistant", "user"]


def test_mixed_batch_keeps_only_the_paired_result() -> None:
    messages = [
        AIMessage(content="", tool_calls=[_call("read_file", "c1")]),
        _result("User answered: yes", "ask-1"),
        _result("file", "c1"),
    ]
    out = legalize_tool_messages(messages)
    assert isinstance(out[1], HumanMessage)
    assert out[2] is messages[2]
    assert [m["role"] for m in lc_to_litellm_messages(out)] == [
        "assistant",
        "user",
        "tool",
    ]


def test_intervening_human_message_ends_the_tool_response_run() -> None:
    messages = [
        AIMessage(content="", tool_calls=[_call("read_file", "c1")]),
        HumanMessage(content="CONTINUE THIS STEP"),
        _result("file", "c1"),
    ]
    out = legalize_tool_messages(messages)
    assert isinstance(out[2], HumanMessage)
    assert out[2].content == "file"


def test_empty_call_id_is_folded() -> None:
    messages = [ToolMessage(content="answer", tool_call_id="")]
    out = legalize_tool_messages(messages)
    assert isinstance(out[0], HumanMessage)
    assert "tool" not in [m["role"] for m in lc_to_litellm_messages(out)]


def test_middleware_overrides_only_messages() -> None:
    request = _request(
        [
            AIMessage(content="", tool_calls=[]),
            _result("User answered: yes", "ask-1"),
        ]
    )
    out = _forwarded(request)
    assert out is not request
    assert out.system_message == request.system_message
    assert out.tools == request.tools
    assert isinstance(out.messages[1], HumanMessage)


def test_builder_installs_middleware_as_innermost_host_wrapper() -> None:
    suffix = AgentBuilder(None)._host_middleware_suffix()
    assert isinstance(suffix[-1], OrphanToolMessageMiddleware)


@pytest.mark.asyncio
async def test_gate_resume_history_is_wire_legal(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_interrupt(monkeypatch, {"answers": ["先讨论这个方案"]})
    _stub_writer(monkeypatch)
    runtime = _runtime(human=True)
    runtime.config["configurable"][SOOTHE_ASK_USER_RESUME_KEY] = AskUserResumeMarker()
    state = _state([_ask_tc(["讨论范围？"], call_id="ask-1")])
    result = await _gate(_Veritas(_schema(["ignored"]))).aafter_model(state, runtime)
    assert result is not None

    merged = add_messages(state["messages"], result["messages"])
    wire = lc_to_litellm_messages(legalize_tool_messages(merged))
    assert "tool" not in [m["role"] for m in wire]
    assert any("先讨论这个方案" in str(m["content"]) for m in wire)


def test_middleware_keeps_valid_request_identity() -> None:
    request = _request(
        [
            AIMessage(content="", tool_calls=[_call("read_file", "c1")]),
            _result("file", "c1"),
        ]
    )
    assert _forwarded(request) is request
