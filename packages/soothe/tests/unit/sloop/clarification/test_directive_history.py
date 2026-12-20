"""Stable human-directive ids over the clarification history.

Regression: directive ids were re-derived positionally at read time
and the resume-turn history write clobbered prior entries, so `H1` meant
"Cleanse then commit" in early audit rounds and "No, just verify" in later
rounds of the same goal — the final verdict acknowledged the wrong directive.
"""

from __future__ import annotations

from soothe.sloop.clarification.directive_history import (
    DIRECTIVE_HIGH_WATER_KEY,
    VERITAS_NO_ANSWER_SENTINEL,
    VERITAS_RETRY_SENTINEL,
    answer_directive_id,
    append_history_entry,
    backfill_directive_ids,
    cap_history,
    human_directive_ids,
    is_human_directive_answer,
)


def test_human_answer_is_a_directive() -> None:
    assert is_human_directive_answer("human", "Cleanse then commit")
    assert not is_human_directive_answer("human", "")
    assert not is_human_directive_answer("human", VERITAS_RETRY_SENTINEL)
    assert not is_human_directive_answer("human", VERITAS_NO_ANSWER_SENTINEL)
    assert not is_human_directive_answer("veritas", "some answer")


def test_append_assigns_sequential_ids_to_human_answers() -> None:
    history: list[dict] = []
    append_history_entry(
        history,
        questions=["Cleanse before committing?"],
        answers=["Cleanse then commit"],
        source="human",
        confidence=None,
    )
    append_history_entry(
        history,
        questions=["Cleanse again before verifying?"],
        answers=["No, just verify"],
        source="human",
        confidence=None,
    )

    assert human_directive_ids(history) == ["H1", "H2"]
    assert answer_directive_id(history[0], 0) == "H1"
    assert answer_directive_id(history[1], 0) == "H2"


def test_veritas_entries_do_not_consume_ids() -> None:
    history: list[dict] = []
    append_history_entry(
        history, questions=["Q1"], answers=["auto"], source="veritas", confidence=0.9
    )
    append_history_entry(
        history, questions=["Q2"], answers=["real"], source="human", confidence=None
    )

    assert human_directive_ids(history) == ["H1"]


def test_retry_sentinels_do_not_consume_ids() -> None:
    history: list[dict] = []
    append_history_entry(
        history,
        questions=["Q1"],
        answers=[VERITAS_RETRY_SENTINEL],
        source="human",
        confidence=None,
    )
    append_history_entry(
        history,
        questions=["Q2"],
        answers=[VERITAS_NO_ANSWER_SENTINEL],
        source="human",
        confidence=None,
    )
    append_history_entry(
        history, questions=["Q3"], answers=["real"], source="human", confidence=None
    )

    assert human_directive_ids(history) == ["H1"]


def test_trimmed_history_does_not_renumber() -> None:
    """Trimming old entries drops them but never renumbers directive ids."""
    history: list[dict] = []
    append_history_entry(
        history, questions=["Q0"], answers=["first"], source="human", confidence=None
    )
    for i in range(1, 25):
        append_history_entry(
            history, questions=[f"Q{i}"], answers=[f"a{i}"], source="veritas", confidence=0.5
        )
    append_history_entry(
        history, questions=["Q-last"], answers=["last"], source="human", confidence=None
    )
    del history[0]

    ids = human_directive_ids(history)
    assert ids == ["H2"], "H1 stays retired with its trimmed entry"


def test_cap_history_keeps_high_water_marker_when_top_id_is_trimmed() -> None:
    """Trimming the entry holding the highest id must not free that id for reuse."""
    history: list[dict] = []
    append_history_entry(
        history, questions=["Q1"], answers=["first directive"], source="human", confidence=None
    )
    for i in range(2, 7):
        append_history_entry(
            history, questions=[f"Q{i}"], answers=[f"a{i}"], source="veritas", confidence=0.5
        )
    assert human_directive_ids(history) == ["H1"]

    trimmed = cap_history(history, 3)
    assert len(trimmed) == 3
    assert trimmed[0][DIRECTIVE_HIGH_WATER_KEY] == 1
    assert history is not trimmed  # the caller's list is not mutated in place

    append_history_entry(
        trimmed, questions=["Q-next"], answers=["second directive"], source="human", confidence=None
    )
    assert human_directive_ids(trimmed) == ["H2"], "H1 must never be reused after trimming"


