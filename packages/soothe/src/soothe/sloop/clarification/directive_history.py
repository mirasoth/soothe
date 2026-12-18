"""Stable human-directive ids over the clarification history.

The clarification history is the graph channel written by AWAIT_USER and the
inline-gate recorder; a human answer becomes an authoritative goal extension.
Directive ids used to be re-derived positionally at read time, so any history
rewrite renumbered them — loop 9ed4 saw `H1` mean "Cleanse then commit" in
early audit rounds and "No, just verify" in later rounds of the same goal,
and the final verdict acknowledged the wrong directive. Ids are now assigned
at write time, stored on the entry, and backfilled in place for entries
written before the field existed. Trimming keeps a marker entry that carries
the highest assigned number so a retired id is never reused.
"""

from __future__ import annotations

from typing import Any

# Autopilot retry sentinel and the unanswered marker are not real answers.
RETRY_SENTINEL = "(retry)"
NO_ANSWER_SENTINEL = "(no answer)"

# Veritas-failure sentinels written by the auto policy and the inline
# ask_user gate (loop 7e4b class: the long spellings previously lived as
# private copies in three writer files and no filter recognized them).
# Single source — writers and filters import the same constants.
VERITAS_RETRY_SENTINEL = "(no answer available — veritas deferred; try a different action)"
VERITAS_NO_ANSWER_SENTINEL = "(no answer provided for this question)"
BYPASS_SENTINEL = (
    "(bypass mode: unanswered — no human surface is attached; "
    "decide autonomously or switch composer mode)"
)

# Answer values and provenance sources that never count as a real answer —
# structural classification, no content heuristics.
_NON_ANSWER_VALUES = frozenset(
    {RETRY_SENTINEL, NO_ANSWER_SENTINEL, VERITAS_RETRY_SENTINEL, VERITAS_NO_ANSWER_SENTINEL}
)
_NON_ANSWER_SOURCES = frozenset({"retry", "bypass"})

# Marker entry key: holds the highest directive number ever assigned. It is
# inert to Q&A readers and is kept only when trimming would drop that number.
DIRECTIVE_HIGH_WATER_KEY = "directive_high_water"


def is_real_answer(source: str, answer: str) -> bool:
    """Single source for "this history entry's answer is a real answer".

    A `retry` / `bypass` entry is honest about not being an answer by
    provenance; any entry whose answer text is one of the sentinel values
    (both the legacy short spellings and the veritas-failure long ones) is
    not an answer either. Every prior-answer consumer (replay map, eval
    envelope, veritas prior context) must go through this predicate instead
    of hand-spelling a sentinel subset.
    """
    if str(source) in _NON_ANSWER_SOURCES:
        return False
    return bool(answer) and answer not in _NON_ANSWER_VALUES


def is_human_directive_answer(source: str, answer: str) -> bool:
    """Whether a clarification Q&A pair is an authoritative human directive."""
    return source == "human" and is_real_answer(source, answer)


def _stored_directive_ids(history: Any) -> list[str]:
    ids: list[str] = []
    for item in history or []:
        if not isinstance(item, dict):
            continue
        for directive_id in item.get("directive_ids") or []:
            if directive_id:
                ids.append(str(directive_id))
    return ids


def _high_water_no(history: Any) -> int:
    """Highest directive number ever assigned, including trimmed ids."""
    numbers = []
    for directive_id in _stored_directive_ids(history):
        suffix = directive_id[1:] if directive_id.startswith("H") else ""
        if suffix.isdigit():
            numbers.append(int(suffix))
    for item in history or []:
        if isinstance(item, dict) and DIRECTIVE_HIGH_WATER_KEY in item:
            marker = item[DIRECTIVE_HIGH_WATER_KEY]
            if isinstance(marker, int) and not isinstance(marker, bool):
                numbers.append(marker)
    return max(numbers) if numbers else 0


def _next_directive_no(history: Any) -> int:
    """Next free directive number from the stored ids (never reused)."""
    return _high_water_no(history) + 1


def normalize_directive_ids(history: Any) -> None:
    """Backfill stored ids for legacy entries, in place (one-time migration).

    Entries written before `directive_ids` existed get ids derived from the
    pre-fix positional scheme; a trimmed or rewritten history never renumbers
    them again.
    """
    next_no = _next_directive_no(history)
    for item in history or []:
        if not isinstance(item, dict) or "directive_ids" in item:
            continue
        source = str(item.get("source", "unknown"))
        directive_ids: list[str | None] = []
        for answer in item.get("answers") or []:
            if is_human_directive_answer(source, str(answer)):
                directive_ids.append(f"H{next_no}")
                next_no += 1
            else:
                directive_ids.append(None)
        item["directive_ids"] = directive_ids


