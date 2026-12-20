"""Single projection / hydration of relay state to the `relay_state` channel.

Owns the projection of both the inbox and the serializable subset of
`LoopPhaseScratch` into one graph channel — the single reentrancy boundary.
Fields that must survive a worker exit are projected before parking; a fresh
worker rehydrates on resume.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from soothe.sloop.clarification.protocol import (
    request_from_state,
    request_to_state,
)
from soothe.sloop.relay.inbox import RelayInbox, RelayInboxEntry
from soothe.sloop.relay.ticket import (
    ticket_from_state,
    ticket_to_state,
)

if TYPE_CHECKING:
    from soothe.sloop.orchestrator.runtime_context import LoopPhaseScratch

logger = logging.getLogger(__name__)


@dataclass
class ScratchProjection:
    """Serializable subset of `LoopPhaseScratch`.

    `iteration_perf_start` (ephemeral timer) and `step_results` (CE-backed)
    are deliberately NOT projected — they do not need to survive a worker exit.
    """

    plan_result: dict[str, Any] | None = None
    decision: dict[str, Any] | None = None
    plan_draft_path: str | None = None
    plan_draft_markdown: str | None = None
    plan_review_comments: str | None = None
    decompose_proposals: list[Any] = field(default_factory=list)
    follow_on: dict[str, Any] | None = None
    plan_rejected: bool = False


def _serialize_model(obj: Any) -> dict[str, Any] | None:
    """Serialize a Pydantic model or dataclass to a JSON-safe dict.

    Returns `None` for falsy values. Falls back to `dict(obj)` for plain
    mappings and `None` for anything else.
    """
    if obj is None:
        return None
    dump = getattr(obj, "model_dump", None)
    if callable(dump):
        return dump(mode="json")  # type: ignore[no-any-return]
    if isinstance(obj, Mapping):
        return dict(obj)
    if hasattr(obj, "__dict__"):
        return {k: v for k, v in vars(obj).items() if not k.startswith("_")}
    return None


def _deserialize_model(d: Any, model_cls: type) -> Any:
    """Reconstruct a Pydantic model or dataclass from a dict.

    Returns `None` when `d` is falsy. Tries `model_cls.model_validate`
    (Pydantic v2), then `model_cls(**d)`, then `None`.
    """
    if not d:
        return None
    validate = getattr(model_cls, "model_validate", None)
    if callable(validate):
        try:
            return validate(d)
        except Exception:
            logger.debug(
                "[channel] model_validate failed for %s", model_cls.__name__, exc_info=True
            )
    if isinstance(d, Mapping):
        try:
            return model_cls(**dict(d))
        except Exception:
            logger.debug("[channel] %s(**d) failed", model_cls.__name__, exc_info=True)
    return None


def _serialize_model_list(items: list[Any]) -> list[Any]:
    """Serialize a list of Pydantic models / dicts / dataclasses to JSON-safe values.

    Each entry is passed through ``_serialize_model``. Pydantic models are
    dumped via ``model_dump(mode="json")`` so the list survives LangGraph's
    JSON checkpointer. Plain dicts pass through unchanged.
    """
    return [_serialize_model(item) for item in items or []]


def project_scratch(scratch: LoopPhaseScratch) -> ScratchProjection:
    """Project the serializable subset of scratch onto a `ScratchProjection`."""
    return ScratchProjection(
        plan_result=_serialize_model(getattr(scratch, "plan_result", None)),
        decision=_serialize_model(getattr(scratch, "decision", None)),
        plan_draft_path=getattr(scratch, "plan_draft_path", None),
        plan_draft_markdown=getattr(scratch, "plan_draft_markdown", None),
        plan_review_comments=getattr(scratch, "plan_review_comments", None),
        decompose_proposals=_serialize_model_list(
            getattr(scratch, "decompose_proposals", []) or []
        ),
        follow_on=_serialize_model(getattr(scratch, "follow_on", None)),
        plan_rejected=bool(getattr(scratch, "plan_rejected", False)),
    )


def _hydrate_model_list(items: list[Any], model_cls: type) -> list[Any]:
    """Reconstruct a list of model objects from serialized dicts.

    The relay channel stores list-of-model fields as JSON-safe dicts (LangGraph's
    checkpointer serializes the whole channel). Downstream consumers read fields
    as attributes, so each dict must be rebuilt into its model type. Items that
    fail validation are dropped (defensive against a partial checkpoint).
    """
    out: list[Any] = []
    for item in items or []:
        if isinstance(item, model_cls):
            out.append(item)
            continue
        if isinstance(item, Mapping):
            rebuilt = _deserialize_model(item, model_cls)
            if rebuilt is not None:
                out.append(rebuilt)
            else:
                logger.warning(
                    "[channel] dropped malformed %s on hydrate: %s",
                    model_cls.__name__,
                    item,
                )
        else:
            # Non-dict, non-model item — keep as-is so callers see the shape.
            out.append(item)
    return out


def hydrate_scratch(scratch: LoopPhaseScratch, projection: ScratchProjection) -> None:
    """Restore serializable fields onto scratch from a projection.

    Idempotent: skips a field when the live scratch already has a non-empty
    value so re-hydration does not clobber fresh state. Three field kinds,
    each with its own non-clobber guard: whole models (None-guard), text
    fields (blank-guard), and the plan-rejected flag.
    """
    from soothe.context.decomposition import DecompositionProposal
    from soothe.sloop.state.schemas import AgentDecision, FollowOn, PlanResult

    for name, model_cls in (
        ("plan_result", PlanResult),
        ("decision", AgentDecision),
        ("follow_on", FollowOn),
    ):
        value = getattr(projection, name)
        if value is not None and getattr(scratch, name, None) is None:
            setattr(scratch, name, _deserialize_model(value, model_cls))

    for name in ("plan_draft_path", "plan_draft_markdown", "plan_review_comments"):
        value = getattr(projection, name)
        if value and not (getattr(scratch, name, None) or "").strip():
            setattr(scratch, name, value)

    if projection.decompose_proposals and not getattr(scratch, "decompose_proposals", None):
        scratch.decompose_proposals = _hydrate_model_list(
            projection.decompose_proposals, DecompositionProposal
        )
    if projection.plan_rejected and not getattr(scratch, "plan_rejected", False):
        scratch.plan_rejected = True


def _fallback_plan_markdown_from_disk(path: str) -> str | None:
    """Read a plan artifact from disk when the projection lacks its markdown body."""
    try:
        from pathlib import Path

        return Path(path).read_text(encoding="utf-8")
    except OSError:
        logger.debug("[channel] could not reload plan artifact %s", path, exc_info=True)
        return None


def project_inbox(inbox: RelayInbox) -> list[dict[str, Any]]:
    """Serialize a `RelayInbox` to a JSON-safe list for channel storage."""
    entries: list[dict[str, Any]] = []
    for entry in inbox:
        entries.append(
            {
                "request": request_to_state(entry.request),
                "resume_ticket": ticket_to_state(entry.resume_ticket),
                "step_id": entry.step_id,
                "goal_id": entry.goal_id,
            }
        )
    return entries


def _parse_inbox_entry(raw: Mapping[str, Any]) -> RelayInboxEntry | None:
    """Parse one projected inbox entry; `None` skips malformed entries."""
    request_state = raw.get("request")
    if not isinstance(request_state, Mapping):
        return None
    try:
        request = request_from_state(request_state)
    except (ValueError, TypeError):
        logger.debug("[channel] skipping malformed inbox entry on hydrate", exc_info=True)
        return None
    ticket = ticket_from_state(raw.get("resume_ticket"))
    if ticket is None:
        return None
    return RelayInboxEntry(
        request=request,
        resume_ticket=ticket,
        step_id=raw.get("step_id"),
        goal_id=raw.get("goal_id"),
    )


def _goal_filtered_raw_entries(
    relay_state: Mapping[str, Any] | None,
    *,
    current_goal_id: str | None = None,
) -> list[Mapping[str, Any]] | None:
    """Raw inbox entries the goal filter keeps, or `None` when malformed.

    Single source for the goal filter. When `current_goal_id` is set,
    entries belonging to a *different* goal are dropped — stale
    clarification interrupts from a cancelled prior goal must not leak into
    the newly submitted goal — including untagged entries that cannot be
    attributed to it (dequeueing one risks resuming the wrong goal).

    Returns `None` when the channel is absent or malformed (the caller falls
    back to a rebuild).
    """
    if not isinstance(relay_state, Mapping):
        return None
    raw_entries = relay_state.get("inbox")
    if not isinstance(raw_entries, list):
        return None
    kept: list[Mapping[str, Any]] = []
    for raw in raw_entries:
        if not isinstance(raw, Mapping):
            continue
        entry_goal_id = raw.get("goal_id")
        if (
            isinstance(current_goal_id, str)
            and current_goal_id
            and entry_goal_id != current_goal_id
        ):
            logger.info(
                "[channel] dropping stale inbox entry on hydrate: "
                "entry_goal=%s current_goal=%s interrupt_id=%s",
                str(entry_goal_id)[:16],
                current_goal_id[:16],
                str((raw.get("request") or {}).get("origin_interrupt_id", ""))[:16]
                if isinstance(raw.get("request"), Mapping)
                else "",
            )
            continue
        kept.append(raw)
    return kept


def hydrate_inbox(
    relay_state: Mapping[str, Any] | None,
    *,
    current_goal_id: str | None = None,
) -> RelayInbox:
    """Rebuild a `RelayInbox` from the `relay_state` channel.

    Returns an empty inbox when the channel is absent or malformed (defensive
    against a partial checkpoint). Entries are appended verbatim via
    `append_hydrated` — the rebuild is faithful to the checkpoint, not a
    new capture (see that method for the duplicate-suppression exception).
    """
    inbox = RelayInbox()
    raw_entries = _goal_filtered_raw_entries(relay_state, current_goal_id=current_goal_id)
    if raw_entries is None:
        return inbox
    for raw in raw_entries:
        entry = _parse_inbox_entry(raw)
        if entry is not None:
            inbox.append_hydrated(entry)
    return inbox


def checkpoint_inbox_iids(
    relay_state: Mapping[str, Any] | None,
    *,
    current_goal_id: str | None = None,
) -> list[str] | None:
    """Interrupt-id sequence `hydrate_inbox` would rebuild (post goal filter).

    Single source for the relay's hydration-idempotency guard: it walks the
    exact same filter + parse as the rebuild, so the guard can never compare
    against a drifted replica of either. `None` when the channel is absent
    or malformed (caller falls back to a rebuild).
    """
    raw_entries = _goal_filtered_raw_entries(relay_state, current_goal_id=current_goal_id)
    if raw_entries is None:
        return None
    iids: list[str] = []
    for raw in raw_entries:
        entry = _parse_inbox_entry(raw)
        if entry is not None:
            iids.append(entry.request.origin_interrupt_id)
    return iids


def build_relay_state_update(
    *,
    inbox: RelayInbox,
    scratch: LoopPhaseScratch | None,
    active_origin: str | None,
    answers: list[dict[str, Any]] | None,
    audit: list[dict[str, Any]] | None,
    goal_id: str | None = None,
) -> dict[str, Any]:
    """Assemble the full `relay_state` dict for a graph channel update.

    Returns `{"relay_state": {...}}` ready to merge into a node's return dict.
    `answers` is a list of `{"interrupt_id": ..., "answer": answer_state}`
    records — one per answered inbox entry (batch resume). `goal_id` tags the
    scratch projection so a later goal never rehydrates another goal's plan.
    """
    state: dict[str, Any] = {
        "inbox": project_inbox(inbox),
        "active_origin": active_origin,
        "answers": list(answers or []),
        "audit": list(audit or []),
    }
    if scratch is not None:
        projection = project_scratch(scratch)
        state["scratch"] = {
            "goal_id": goal_id,
            "plan_result": projection.plan_result,
            "decision": projection.decision,
            "plan_draft_path": projection.plan_draft_path,
            "plan_draft_markdown": projection.plan_draft_markdown,
            "plan_review_comments": projection.plan_review_comments,
            "decompose_proposals": projection.decompose_proposals,
            "follow_on": projection.follow_on,
            "plan_rejected": projection.plan_rejected,
        }
    return {"relay_state": state}


def hydrate_scratch_from_relay_state(
    scratch: LoopPhaseScratch,
    relay_state: Mapping[str, Any] | None,
    *,
    current_goal_id: str | None = None,
) -> None:
    """Restore scratch fields from the `relay_state` channel.

    Reads the `scratch` sub-dict from `relay_state`. Falls back to reading the
    plan artifact from disk when the markdown body is missing. Scratch tagged
    for a different goal is skipped — a checkpoint outlives its goal's plan.
    """
    if not isinstance(relay_state, Mapping):
        return
    scratch_state = relay_state.get("scratch")
    if not isinstance(scratch_state, Mapping):
        return
    projected_goal_id = scratch_state.get("goal_id")
    if (
        isinstance(current_goal_id, str)
        and current_goal_id
        and str(projected_goal_id) != str(current_goal_id)
    ):
        logger.info(
            "[channel] skipping scratch from another goal: projected=%s current=%s",
            str(projected_goal_id)[:16],
            str(current_goal_id)[:16],
        )
        return
    projection = ScratchProjection(
        plan_result=scratch_state.get("plan_result"),
        decision=scratch_state.get("decision"),
        plan_draft_path=scratch_state.get("plan_draft_path"),
        plan_draft_markdown=scratch_state.get("plan_draft_markdown"),
        plan_review_comments=scratch_state.get("plan_review_comments"),
        decompose_proposals=list(scratch_state.get("decompose_proposals") or []),
        follow_on=scratch_state.get("follow_on"),
        plan_rejected=bool(scratch_state.get("plan_rejected", False)),
    )
    hydrate_scratch(scratch, projection)
    path = (getattr(scratch, "plan_draft_path", None) or "").strip()
    if path and not (getattr(scratch, "plan_draft_markdown", None) or "").strip():
        text = _fallback_plan_markdown_from_disk(path)
        if text:
            scratch.plan_draft_markdown = text
            scratch.plan_draft_path = path


def recorded_answers(relay_state: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """Read the recorded answer records from the `relay_state` channel.

    Returns `[{"interrupt_id": ..., "answer": answer_state}]` — one per
    answered inbox entry (batch resume).
    """
    if not isinstance(relay_state, Mapping):
        return []
    answers = relay_state.get("answers")
    if isinstance(answers, list):
        return [a for a in answers if isinstance(a, Mapping)]
    return []


__all__ = [
    "ScratchProjection",
    "build_relay_state_update",
    "checkpoint_inbox_iids",
    "hydrate_inbox",
    "hydrate_scratch",
    "hydrate_scratch_from_relay_state",
    "project_inbox",
    "project_scratch",
    "recorded_answers",
]
