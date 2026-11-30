"""IG-LOOP-021 orphaned clarification answer conversion tests.

An answer arriving when the loop's last goal boundary is not parked
``awaiting_clarification`` is orphaned (bf99: the ask was auto-answered or
the goal completed underneath it). The daemon converts it to a seeded
continuation goal (origin goal text + embedded answers, deterministic
``fol_clar_*`` id, duplicate detection via committed boundary lineage)
instead of letting it degrade to a bare goal text with no original request
in context.
"""

from __future__ import annotations

from typing import Any

from soothe_daemon.server.handlers import DaemonHandlersMixin


def _boundary(
    *,
    seq: int = 1,
    status: str = "completed",
    goal_text: str = "download the case and add it to the plaza",
    follow_on_id: str | None = None,
) -> Any:
    data: dict[str, Any] = {
        "goal_index": 0,
        "goal_id": "",
        "goal_text": goal_text,
        "status": status,
        "goal_completion_text": "done",
    }
    if follow_on_id:
        data["follow_on_id"] = follow_on_id
    return type("Boundary", (), {"seq": seq, "data": data})()


class _StubLedger:
    def __init__(self, boundaries: list[Any]) -> None:
        self._boundaries = boundaries

    @property
    def boundaries(self) -> list[Any]:
        return self._boundaries


class _StubCardManager:
    def __init__(self, boundaries: list[Any]) -> None:
        self._ledger = _StubLedger(boundaries)

    async def ensure_for_loop(self, loop_id: str) -> _StubLedger:
        return self._ledger


class _StubHandlers:
    """Minimal stand-in exposing the mixin's orphan conversion method."""

    def __init__(self, boundaries: list[Any]) -> None:
        self._card_manager = _StubCardManager(boundaries)

    _convert_orphan_clarification_answer = DaemonHandlersMixin._convert_orphan_clarification_answer


_ANSWER_TEXT = "A1: only show 2-3 samples | A2: local build"
_ANSWERS = ["A1: only show 2-3 samples", "A2: local build"]


async def test_parked_boundary_keeps_in_place_resume() -> None:
    h = _StubHandlers([_boundary(status="awaiting_clarification")])
    result = await h._convert_orphan_clarification_answer(
        "loop-1", answer_text=_ANSWER_TEXT, answer_list=_ANSWERS
    )
    assert result is None


async def test_completed_boundary_converts_to_seeded_continuation() -> None:
    h = _StubHandlers([_boundary(status="completed")])
    result = await h._convert_orphan_clarification_answer(
        "loop-1", answer_text=_ANSWER_TEXT, answer_list=_ANSWERS
    )
    assert result is not None and not result.get("duplicate")
    text = result["text"]
    assert "download the case and add it to the plaza" in text
    for answer in _ANSWERS:
        assert answer in text
    assert result["follow_on_id"].startswith("fol_clar_")


async def test_answer_text_used_when_list_missing() -> None:
    h = _StubHandlers([_boundary(status="handed_off")])
    result = await h._convert_orphan_clarification_answer(
        "loop-1", answer_text=_ANSWER_TEXT, answer_list=None
    )
    assert result is not None and _ANSWER_TEXT in result["text"]


async def test_duplicate_continuation_is_dropped() -> None:
    first = _boundary(status="completed")
    h = _StubHandlers([first])
    result = await h._convert_orphan_clarification_answer(
        "loop-1", answer_text=_ANSWER_TEXT, answer_list=_ANSWERS
    )
    assert result is not None
    handoff_id = result["follow_on_id"]
    # The continuation turn commits a boundary carrying the follow_on_id.
    h2 = _StubHandlers(
        [
            first,
            _boundary(
                seq=2,
                status="completed",
                goal_text="continuation",
                follow_on_id=handoff_id,
            ),
        ]
    )
    dup = await h2._convert_orphan_clarification_answer(
        "loop-1", answer_text=_ANSWER_TEXT, answer_list=_ANSWERS
    )
    assert dup == {"duplicate": True}


async def test_no_boundaries_keeps_in_place_resume() -> None:
    h = _StubHandlers([])
    assert (
        await h._convert_orphan_clarification_answer(
            "loop-1", answer_text=_ANSWER_TEXT, answer_list=_ANSWERS
        )
        is None
    )


async def test_boundary_without_goal_text_keeps_in_place_resume() -> None:
    h = _StubHandlers([_boundary(status="completed", goal_text="")])
    assert (
        await h._convert_orphan_clarification_answer(
            "loop-1", answer_text=_ANSWER_TEXT, answer_list=_ANSWERS
        )
        is None
    )


async def test_empty_answers_are_not_converted() -> None:
    h = _StubHandlers([_boundary(status="completed")])
    assert (
        await h._convert_orphan_clarification_answer("loop-1", answer_text="   ", answer_list=[])
        is None
    )


async def test_missing_card_manager_keeps_in_place_resume() -> None:
    h = _StubHandlers([_boundary(status="completed")])
    h._card_manager = None
    assert (
        await h._convert_orphan_clarification_answer(
            "loop-1", answer_text=_ANSWER_TEXT, answer_list=_ANSWERS
        )
        is None
    )
