"""Tests for clarification history in the ROOT_EVAL eval envelope.

The eval envelope feeds the coverage-audit LLM its step brief. When prior
clarification Q&A exist in ``clarification_history`` (answered by veritas
or a human), they must appear in the envelope so the eval LLM does not
re-ask the same question — the root cause of the d3b2 coverage-gate dead
loop where ``coverage_verdict(complete=false, pending_clarification=…)``
cycled indefinitely.
"""

from __future__ import annotations

from types import SimpleNamespace

from soothe.sloop.clarification.directive_history import (
    VERITAS_NO_ANSWER_SENTINEL,
    VERITAS_RETRY_SENTINEL,
)
from soothe.sloop.stations.decompose.root_eval import (
    _eval_envelope,
    _eval_verdict_complete,
    _format_prior_clarifications,
    _human_directive_ids,
)


def _history_entry(
    questions: list,
    answers: list[str],
    *,
    source: str = "veritas",
    confidence: float | None = 0.70,
    directive_ids: list | None = None,
) -> dict:
    if directive_ids is None:
        # Entries written by the current code always carry per-answer ids;
        # non-human answers hold `None` slots.
        directive_ids = [None] * len(answers)
    return {
        "questions": questions,
        "answers": answers,
        "source": source,
        "confidence": confidence,
        "directive_ids": directive_ids,
    }


def test_format_empty_history_returns_empty_string() -> None:
    """No history → no section."""
    assert _format_prior_clarifications(None) == ""
    assert _format_prior_clarifications([]) == ""


def test_format_skips_retry_sentinel_answers() -> None:
    """Autopilot ``(retry)`` sentinels are not real answers — skip them."""
    history = [
        _history_entry(
            [{"question": "Which approach?", "header": "Approach"}],
            [VERITAS_RETRY_SENTINEL],
        )
    ]
    assert _format_prior_clarifications(history) == ""


def test_format_real_answer_produces_section() -> None:
    """A veritas-answered question renders as a prior-clarification line."""
    history = [
        _history_entry(
            [{"question": "Which integration approach?", "header": "Integration"}],
            ["Depend on veya-streaming"],
        )
    ]
    result = _format_prior_clarifications(history)
    assert "PRIOR CLARIFICATIONS" in result
    assert "Which integration approach?" in result
    assert "Depend on veya-streaming" in result
    assert "do NOT re-ask" in result


def test_format_handles_string_questions() -> None:
    """Plain-string questions (not QuestionSpec dicts) are handled."""
    history = [_history_entry(["Which crate?"], ["soothe-core"], source="human", confidence=None)]
    result = _format_prior_clarifications(history)
    assert "Which crate?" in result
    assert "soothe-core" in result
    assert "source=human" in result


def test_format_mixed_real_and_retry_keeps_real_only() -> None:
    """When some answers are retry sentinels and others are real, keep the real ones."""
    history = [
        _history_entry(
            ["Q1", "Q2"],
            [VERITAS_RETRY_SENTINEL, "real answer"],
        )
    ]
    result = _format_prior_clarifications(history)
    assert "Q1" not in result
    assert "Q2" in result
    assert "real answer" in result


def test_eval_envelope_without_history_has_no_prior_section() -> None:
    """The envelope omits the prior-clarifications section when history is empty."""
    envelope = _eval_envelope("do something", [])
    assert "PRIOR CLARIFICATIONS" not in envelope


def test_eval_envelope_with_history_includes_prior_section() -> None:
    """The envelope includes prior Q&A so the eval LLM sees answered questions."""
    history = [
        _history_entry(
            [{"question": "Which approach?", "header": "Approach"}],
            ["Refactor into shared crate"],
        )
    ]
    envelope = _eval_envelope("analyze integration", [], prior_clarifications=history)
    assert "PRIOR CLARIFICATIONS" in envelope
    assert "Which approach?" in envelope
    assert "Refactor into shared crate" in envelope


def test_eval_envelope_with_only_retry_history_omits_section() -> None:
    """Retry-only history does not produce a misleading empty section."""
    history = [
        _history_entry(["Q1"], [VERITAS_RETRY_SENTINEL]),
    ]
    envelope = _eval_envelope("goal", [], prior_clarifications=history)
    assert "PRIOR CLARIFICATIONS" not in envelope


def test_human_answer_is_an_authoritative_directive() -> None:
    """A human answer becomes a numbered, in-scope goal directive (loop 0ac1)."""
    history = [
        _history_entry(
            ["Review more broadly?"],
            ["Review more broadly"],
            source="human",
            confidence=None,
            directive_ids=["H1"],
        )
    ]
    assert _human_directive_ids(history) == ["H1"]
    section = _format_prior_clarifications(history)
    assert "[H1]" in section
    assert "in-scope goal extension" in section
    assert "do NOT re-ask" in section
    envelope = _eval_envelope("review and find bug", [], prior_clarifications=history)
    assert "[H1]" in envelope
    assert "acknowledged_human_directives" in envelope


def test_partially_answered_human_entry_numbers_only_real_answers() -> None:
    """A multi-question human entry with unanswered pairs keeps ID alignment."""
    history = [
        _history_entry(
            ["Q1", "Q2", "Q3"],
            [VERITAS_NO_ANSWER_SENTINEL, VERITAS_RETRY_SENTINEL, "real answer"],
            source="human",
            confidence=None,
            directive_ids=[None, None, "H1"],
        )
    ]
    assert _human_directive_ids(history) == ["H1"]
    section = _format_prior_clarifications(history)
    assert "[H1]" in section
    assert "[H2]" not in section
    assert "[H3]" not in section
    assert "expected: H1)" in section


def test_veritas_answer_is_not_a_directive() -> None:
    """Only human answers extend goal scope; veritas answers are guesses."""
    history = [_history_entry(["Which approach?"], ["Use shared crate"])]
    assert _human_directive_ids(history) == []
    assert "[H1]" not in _format_prior_clarifications(history)


def test_complete_verdict_must_acknowledge_human_directives() -> None:
    """A complete verdict that ignores a human directive forces a re-audit."""
    latest = SimpleNamespace(
        execution=SimpleNamespace(outcome={"coverage_verdict": {"complete": True}})
    )
    assert _eval_verdict_complete(latest) is True
    assert _eval_verdict_complete(latest, human_directive_ids=["H1"]) is False
    acknowledged = SimpleNamespace(
        execution=SimpleNamespace(
            outcome={
                "coverage_verdict": {
                    "complete": True,
                    "acknowledged_human_directives": ["H1"],
                }
            }
        )
    )
    assert _eval_verdict_complete(acknowledged, human_directive_ids=["H1"]) is True