def append_history_entry(
    history: list[dict[str, Any]],
    *,
    questions: list[Any],
    answers: list[Any],
    source: str,
    confidence: Any,
) -> dict[str, Any]:
    """Append one Q&A entry with stable directive ids on its human answers.

    Mutates and returns nothing else; the caller owns the list (channel or
    in-memory state) and the cap policy.
    """
    normalize_directive_ids(history)
    answer_list = [str(a) for a in answers]
    directive_ids: list[str | None] = []
    next_no = _next_directive_no(history)
    for answer in answer_list:
        if is_human_directive_answer(source, answer):
            directive_ids.append(f"H{next_no}")
            next_no += 1
        else:
            directive_ids.append(None)
    entry = {
        "questions": list(questions),
        "answers": answer_list,
        "source": source,
        "confidence": confidence,
        "directive_ids": directive_ids,
    }
    history.append(entry)
    return entry


def cap_history(history: list[dict[str, Any]], cap: int) -> list[dict[str, Any]]:
    """Trim `history` to `cap` entries without losing the directive high-water mark.

    Directive ids are derived from the highest number seen in history. Dropping
    the entry that holds it would let a later directive reuse a retired id, so
    a marker carrying that number is kept in the surviving window.
    """
    if len(history) <= cap:
        return history
    high_water = _high_water_no(history)
    trimmed = history[-cap:]
    if high_water > _high_water_no(trimmed):
        trimmed = [{DIRECTIVE_HIGH_WATER_KEY: high_water}, *trimmed[:-1]]
    return trimmed


def answer_directive_id(item: Any, index: int) -> str | None:
    """Stored directive id for one answer of an entry, or `None`."""
    if not isinstance(item, dict):
        return None
    ids = item.get("directive_ids")
    if isinstance(ids, list) and 0 <= index < len(ids):
        return ids[index] or None
    return None


def human_directive_ids(history: Any) -> list[str]:
    """All stored human-directive ids in history order (legacy backfilled)."""
    normalize_directive_ids(history)
    ids: list[str] = []
    for item in history or []:
        if not isinstance(item, dict):
            continue
        source = str(item.get("source", "unknown"))
        for i, answer in enumerate(item.get("answers") or []):
            if is_human_directive_answer(source, str(answer)):
                directive_id = answer_directive_id(item, i)
                if directive_id is not None:
                    ids.append(directive_id)
    return ids


def question_text(question: Any) -> str:
    """Render a structured question or plain string as comparable text."""
    if isinstance(question, dict):
        return str(question.get("question") or question.get("header") or "")
    return str(question)


def answered_question_map(history: Any) -> dict[str, str]:
    """Map normalized question text → prior real answer from the history.

    Retry/bypass entries and sentinel answers never count (single source:
    `is_real_answer`); the last recorded answer for a question wins (history
    is append-ordered).
    """
    answered: dict[str, str] = {}
    for item in history or []:
        if not isinstance(item, dict):
            continue
        source = str(item.get("source", "unknown"))
        questions = item.get("questions") or []
        answers = item.get("answers") or []
        for i, q in enumerate(questions):
            answer = str(answers[i]) if i < len(answers) else ""
            if not is_real_answer(source, answer):
                continue
            key = question_text(q).strip().lower()
            if key:
                answered[key] = answer
    return answered


def prior_answers_for_questions(questions: Any, history: Any) -> list[str] | None:
    """Answers for every question from the history, or `None` when unanswered.

    Structured exact-question matching (normalized text, no content
    heuristics): an already-answered question is not re-asked — the prior
    answer is replayed instead (loop 9ed4: the operator answered the same
    cleanse question twice with opposite choices).
    """
    if not questions or not history:
        return None
    answered = answered_question_map(history)
    if not answered:
        return None
    prior: list[str] = []
    for q in questions:
        key = question_text(q).strip().lower()
        if not key or key not in answered:
            return None
        prior.append(answered[key])
    return prior


__all__ = [
    "BYPASS_SENTINEL",
    "NO_ANSWER_SENTINEL",
    "RETRY_SENTINEL",
    "VERITAS_NO_ANSWER_SENTINEL",
    "VERITAS_RETRY_SENTINEL",
    "answer_directive_id",
    "answered_question_map",
    "append_history_entry",
    "cap_history",
    "human_directive_ids",
    "is_human_directive_answer",
    "is_real_answer",
    "normalize_directive_ids",
    "prior_answers_for_questions",
    "question_text",
]