def test_cap_history_no_marker_when_high_water_entry_survives() -> None:
    """No marker is added when the surviving window still holds the top id."""
    history: list[dict] = []
    for i in range(1, 4):
        append_history_entry(
            history, questions=[f"Q{i}"], answers=[f"d{i}"], source="human", confidence=None
        )

    trimmed = cap_history(history, 3)
    assert all(DIRECTIVE_HIGH_WATER_KEY not in item for item in trimmed)
    append_history_entry(trimmed, questions=["Q4"], answers=["d4"], source="human", confidence=None)
    assert human_directive_ids(trimmed) == ["H1", "H2", "H3", "H4"]


def test_cap_history_preserves_multiple_retired_ids() -> None:
    """A marker holds the high-water mark even when several directives were trimmed."""
    history: list[dict] = []
    for i in range(1, 4):
        append_history_entry(
            history, questions=[f"Q{i}"], answers=[f"d{i}"], source="human", confidence=None
        )
    for i in range(4, 10):
        append_history_entry(
            history, questions=[f"Q{i}"], answers=[f"a{i}"], source="veritas", confidence=0.5
        )

    trimmed = cap_history(history, 2)
    assert trimmed[0][DIRECTIVE_HIGH_WATER_KEY] == 3
    append_history_entry(
        trimmed, questions=["Q-next"], answers=["new directive"], source="human", confidence=None
    )
    assert human_directive_ids(trimmed) == ["H4"]


def test_cap_history_below_cap_is_identity() -> None:
    """A history within the cap is returned unchanged, with no marker."""
    history: list[dict] = []
    append_history_entry(history, questions=["Q1"], answers=["d1"], source="human", confidence=None)
    assert cap_history(history, 10) is history
    assert all(DIRECTIVE_HIGH_WATER_KEY not in item for item in history)


def test_marker_entry_is_inert_to_qa_readers() -> None:
    """The high-water marker is not interpreted as a directive or an answer."""
    history: list[dict] = [{DIRECTIVE_HIGH_WATER_KEY: 5}]
    assert human_directive_ids(history) == []
    append_history_entry(
        history, questions=["Q"], answers=["answer"], source="human", confidence=None
    )
    assert human_directive_ids(history) == ["H6"]


def test_cap_history_keeps_the_newest_entry() -> None:
    """Trimming never drops the answer that was just appended."""
    history: list[dict] = []
    append_history_entry(
        history, questions=["Q1"], answers=["first directive"], source="human", confidence=None
    )
    for i in range(2, 6):
        append_history_entry(
            history, questions=[f"Q{i}"], answers=[f"a{i}"], source="veritas", confidence=0.5
        )
    newest = append_history_entry(
        history, questions=["Q-last"], answers=["latest"], source="veritas", confidence=0.5
    )

    trimmed = cap_history(history, 3)

    assert trimmed[-1] is newest


def test_backfill_assigns_ids_to_legacy_entries() -> None:
    """Entries written before the field existed get stable ids in history order."""
    history = [
        {
            "questions": ["Q1"],
            "answers": ["legacy directive"],
            "source": "human",
            "confidence": None,
        },
        {
            "questions": ["Q2"],
            "answers": ["veritas answer"],
            "source": "veritas",
            "confidence": 0.4,
        },
        {
            "questions": ["Q3"],
            "answers": ["second directive"],
            "source": "human",
            "confidence": None,
        },
    ]

    backfilled = backfill_directive_ids(history)

    assert backfilled is history
    assert human_directive_ids(backfilled) == ["H1", "H2"]
    assert answer_directive_id(backfilled[1], 0) is None


def test_backfill_never_renumbers_stored_ids() -> None:
    """Stored ids win; only missing slots are minted after the high-water mark."""
    history = [
        {
            "questions": ["Q1"],
            "answers": ["stored directive"],
            "source": "human",
            "confidence": None,
            "directive_ids": ["H7"],
        },
        {
            "questions": ["Q2"],
            "answers": ["legacy directive"],
            "source": "human",
            "confidence": None,
        },
    ]

    backfill_directive_ids(history)

    assert human_directive_ids(history) == ["H7", "H8"]


def test_backfill_then_append_continues_the_sequence() -> None:
    history = [
        {
            "questions": ["Q1"],
            "answers": ["legacy directive"],
            "source": "human",
            "confidence": None,
        }
    ]
    backfill_directive_ids(history)

    append_history_entry(
        history, questions=["Q2"], answers=["new directive"], source="human", confidence=None
    )

    assert human_directive_ids(history) == ["H1", "H2"]
