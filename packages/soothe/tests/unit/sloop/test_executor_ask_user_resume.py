"""Clarification-resume replay must not re-run veritas nor leak its output (IG-SLP-017).

LangGraph re-executes an interrupted node from its start, so the ask_user gate's
``aafter_model`` hook ran veritas a second time before ``interrupt()`` returned
the queued human answer (66s / 11k tokens wasted), and the veritas chat-model
call — nested inside the step graph — had its JSON streamed as assistant chunks,
which the executor then recorded as the step's final text.
"""

from __future__ import annotations

from typing import Any

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import HumanMessage
from langchain_core.runnables.config import RunnableConfig, ensure_config
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from soothe.sloop.clarification.protocol import ClarificationRequest, LoopStateView
from soothe.sloop.engine.execute.executor import _is_ask_user_resume_payload
from soothe.subagents.veritas import implementation as veritas_impl


def test_ask_user_resume_payload_is_recognized() -> None:
    assert _is_ask_user_resume_payload({"i1": {"answers": ["Full cross-repo replacement"]}}) is True
    assert _is_ask_user_resume_payload({"i1": {"decisions": [{"type": "approve"}]}}) is False
    assert _is_ask_user_resume_payload(["loose"]) is False
    assert _is_ask_user_resume_payload(None) is False


async def _stream_nested_model_chunks(*, quiet: bool) -> str:
    """Run a node that makes a nested chat-model call, then interrupts."""
    model = GenericFakeChatModel(messages=iter(['{"reasoning": "veritas"}']))

    async def node(state: dict[str, Any], config: RunnableConfig) -> dict[str, Any]:
        if quiet:
            with veritas_impl._outside_message_stream():
                await model.ainvoke([HumanMessage("x")], config={"run_name": "veritas"})
        else:
            await model.ainvoke([HumanMessage("x")], config={"run_name": "veritas"})
        interrupt({"questions": ["q"]})
        return {}  # pragma: no cover — the interrupt above always fires first

    graph = StateGraph(dict)
    graph.add_node("n", node)
    graph.add_edge(START, "n")
    graph.add_edge("n", END)
    compiled = graph.compile()
    seen: list[str] = []
    async for _ns, mode, data in compiled.astream(
        {"messages": [HumanMessage("hi")]},
        config={"tags": ["seq:step:1"]},
        stream_mode=["messages"],
        subgraphs=True,
    ):
        if mode == "messages":
            seen.append(str(data[0].content))
    return "".join(seen)


@pytest.mark.asyncio
async def test_quiet_veritas_call_is_absent_from_message_stream() -> None:
    assert await _stream_nested_model_chunks(quiet=True) == ""


@pytest.mark.asyncio
async def test_unflagged_nested_call_is_streamed() -> None:
    """Control: without the tag LangGraph emits the nested call's chunks."""
    assert await _stream_nested_model_chunks(quiet=False) == '{"reasoning": "veritas"}'


@pytest.mark.asyncio
async def test_outside_message_stream_tags_the_call_and_restores_ambient() -> None:
    before = list(ensure_config().get("tags", []))
    with veritas_impl._outside_message_stream():
        inside = list(ensure_config().get("tags", []))
    after = list(ensure_config().get("tags", []))
    assert "nostream" in inside
    assert "nostream" not in before
    assert after == before


@pytest.mark.asyncio
async def test_veritas_answer_runs_its_model_call_outside_the_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real veritas call site wraps `ainvoke_structured_traced`."""
    seen_tags: list[list[str]] = []

    async def _fake(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        seen_tags.append(list(ensure_config().get("tags", [])))
        return {
            "reasoning": "r",
            "answers": ["focus on token refresh"],
            "confidence": 0.85,
            "defer": False,
            "rationale": "user explicitly mentioned auth",
        }

    monkeypatch.setattr(veritas_impl, "ainvoke_structured_traced", _fake)
    request = ClarificationRequest(
        questions=("q?",),
        origin_node="execute",
        origin_interrupt_id="i",
        loop_state=LoopStateView(
            goal_id="g",
            goal_description="refine auth",
            user_request="please refine auth",
            iteration=0,
            intent_classification="agentic",
            plan_summary="explored auth/",
            recent_step_outputs=(),
            workspace_summary="src/auth/",
            active_skills=(),
            active_mcp_servers=(),
        ),
    )
    result = await veritas_impl.answer(request, model=object())  # type: ignore[arg-type]
    assert result.answers == ["focus on token refresh"]
    assert seen_tags and all("nostream" in tags for tags in seen_tags)
