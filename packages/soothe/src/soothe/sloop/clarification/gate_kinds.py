"""Gate classification for clarifications — the single branch every path shares.

Every clarification resolves through :func:`classify_gate`:

- ``human`` — decisions that require a human by definition. Veritas is never
  consulted; with a human attached the request parks on the interactive relay.
- ``auto_confirm`` — veritas answers, and the answer is *proposed* to the
  attached human through the same interactive park with a confirm window.
- ``auto`` — no human attached; the veritas answer applies immediately.

The middleware fast path, the station policy, both ``clarification_requested``
emitters and the veritas result classification all read this module. Nothing
else derives a mode.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from soothe.sloop.clarification.origins import (
    ORIGIN_COVERAGE_GATE,
    ORIGIN_PLAN_MODE_REVIEW,
    ORIGIN_RAIL_PAUSE,
    ORIGIN_TOOL_APPROVAL,
)
from soothe.sloop.clarification.protocol import ClarificationRequest, DeferKind

if TYPE_CHECKING:
    from soothe.subagents.veritas.schemas import VeritasAnswerSchema

GateKind = Literal["human", "auto_confirm", "auto"]
ClarificationGateMode = Literal["manual", "auto_confirm", "auto"]


@dataclass(frozen=True, slots=True)
class VeritasProposal:
    """A confident veritas answer proposed to the human for confirmation.

    Single contract for the proposal as it hops from the inline gate to the
    station policy to the interactive park — previously four incompatible
    shapes (2-tuple, 3-tuple, 2-tuple + rationale kwarg, four loose kwargs)
    that unpacked/repacked at every hop. `confirm_timeout_s <= 0` means no
    confirm window: the proposal applies without a pause.
    """

    answers: tuple[str, ...]
    confidence: float | None = None
    rationale: str | None = None
    confirm_timeout_s: float = 0.0

    @property
    def has_confirm_window(self) -> bool:
        return self.confirm_timeout_s > 0


HUMAN_GATE_ORIGINS: frozenset[str] = frozenset(
    {ORIGIN_PLAN_MODE_REVIEW, ORIGIN_RAIL_PAUSE, ORIGIN_COVERAGE_GATE}
)
"""Origins that are human gates regardless of who is attached.

`coverage_gate` is the eval's "goal blocked on a user decision" verdict —
a direction choice. `ask_user` questions are not classified by their
options: every `QuestionSpec` carries options, so options cannot separate a
direction choice from a routine clarification.

