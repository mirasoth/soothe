"""B2 fixes: sentinel single-source and real-answer classification.

The veritas-failure long sentinels previously lived as private copies in
three writer files while every prior-answer filter recognized only the
legacy short spellings — a `source="retry"` entry could be replayed as a
real prior answer (and skip a coverage gate on it). All writers and filters
now import the same constants, and "is this a real answer" has one owner:
`directive_history.is_real_answer`.
"""

from __future__ import annotations

from soothe.sloop.clarification.directive_history import (
    NO_ANSWER_SENTINEL,
    RETRY_SENTINEL,
    VERITAS_NO_ANSWER_SENTINEL,
    VERITAS_RETRY_SENTINEL,
    answered_question_map,
    is_human_directive_answer,
    is_real_answer,
    prior_answers_for_questions,
)


def _entry(source: str, answers: list[str], questions: list[str] | None = None) -> dict:
    return {
        "questions": [{"question": q} for q in (questions or ["Which scope?"])],
        "answers": answers,
        "source": source,
        "confidence": None,
    }


class TestIsRealAnswer:
    def test_retry_source_is_never_real(self) -> None:
        assert is_real_answer("retry", "do the thing") is False

    def test_bypass_source_is_never_real(self) -> None:
        assert is_real_answer("bypass", "proceed") is False

    def test_all_sentinel_spellings_are_not_real(self) -> None:
        for sentinel in (
            RETRY_SENTINEL,
            NO_ANSWER_SENTINEL,
            VERITAS_RETRY_SENTINEL,
            VERITAS_NO_ANSWER_SENTINEL,
        ):
            assert is_real_answer("human", sentinel) is False
            assert is_real_answer("veritas", sentinel) is False

    def test_human_directive_requires_real_answer(self) -> None:
        assert is_human_directive_answer("human", "Cleanse then commit") is True
        # A human entry whose answer text is the long sentinel is not a
        # directive (previously only the short spellings were excluded).
        assert is_human_directive_answer("human", VERITAS_RETRY_SENTINEL) is False


class TestAnsweredQuestionMap:
    def test_long_retry_sentinel_is_not_replayed(self) -> None:
        """The exact 7e4b-class defect: the veritas long sentinel written by
        the auto policy / inline gate previously passed the short-form-only
        filter and replayed as a real prior answer."""
        history = [_entry("retry", [VERITAS_RETRY_SENTINEL])]
        assert answered_question_map(history) == {}

    def test_retry_provenance_is_not_replayed(self) -> None:
        history = [_entry("retry", ["Try a different action"])]
        assert answered_question_map(history) == {}

    def test_veritas_and_human_answers_replay(self) -> None:
        history = [
            _entry("veritas", ["Use blue-green"]),
            _entry("human", ["then commit"]),
        ]
        assert answered_question_map(history) == {"which scope?": "then commit"}

    def test_prior_answers_none_when_only_sentinels(self) -> None:
        questions = [{"question": "Which scope?"}]
        history = [_entry("retry", [VERITAS_RETRY_SENTINEL], questions)]
        assert prior_answers_for_questions(questions, history) is None
