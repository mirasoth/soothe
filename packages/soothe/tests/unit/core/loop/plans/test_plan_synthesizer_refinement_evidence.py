"""Tests for refinement ledger evidence in ``synthesize_plan`` (IG-SLP-016).

A refinement pass must project the execute_step ledger as evidence (the
research narrative that produced the draft), but must drop plan-shaped rows —
the plan-mode step's final ``## Plan:`` document that produced the draft —
so the model is not anchored on the stale plan it is being asked to revise.
"""

from __future__ import annotations

import types
from unittest.mock import AsyncMock, patch

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from soothe.sloop.plans.plan_synthesizer import (
    _build_refinement_trigger,
    synthesize_plan,
)

_WRAPPER = "soothe.sloop.plans.plan_synthesizer.GraphPromptWrapper"


def _build_ctx(loop_messages: list) -> types.SimpleNamespace:
    loop_state = types.SimpleNamespace(
        goal="build a face detection demo",
        thread_id="t1",
        iteration=0,
        workspace="/ws",
        loop_messages=loop_messages,
    )
    return types.SimpleNamespace(loop_state=loop_state)


def _wrapper_returning(messages: list):
    """Patch GraphPromptWrapper.project_ledger to return a fixed projection."""

    class _Projection:
        def __init__(self, msgs: list) -> None:
            self.messages = msgs

    class _Wrapper:
        def __init__(self, _config) -> None:
            pass

        def project_ledger(self, **_kwargs):
            return _Projection(messages)

    return _Wrapper


@pytest.mark.asyncio
async def test_refinement_prepends_ledger_evidence() -> None:
    """Ledger evidence rows are prepended ahead of the refinement trigger."""
    evidence = [
        HumanMessage(content="EXECUTION TASK: research the workspace"),
        AIMessage(content="Researched chirpy-worker wiring; found aiortc in deps."),
    ]
    ctx = _build_ctx(loop_messages=evidence)
    llm = types.SimpleNamespace(ainvoke=AsyncMock(return_value=AIMessage(content="plan")))

    with patch(_WRAPPER, _wrapper_returning(list(evidence))):
        await synthesize_plan(
            ctx,
            llm=llm,
            config=None,
            refinement_comments="use ingress",
            prior_plan="## Plan: Original\n\nOld plan.",
        )

    messages = llm.ainvoke.call_args.args[0]
    # system + evidence + refinement trigger.
    assert len(messages) == 2 + len(evidence)
    assert str(evidence[1].content) in str(messages[2].content)
    assert _build_refinement_trigger("use ingress", "## Plan: Original\n\nOld plan.") in str(
        messages[-1].content
    )


@pytest.mark.asyncio
async def test_refinement_drops_plan_shaped_rows() -> None:
    """The draft's own `## Plan:` row is excluded from refinement evidence."""
    evidence = [
        AIMessage(content="Researched chirpy-worker wiring."),
        AIMessage(content="## Plan: Original\n\nThe full draft plan body."),
    ]
    ctx = _build_ctx(loop_messages=evidence)
    llm = types.SimpleNamespace(ainvoke=AsyncMock(return_value=AIMessage(content="plan")))

    with patch(_WRAPPER, _wrapper_returning(list(evidence))):
        await synthesize_plan(
            ctx,
            llm=llm,
            config=None,
            refinement_comments="use ingress",
            prior_plan="## Plan: Original\n\nOld plan.",
        )

    messages = llm.ainvoke.call_args.args[0]
    # system + 1 evidence row (plan-shaped dropped) + refinement trigger.
    assert len(messages) == 3
    joined = "\n".join(str(m.content) for m in messages)
    assert "Researched chirpy-worker wiring." in joined
    assert "The full draft plan body." not in joined.split("Previous plan draft")[0]


@pytest.mark.asyncio
async def test_refinement_degrades_without_ledger() -> None:
    """Projection failure (no ledger on state) keeps the prior message list."""
    ctx = _build_ctx(loop_messages=None)
    llm = types.SimpleNamespace(ainvoke=AsyncMock(return_value=AIMessage(content="plan")))

    await synthesize_plan(
        ctx,
        llm=llm,
        config=None,
        refinement_comments="use ingress",
        prior_plan="## Plan: Original\n\nOld plan.",
    )

    messages = llm.ainvoke.call_args.args[0]
    # system + refinement trigger only.
    assert len(messages) == 2
    assert isinstance(messages[-1], HumanMessage)


@pytest.mark.asyncio
async def test_non_refinement_projection_untouched() -> None:
    """Fresh synthesis keeps the existing evidence + trigger assembly."""
    evidence = [AIMessage(content="evidence row")]
    ctx = _build_ctx(loop_messages=evidence)
    llm = types.SimpleNamespace(ainvoke=AsyncMock(return_value=AIMessage(content="plan")))

    with patch(_WRAPPER, _wrapper_returning(list(evidence))):
        await synthesize_plan(ctx, llm=llm, config=None)

    messages = llm.ainvoke.call_args.args[0]
    assert len(messages) == 2 + 1  # system + evidence + human trigger
