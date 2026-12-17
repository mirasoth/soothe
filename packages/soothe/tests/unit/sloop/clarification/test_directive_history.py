"""Stable human-directive ids over the clarification history (IG-843).

Loop 9ed4 regression: directive ids were re-derived positionally at read time
and the resume-turn history write clobbered prior entries, so `H1` meant
"Cleanse then commit" in early audit rounds and "No, just verify" in later
rounds of the same goal — the final verdict acknowledged the wrong directive.
"""

from __future__ import annotations

from soothe.sloop.clarification.directive_history import (
    answer_directive_id,
    append_history_entry,
    human_directive_ids,
    is_human_directive_answer,
)


def test_human_answer_is_a_directive() -> None:
    assert is_human_directive_answer("human", "Cleanse then commit")
    assert not is_human_directive_answer("human", "")
    assert not is_human_directive_answer("human", "(retry)")
    assert not is_human_directive_answer("human", "(no answer)")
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
        history, questions=["Q1"], answers=["(retry)"], source="human", confidence=None
    )
    append_history_entry(
        history, questions=["Q2"], answers=["(no answer)"], source="human", confidence=None
    )
    append_history_entry(
        history, questions=["Q3"], answers=["real"], source="human", confidence=None
    )

    assert human_directive_ids(history) == ["H1"]


def test_legacy_entries_are_backfilled_in_place() -> None:
    """Entries written before `directive_ids` get ids on first read."""
    history = [
        {
            "questions": ["Cleanse before committing?"],
            "answers": ["Cleanse then commit"],
            "source": "human",
            "confidence": None,
        }
    ]
    assert human_directive_ids(history) == ["H1"]
    # The backfill is persisted on the entry, not recomputed.
    assert history[0]["directive_ids"] == ["H1"]


def test_trimmed_history_does_not_renumber() -> None:
    """The 20-entry cap drops the oldest entry but never renumbers ids."""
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
