"""IG-816: the veritas confirm window across policy, middleware and detector."""

from __future__ import annotations

from typing import Any

import pytest

from soothe.sloop.clarification import interactive as interactive_mod
from soothe.sloop.clarification.detector import ClarificationDetector
from soothe.sloop.clarification.interactive import InteractiveClarificationPolicy
from soothe.sloop.clarification.origins import ORIGIN_EXECUTE
from soothe.sloop.clarification.protocol import ClarificationRequest
from tests.unit.sloop.middleware.test_ask_user_gate import (
    _ask_tc,
    _gate,
    _runtime,
    _schema,
    _state,
    _stub_interrupt,
    _stub_writer,
    _Veritas,
    _view,
)


def _request(metadata: dict[str, Any] | None = None) -> ClarificationRequest:
    return ClarificationRequest(
        questions=("Q?",),
        origin_node=ORIGIN_EXECUTE,
        origin_interrupt_id="i1",
        loop_state=_view(),
        metadata=metadata or {},
    )


def _capture_interrupt(monkeypatch: pytest.MonkeyPatch, resume: Any) -> list[dict[str, Any]]:
    captured: list[dict[str, Any]] = []

    def _fake(payload: dict[str, Any]) -> Any:
        captured.append(payload)
        return resume

    monkeypatch.setattr(interactive_mod, "interrupt", _fake)
    return captured


@pytest.mark.asyncio
async def test_proposal_is_announced_and_parked(monkeypatch: pytest.MonkeyPatch) -> None:
    """auto_confirm announces the proposal and carries it on the interrupt."""
    emitted: list[tuple[str, dict[str, Any]]] = []

    async def _emit(name: str, data: dict[str, Any]) -> None:
        emitted.append((name, data))

    captured = _capture_interrupt(monkeypatch, {"answers": ["auth flows"]})
    policy = InteractiveClarificationPolicy(emit=_emit)
    answer = await policy.answer_as_manual_fallback(
        _request(),
        auto_answer=("auth flows",),
        auto_confidence=0.8,
        confirm_timeout_s=10.0,
        auto_rationale="clear from context",
    )

    assert answer.source == "veritas"
    assert answer.confidence == pytest.approx(0.8)
    assert answer.audit == {"auto_answer_confirmed": True, "rationale": "clear from context"}
    assert emitted[0][0] == "clarification_requested"
    assert emitted[0][1]["mode"] == "auto_confirm"
    assert emitted[0][1]["auto_answer"] == ["auth flows"]
    assert emitted[0][1]["confirm_timeout_s"] == 10.0
    assert captured[0]["auto_answer"] == ["auth flows"]


@pytest.mark.asyncio
async def test_overriding_the_proposal_is_a_human_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _capture_interrupt(monkeypatch, {"answers": ["something else"]})
    policy = InteractiveClarificationPolicy()
    answer = await policy.answer_as_manual_fallback(
        _request(), auto_answer=("auth flows",), confirm_timeout_s=10.0
    )
    assert captured  # the park happened
    assert answer.source == "human"
    assert answer.answers == ("something else",)
    assert answer.audit == {"overrode_auto_answer": True, "auto_answer": ["auth flows"]}


@pytest.mark.asyncio
async def test_proposal_without_a_window_is_a_plain_human_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """confirm_timeout_s=0 → the policy does not propose; nothing is preselected."""
    emitted: list[dict[str, Any]] = []

    async def _emit(_name: str, data: dict[str, Any]) -> None:
        emitted.append(data)

    captured = _capture_interrupt(monkeypatch, {"answers": ["x"]})
    policy = InteractiveClarificationPolicy(emit=_emit)
    await policy.answer_as_manual_fallback(
        _request(), auto_answer=("auth flows",), confirm_timeout_s=0.0
    )
    assert emitted[0]["mode"] == "manual"
    assert "auto_answer" not in emitted[0]
    assert "auto_answer" not in captured[0]


@pytest.mark.asyncio
async def test_resume_replay_does_not_reannounce(monkeypatch: pytest.MonkeyPatch) -> None:
    emitted: list[dict[str, Any]] = []

    async def _emit(_name: str, data: dict[str, Any]) -> None:
        emitted.append(data)

    _capture_interrupt(monkeypatch, {"answers": ["auth flows"]})
    policy = InteractiveClarificationPolicy(emit=_emit)
    answer = await policy.answer_as_manual_fallback(
        _request(),
        announce=False,
        auto_answer=("auth flows",),
        confirm_timeout_s=10.0,
    )
    assert emitted == []
    assert answer.source == "veritas"


@pytest.mark.asyncio
async def test_middleware_defers_a_confident_answer_as_a_proposal(monkeypatch) -> None:
    """With a human attached the confident answer is not applied inline."""
    captured = _stub_interrupt(monkeypatch, {"answers": ["human pick"]})
    _stub_writer(monkeypatch)
    veritas = _Veritas(_schema(["pkg-a"], confidence=0.9, rationale="r"))
    state = _state([_ask_tc(["Which package?"])])
    result = await _gate(veritas).aafter_model(state, _runtime(human=True))

    assert len(captured) == 1
    payload = captured[0]
    assert payload["gate_deferred"] is True
    # The proposal is marked by `gate_proposed`; `gate_deferred_kind`
    # carries only a defer kind (a gate-mode token previously leaked into
    # the deferred-event taxonomy downstream).
    assert payload["gate_proposed"] is True
    assert payload["gate_deferred_kind"] == "explicit"
    assert payload["auto_answer"] == ["pkg-a"]
    assert payload["auto_confidence"] == pytest.approx(0.9)
    assert payload["auto_rationale"] == "r"
    # The human's resumed answer is what the tool sees.
    tool_msg = next(m for m in result["messages"] if m.__class__.__name__ == "ToolMessage")
    assert "human pick" in tool_msg.content


@pytest.mark.asyncio
async def test_middleware_applies_the_answer_when_nobody_can_confirm(monkeypatch) -> None:
    captured = _stub_interrupt(monkeypatch, {"answers": []})
    _stub_writer(monkeypatch)
    veritas = _Veritas(_schema(["pkg-a"], confidence=0.9))
    state = _state([_ask_tc(["Which package?"])])
    result = await _gate(veritas).aafter_model(state, _runtime(human=False))
    assert captured == []
    tool_msg = next(m for m in result["messages"] if m.__class__.__name__ == "ToolMessage")
    assert "pkg-a" in tool_msg.content


def test_detector_persists_the_proposal_on_the_request() -> None:
    detector = ClarificationDetector()
    request = detector.from_interrupt(
        {
            "type": "ask_user",
            "questions": [{"question": "Q?", "header": "Q"}],
            "gate_deferred": True,
            "gate_deferred_kind": "auto_confirm",
            "auto_answer": ["yes"],
            "auto_confidence": 0.8,
            "auto_rationale": "r",
        },
        interrupt_id="i1",
        origin_node="execute",
        loop_state=_view(),
    )
    assert request is not None
    assert request.metadata["gate_deferred"] is True
    assert request.metadata["auto_answer"] == ["yes"]
    assert request.metadata["auto_confidence"] == pytest.approx(0.8)
    assert request.metadata["auto_rationale"] == "r"
