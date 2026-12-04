"""Tests for LookupGuidanceMiddleware lookup-convergence hints."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from langchain.agents.middleware.types import ModelRequest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from soothe.prompts import LOOKUP_CONVERGENCE_HINT, LOOKUP_SERIAL_WAVE_HINT
from soothe.sloop.middleware import LookupGuidanceMiddleware
from soothe.sloop.middleware.lookup_guidance import LookupTrail, lookup_trail
from soothe.sloop.utils.config_keys import SOOTHE_EVAL_STEP_ID_KEY

_CONFIGURABLE = "soothe.sloop.decompose.runtime.langgraph_configurable"


def _wave(*tool_names: str) -> list[Any]:
    calls = [
        {"name": name, "args": {}, "id": f"{name}-{index}"} for index, name in enumerate(tool_names)
    ]
    ai = AIMessage(content="", tool_calls=calls)
    results = [
        ToolMessage(content="result", tool_call_id=call["id"], name=call["name"]) for call in calls
    ]
    return [ai, *results]


def _messages(*waves: tuple[str, ...]) -> list[Any]:
    history: list[Any] = [HumanMessage(content="EXECUTION TASK: find the cause")]
    for names in waves:
        history.extend(_wave(*names))
    return history


def _request(messages: list[Any], *, system: str | list[Any] = "policy") -> ModelRequest:
    return ModelRequest(
        model=GenericFakeChatModel(messages=iter([AIMessage(content="ok")])),
        messages=messages,
        system_message=SystemMessage(content=system),
        tools=[],
        state={},
    )


def _forwarded(request: ModelRequest, conf: dict[str, Any] | None = None) -> ModelRequest:
    seen: dict[str, ModelRequest] = {}

    async def handler(req: ModelRequest) -> str:
        seen["request"] = req
        return "response"

    with patch(_CONFIGURABLE, return_value=conf or {}):
        asyncio.run(LookupGuidanceMiddleware().awrap_model_call(request, handler))
    return seen["request"]


def _system_text(request: ModelRequest) -> str:
    content = request.system_message.content
    if isinstance(content, str):
        return content
    return "\n".join(block["text"] for block in content if isinstance(block, dict))


def _loop_conf(**limits: int) -> dict[str, Any]:
    return {"soothe_config": SimpleNamespace(agent=SimpleNamespace(loop=SimpleNamespace(**limits)))}


def test_lookup_trail_counts_only_lookup_tools() -> None:
    trail = lookup_trail(_messages(("read_file", "write_file"), ("grep",), ("run_command",)))

    assert trail == LookupTrail(lookups=2, settled_lookups=2, serial_streak=0)


def test_lookup_trail_ignores_history_before_the_step_message() -> None:
    messages = [*_wave("read_file"), *_messages(("read_file",))]

    assert lookup_trail(messages).lookups == 1


def test_lookup_trail_excludes_the_latest_wave_from_settled_lookups() -> None:
    trail = lookup_trail(_messages(("grep", "grep"), ("read_file", "read_file", "read_file")))

    assert trail.lookups == 5
    assert trail.settled_lookups == 2


@pytest.mark.parametrize(
    ("waves", "streak"),
    [
        pytest.param((("read_file",), ("read_file",), ("read_file",)), 3),
        pytest.param((("grep",), ("grep",), ("read_file",)), 1),
        pytest.param((("read_file",), ("write_file",)), 0),
        pytest.param((("read_file", "read_file"), ("read_file", "read_file")), 0),
        pytest.param((("read_file",), ("read_file",), ("read_file", "grep")), 0),
        pytest.param((("read_file",), ("read_file",), ("read_file",), ("edit_lines",)), 0),
    ],
)
def test_serial_streak_requires_single_same_tool_lookup_waves(
    waves: tuple[tuple[str, ...], ...], streak: int
) -> None:
    assert lookup_trail(_messages(*waves)).serial_streak == streak


def test_three_serial_lookup_waves_inject_batching_hint() -> None:
    forwarded = _forwarded(_request(_messages(("read_file",), ("read_file",), ("read_file",))))

    text = _system_text(forwarded)
    assert text.startswith("policy\n\n")
    assert LOOKUP_SERIAL_WAVE_HINT in text


def test_two_serial_lookup_waves_inject_nothing() -> None:
    forwarded = _forwarded(_request(_messages(("read_file",), ("read_file",))))

    assert _system_text(forwarded) == "policy"


def test_search_then_read_dependency_chain_injects_nothing() -> None:
    forwarded = _forwarded(
        _request(_messages(("grep",), ("read_file",), ("grep",), ("read_file",)))
    )

    assert _system_text(forwarded) == "policy"


def test_batched_wave_ends_the_streak() -> None:
    forwarded = _forwarded(
        _request(_messages(("read_file",), ("read_file",), ("read_file", "grep")))
    )

    assert _system_text(forwarded) == "policy"


def test_serial_wave_streak_config_raises_the_bar() -> None:
    conf = _loop_conf(lookup_serial_wave_streak=4)
    three_waves = _messages(("read_file",), ("read_file",), ("read_file"))
    four_waves = _messages(("read_file",), ("read_file",), ("read_file",), ("read_file",))

    assert LOOKUP_SERIAL_WAVE_HINT not in _system_text(_forwarded(_request(three_waves), conf))
    assert LOOKUP_SERIAL_WAVE_HINT in _system_text(_forwarded(_request(four_waves), conf))


def test_convergence_hint_fires_when_lookup_count_crosses_threshold() -> None:
    conf = _loop_conf(lookup_convergence_threshold=4, lookup_serial_wave_streak=0)
    before = _messages(("grep", "grep"), ("read_file",))
    at_threshold = _messages(("grep", "grep"), ("read_file",), ("read_file",))
    past_threshold = _messages(("grep", "grep"), ("read_file",), ("read_file",), ("grep", "glob"))

    assert LOOKUP_CONVERGENCE_HINT not in _system_text(_forwarded(_request(before), conf))
    fired = _system_text(_forwarded(_request(at_threshold), conf))
    assert LOOKUP_CONVERGENCE_HINT.format(count=4) in fired
    assert LOOKUP_CONVERGENCE_HINT not in _system_text(_forwarded(_request(past_threshold), conf))


def test_convergence_hint_refires_at_the_next_multiple() -> None:
    conf = _loop_conf(lookup_convergence_threshold=2, lookup_serial_wave_streak=0)
    messages = _messages(*[("grep", "glob")] * 4)

    assert LOOKUP_CONVERGENCE_HINT.format(count=8) in _system_text(
        _forwarded(_request(messages), conf)
    )


def test_default_thresholds_inject_nothing_below_fifteen_lookups() -> None:
    forwarded = _forwarded(_request(_messages(*[("read_file", "read_file")] * 6)))

    assert _system_text(forwarded) == "policy"


def test_both_hints_can_fire_together_in_order() -> None:
    conf = _loop_conf(lookup_convergence_threshold=3)
    text = _system_text(
        _forwarded(_request(_messages(("read_file",), ("read_file",), ("read_file",))), conf)
    )

    assert text.index(LOOKUP_CONVERGENCE_HINT.format(count=3)) < text.index(LOOKUP_SERIAL_WAVE_HINT)


def test_zero_thresholds_disable_both_hints() -> None:
    conf = _loop_conf(lookup_convergence_threshold=0, lookup_serial_wave_streak=0)

    assert (
        _system_text(
            _forwarded(_request(_messages(("read_file",), ("read_file",), ("read_file",))), conf)
        )
        == "policy"
    )


def test_missing_loop_config_uses_default_thresholds() -> None:
    conf = {"soothe_config": SimpleNamespace(agent=SimpleNamespace())}
    messages = _messages(*[("read_file", "read_file")] * 8)

    assert LOOKUP_CONVERGENCE_HINT.format(count=16) in _system_text(
        _forwarded(_request(messages), conf)
    )


def test_eval_threads_are_exempt() -> None:
    conf = {SOOTHE_EVAL_STEP_ID_KEY: "EVL-01", **_loop_conf(lookup_convergence_threshold=1)}

    assert _system_text(_forwarded(_request(_messages(("read_file",))), conf)) == "policy"


def test_block_system_content_receives_a_new_text_block() -> None:
    request = _request(_messages(("read_file",), ("read_file",), ("read_file",)))
    request = request.override(
        system_message=SystemMessage(content=[{"type": "text", "text": "policy"}])
    )

    content = _forwarded(request).system_message.content

    assert content[0] == {"type": "text", "text": "policy"}
    assert content[1]["text"].endswith(LOOKUP_SERIAL_WAVE_HINT)


def test_middleware_is_registered_in_the_host_suffix() -> None:
    from soothe.coreagent.builder import AgentBuilder

    kinds = [type(middleware) for middleware in AgentBuilder()._host_middleware_suffix()]

    assert LookupGuidanceMiddleware in kinds