`tool_approval` is not in the set: with a human attached it is an
`auto_confirm` gate (veritas proposes, the human confirms), and without one
it falls back to `human` because nobody can confirm a proposal.
"""

MODE_MANUAL: ClarificationGateMode = "manual"
MODE_AUTO_CONFIRM: ClarificationGateMode = "auto_confirm"
MODE_AUTO: ClarificationGateMode = "auto"

METADATA_AUTO_ANSWER = "auto_answer"
METADATA_AUTO_CONFIDENCE = "auto_confidence"

_RATIONALE_PREFIX_STRUCTURED = "structured_output_failed"
_RATIONALE_MARKER_QUESTION = "answer_was_question"


def classify_gate(origin: str | None, *, human_attached: bool) -> GateKind:
    """Resolve the gate kind for a clarification origin.

    Args:
        origin: The request's `origin_node`.
        human_attached: Whether an interactive surface is attached.

    Returns:
        `"human"` for the structural human-gate origins, `"auto_confirm"`
        when veritas proposes to an attached human, `"auto"` otherwise.
    """
    if origin in HUMAN_GATE_ORIGINS:
        return "human"
    if origin == ORIGIN_TOOL_APPROVAL and not human_attached:
        # An approval nobody can confirm must not be granted by veritas.
        return "human"
    if human_attached:
        return "auto_confirm"
    return "auto"


def tool_approval_proposal_labels(
    questions: Sequence[Any], answers: tuple[str, ...]
) -> tuple[str, ...] | None:
    """Map veritas approval tokens onto the card's option labels.

    Veritas (and its decision fast path) answer with action tokens
    (``approve`` / ``deny`` / …) while the approval card offers labelled
    options. The proposal sent to a surface must be the label so the card
    can preselect it and the resumed answer compares verbatim. Tokens outside
    the decision vocabulary make the whole proposal invalid — the request
    stays a human gate rather than failing safe to a silent reject.

    Args:
        questions: The request's question specs (dicts with ``options``).
        answers: One veritas answer per question.

    Returns:
        The matching option labels, or `None` when any token is unrecognized
        or has no matching option.
    """
    from soothe.sloop.clarification.approval_options import DECISION_BY_TOKEN, is_remember_answer

    labels: list[str] = []
    for idx, answer in enumerate(answers):
        token = answer.strip().lower()
        decision = DECISION_BY_TOKEN.get(token)
        if decision is None:
            return None
        spec = questions[idx] if idx < len(questions) else None
        options = spec.get("options", []) if isinstance(spec, Mapping) else []
        exact = next(
            (
                str(o.get("label", ""))
                for o in options
                if isinstance(o, Mapping) and str(o.get("label", "")).strip().lower() == token
            ),
            None,
        )
        if exact is not None:
            labels.append(exact)
            continue
        same_decision = next(
            (
                str(o.get("label", ""))
                for o in options
                if isinstance(o, Mapping)
                and DECISION_BY_TOKEN.get(str(o.get("label", "")).strip().lower()) == decision
                and is_remember_answer(str(o.get("label", ""))) == is_remember_answer(token)
            ),
            None,
        )
        if same_decision is None:
            return None
        labels.append(same_decision)
    return tuple(labels)


def human_attached_to(policy: Any) -> bool:
    """True when `policy` can park on an interactive surface."""
    if policy is None:
        return False
    from soothe.sloop.clarification.auto import AutoClarificationPolicy

    # Only the auto policy has a no-human (autopilot) mode; every other
    # policy is interactive by construction.
    if isinstance(policy, AutoClarificationPolicy):
        return policy.interactive_fallback is not None
    return True


def classify_veritas_result(
    result: VeritasAnswerSchema, *, min_confidence: float
) -> DeferKind | None:
    """Resolve a veritas result to a :data:`DeferKind`, or `None` to accept."""
    if result.defer:
        if result.rationale.startswith(_RATIONALE_PREFIX_STRUCTURED):
            return "structured_output_failed"
        if result.rationale == _RATIONALE_MARKER_QUESTION:
            return "answer_was_question"
        return "explicit"
    if result.confidence < min_confidence:
        return "low_confidence"
    return None


def veritas_answers(result: VeritasAnswerSchema) -> tuple[str, ...] | None:
    """Stripped non-empty answers from a veritas result, or `None` if any is blank."""
    answers = tuple(str(a).strip() for a in result.answers)
    if not answers or any(not a for a in answers):
        return None
    return answers


def auto_answer_from_metadata(metadata: Any) -> VeritasProposal | None:
    """Read a veritas proposal persisted on a request's metadata.

    Returns the proposal (answers + confidence — the rationale and confirm
    window are re-derived on the resume turn by the policy), else `None`.
    """
    if not isinstance(metadata, dict):
        return None
    raw = metadata.get(METADATA_AUTO_ANSWER)
    if not isinstance(raw, (list, tuple)) or not raw:
        return None
    answers = tuple(str(a).strip() for a in raw)
    if any(not a for a in answers):
        return None
    confidence = metadata.get(METADATA_AUTO_CONFIDENCE)
    conf: float | None = None
    if isinstance(confidence, (int, float)) and not isinstance(confidence, bool):
        conf = float(confidence)
    return VeritasProposal(answers=answers, confidence=conf)


def attach_auto_answer(
    metadata: dict[str, Any] | None,
    answers: tuple[str, ...],
    confidence: float | None,
) -> dict[str, Any]:
    """Return `metadata` extended with a veritas proposal (checkpoint-safe)."""
    out = dict(metadata or {})
    out[METADATA_AUTO_ANSWER] = list(answers)
    if confidence is not None:
        out[METADATA_AUTO_CONFIDENCE] = float(confidence)
    return out


class AskUserResumeMarker:
    """Arms the ask_user gate to skip veritas on a clarification-resume replay.

    LangGraph re-executes the interrupted node from its start, so the gate's
    ``aafter_model`` hook runs again before ``interrupt()`` returns the queued
    human answer. While the marker is armed the gate skips its veritas call;
    reading it disarms it immediately, so a *new* ask_user issued later in the
    same invoke gets a fresh veritas pass even if the replay resolves inline.
    """

    __slots__ = ("armed",)

    def __init__(self) -> None:
        self.armed = True


def _confirm_timeout_of(policy: Any) -> float:
    raw = getattr(policy, "confirm_timeout_s", None)
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw > 0:
        return float(raw)
    return 0.0


def build_requested_payload(
    policy: Any,
    request: ClarificationRequest | None = None,
    *,
    origin_node: str | None = None,
    questions: Any = (),
    step_id: str = "",
) -> dict[str, Any]:
    """Build the `clarification_requested` payload for a pending request.

    The single source of the `mode` field for both the execute early emit and
    the await_user station emit. `auto_confirm` requests whose proposal is
    already known (middleware path: persisted on the metadata) carry it so a
    surface can start its confirm window immediately. A request veritas has
    not answered yet announces `manual` so the card is mounted before the
    station's own emit can race the park; the policy re-announces it as
    `auto_confirm` (proposal) or `manual` (deferred) once veritas is done.

    Args:
        policy: The active clarification policy.
        request: The pending request, when available.
        origin_node: Origin fallback when `request` is not given.
        questions: Questions fallback when `request` is not given.
        step_id: Step the surface should attach the card to.
    """
    origin = request.origin_node if request is not None else (origin_node or "")
    payload: dict[str, Any] = {
        "questions": list(request.questions) if request is not None else list(questions),
        "origin_node": origin,
        "step_id": step_id,
        "mode": MODE_MANUAL,
    }
    gate = classify_gate(origin, human_attached=human_attached_to(policy))
    if gate == "human":
        return payload
    if gate == "auto":
        payload["mode"] = MODE_AUTO
        return payload

    proposal = auto_answer_from_metadata(request.metadata if request is not None else None)
    if proposal is None:
        return payload
    windowed = VeritasProposal(
        answers=proposal.answers,
        confidence=proposal.confidence,
        rationale=proposal.rationale,
        confirm_timeout_s=_confirm_timeout_of(policy),
    )
    return requested_payload_with_proposal(payload, windowed)


def requested_payload_with_proposal(
    payload: dict[str, Any],
    proposal: VeritasProposal,
) -> dict[str, Any]:
    """Attach an auto-confirm proposal to a `clarification_requested` payload.

    Single construction of the proposal keys (`auto_answer` / `confidence` /
    `confirm_timeout_s`) for both emitters — the station payload builder and
    the interactive re-announce previously spelled them field-by-field. A
    proposal without a confirm window degrades to `mode=auto`.
    """
    if not proposal.has_confirm_window:
        payload["mode"] = MODE_AUTO
        return payload
    payload["mode"] = MODE_AUTO_CONFIRM
    payload[METADATA_AUTO_ANSWER] = list(proposal.answers)
    if proposal.confidence is not None:
        payload["confidence"] = proposal.confidence
    payload["confirm_timeout_s"] = proposal.confirm_timeout_s
    return payload


__all__ = [
    "HUMAN_GATE_ORIGINS",
    "METADATA_AUTO_ANSWER",
    "METADATA_AUTO_CONFIDENCE",
    "MODE_AUTO",
    "MODE_AUTO_CONFIRM",
    "MODE_MANUAL",
    "AskUserResumeMarker",
    "ClarificationGateMode",
    "GateKind",
    "VeritasProposal",
    "attach_auto_answer",
    "auto_answer_from_metadata",
    "build_requested_payload",
    "classify_gate",
    "classify_veritas_result",
    "human_attached_to",
    "requested_payload_with_proposal",
    "veritas_answers",
]
