"""Tests for IG-SLP-016 decompose changes: verdict seeding + strip log dedup.

A retry attempt re-binds the decompose runtime with a fresh ``JevStepState``.
Without a seed, the t=0 finish-vs-split classifier re-ran on an identical tool
trajectory. ``bind_decompose_runtime(verdict_seed=...)`` pre-evaluates the
state so the classifier is skipped, while re-check milestones still re-decide.
The plan/ask strip DEBUG log is deduped per (mode, step).
"""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from langchain.agents.middleware.types import ModelRequest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from soothe.sloop.decompose.middleware import (
    _try_jev_finish_vs_split,
    reset_decompose_injection_log_state,
)
from soothe.sloop.decompose.runtime import (
    bind_decompose_runtime,
    current_jev_state,
    reset_decompose_runtime,
)
from soothe.sloop.middleware import DecomposeTaskMiddleware
from soothe.sloop.utils.config_keys import (
    SOOTHE_DECOMPOSE_STEP_ID_KEY,
    SOOTHE_INTERACTION_MODE_KEY,
    SOOTHE_STEP_DESCRIPTION_KEY,
)

_CONFIGURABLE = "soothe.sloop.decompose.runtime.langgraph_configurable"
_TYPESAFE = "soothe.sloop.decompose.decompose_typesafe.decide_finish_vs_split_typesafe"


def _request() -> ModelRequest:
    return ModelRequest(
        model=GenericFakeChatModel(messages=iter([AIMessage(content="ok")])),
        messages=[HumanMessage(content="do the work")],
        system_message=SystemMessage(content="orig"),
        tools=[SimpleNamespace(name="read_file")],
        state={},
    )


def _tool_names(request: ModelRequest) -> list[str]:
    return [getattr(t, "name", None) for t in (request.tools or [])]


def test_verdict_seed_skips_classifier_at_t0() -> None:
    """A seeded retry attempt adopts the verdict without a classifier call."""
    reset_decompose_injection_log_state()
    sink: list = []
    tokens = bind_decompose_runtime(step_id="SEED-01", sink=sink, verdict_seed="finish")
    try:
        classifier = AsyncMock(return_value=None)
        conf = {
            SOOTHE_DECOMPOSE_STEP_ID_KEY: "SEED-01",
            SOOTHE_STEP_DESCRIPTION_KEY: "Do the full work",
        }
        with patch(_CONFIGURABLE, return_value=conf), patch(_TYPESAFE, new=classifier):
            verdict = asyncio.run(_try_jev_finish_vs_split(conf))
        assert verdict == "finish"
        classifier.assert_not_awaited()
    finally:
        reset_decompose_runtime(tokens)


def test_unseeded_bind_runs_classifier_at_t0() -> None:
    """Without a seed the first model call runs the classifier as before."""
    reset_decompose_injection_log_state()
    sink: list = []
    tokens = bind_decompose_runtime(step_id="SEED-02", sink=sink)
    try:
        classifier = AsyncMock(return_value="finish")
        conf = {
            SOOTHE_DECOMPOSE_STEP_ID_KEY: "SEED-02",
            SOOTHE_STEP_DESCRIPTION_KEY: "Do the full work",
        }
        with patch(_CONFIGURABLE, return_value=conf), patch(_TYPESAFE, new=classifier):
            verdict = asyncio.run(_try_jev_finish_vs_split(conf))
        assert verdict == "finish"
        classifier.assert_awaited_once()
    finally:
        reset_decompose_runtime(tokens)


def test_seeded_finish_strips_decompose_tool() -> None:
    """The seeded verdict shapes the tool surface (finish → stripped)."""
    reset_decompose_injection_log_state()
    middleware = DecomposeTaskMiddleware()
    request = _request()
    request = request.override(tools=[*request.tools, *DecomposeTaskMiddleware.tools])
    sink: list = []
    tokens = bind_decompose_runtime(step_id="SEED-03", sink=sink, verdict_seed="finish")
    try:
        conf = {SOOTHE_DECOMPOSE_STEP_ID_KEY: "SEED-03"}
        with patch(_CONFIGURABLE, return_value=conf):
            forwarded = middleware.modify_request(request)
        assert "decompose_task" not in _tool_names(forwarded)
    finally:
        reset_decompose_runtime(tokens)


def test_verdict_seed_none_keeps_state_fresh() -> None:
    """`verdict_seed=None` (the default) leaves the state unevaluated."""
    sink: list = []
    tokens = bind_decompose_runtime(step_id="SEED-04", sink=sink)
    try:
        state = current_jev_state()
        assert state is not None
        assert state.evaluated is False
        assert state.verdict is None
    finally:
        reset_decompose_runtime(tokens)


def test_plan_mode_strip_log_deduped_per_step(caplog) -> None:
    """The plan-mode strip log fires once per (mode, step), not per hop."""
    reset_decompose_injection_log_state()
    middleware = DecomposeTaskMiddleware()
    conf = {
        SOOTHE_DECOMPOSE_STEP_ID_KEY: "PLAN-01",
        SOOTHE_INTERACTION_MODE_KEY: "plan",
    }
    with (
        patch(_CONFIGURABLE, return_value=conf),
        caplog.at_level(logging.DEBUG, logger="soothe.sloop.decompose.middleware"),
    ):
        middleware.modify_request(_request())
        middleware.modify_request(_request())
        middleware.modify_request(_request())

    strip_lines = [
        r for r in caplog.records if "stripped decompose_task for plan mode" in r.getMessage()
    ]
    assert len(strip_lines) == 1
