"""Conditional edges for the Loop Graph."""

from __future__ import annotations

import logging
from typing import Any

from langgraph.graph import END

from soothe.sloop.relay.channel import recorded_answers

from .runtime_context import (
    INTERACTION_MODE_ASK,
    INTERACTION_MODE_PLAN,
    READONLY_INTERACTION_MODES,
)
from .stations import (
    AFTER_RECORD_ROUTES,
    AWAIT_USER,
    DELEGATE,
    DISPATCH,
    EXECUTE,
    FINALIZE,
    PLAN_REVIEW,
    RECONCILE,
    RECORD_PROGRESS,
    ROOT_EVAL,
    ROUTE_FATAL,
)

logger = logging.getLogger(__name__)


def _pending_clarification(state: dict[str, Any]) -> bool:
    """True when the relay inbox has a head entry with no answer built yet.

    Reads the `relay_state` channel: inbox non-empty and no recorded answers.
    """
    relay_state = state.get("relay_state")
    if not isinstance(relay_state, dict):
        return False
    inbox = relay_state.get("inbox")
    if not isinstance(inbox, list) or not inbox:
        return False
    return not recorded_answers(relay_state)


def _has_relay_answer(state: dict[str, Any]) -> bool:
    """True when a resume turn populated the relay answer records.

    On a clarification resume, `await_user` flags `resume_turn` so the
    policy consumes the relay inbox head (plus any statically resolved
    same-thread followers) into the `answers` records. This makes
    `_pending_clarification` return False, so callers that need to route to
    the node which *processes* the answers must check this instead.
    """
    relay_state = state.get("relay_state")
    if not isinstance(relay_state, dict):
        return False
    return bool(recorded_answers(relay_state))


def _read_only_mode(state: dict[str, Any]) -> str | None:
    """Return the goal's read-only interaction mode (`plan` / `ask`), if any.

    Reads the `interaction_mode` channel — the goal's authority for the mode
    (RFC-LOOP-031 D1). The mode set is `READONLY_INTERACTION_MODES` — the
    same single source every read-only guard reads.
    """
    mode = state.get("interaction_mode")
    return mode if mode in READONLY_INTERACTION_MODES else None


def route_after_enter(state: dict[str, Any]) -> str:
    """Branch after enter_loop: wired delegate or DISPATCH.

    RFC-LOOP-031 D4: a read-only goal never takes the wired-subagent edge.
    Delegation would skip `root_eval`, so a plan goal could finalize without
    ever reaching `PLAN_REVIEW` and an ask goal without its routing guard.
    """
    if state.get("intent_route") == "wired_subagent" and _read_only_mode(state) is None:
        logger.debug("[routing] route_after_enter → delegate")
        return DELEGATE

    logger.debug("[routing] route_after_enter → dispatch")
    return DISPATCH


def route_after_dispatch(state: dict[str, Any]) -> str:
    """DISPATCH → EXECUTE | ROOT_EVAL | END (budget terminal)."""
    route = state.get("dispatch_route")
    if route == ROOT_EVAL:
        return ROOT_EVAL
    if route == ROUTE_FATAL or state.get("last_outcome") == "fatal":
        return END
    return EXECUTE


def route_after_reconcile(state: dict[str, Any]) -> str:
    """RECONCILE → DISPATCH | ROOT_EVAL."""
    if state.get("reconcile_route") == DISPATCH:
        return DISPATCH
    return ROOT_EVAL


def route_after_root_eval(state: dict[str, Any]) -> str:
    """ROOT_EVAL → FINALIZE | PLAN_REVIEW | DISPATCH.

    Fatal outcomes route to FINALIZE so the goal produces a completion
    report from finished steps instead of silently ending the stream.
    Plan mode takes precedence over a dispatch route: plan review is the
    only gate from a plan-mode goal to mutating execution, so a plan goal
    can never reach DISPATCH through this edge (root_eval currently
    short-circuits to `finalize` for read-only modes, but this ordering
    keeps the invariant true even if that ever changes).
    """
    if state.get("root_eval_route") == ROUTE_FATAL or state.get("last_outcome") == "fatal":
        logger.debug("[routing] route_after_root_eval → finalize (root_eval fatal)")
        return FINALIZE
    read_only = _read_only_mode(state)
    if read_only == INTERACTION_MODE_PLAN:
        logger.debug("[routing] route_after_root_eval → plan_review (plan mode)")
        return PLAN_REVIEW
    if read_only == INTERACTION_MODE_ASK:
        # RFC-LOOP-031 D3: ask is read-only, so it gets the same routing-level
        # guarantee plan has — `root_eval`'s context check is not the only
        # thing standing between an ask goal and mutating execution.
        logger.debug("[routing] route_after_root_eval → finalize (ask mode)")
        return FINALIZE
    if state.get("root_eval_route") == DISPATCH:
        return DISPATCH
    return FINALIZE


def route_after_wired_subagent(state: dict[str, Any]) -> str:
    """Intake-only invoke → finalize or clarification."""
    if state.get("last_outcome") == "fatal":
        logger.debug("[routing] route_after_wired_subagent → END (fatal)")
        return END
    if _pending_clarification(state):
        logger.debug("[routing] route_after_wired_subagent → await_user")
        return AWAIT_USER
    logger.debug("[routing] route_after_wired_subagent → finalize")
    return FINALIZE


def route_after_execute(state: dict[str, Any]) -> str:
    """EXECUTE → RECORD_PROGRESS | AWAIT_USER | FINALIZE.

    Step-level fatals keep the record → reconcile → root_eval recovery flow
    (the station already recorded the failure). A terminal fatal — execute
    could not run at all (no decision on scratch) — sets
    ``execute_route="finalize"`` and terminalizes into FINALIZE directly:
    record_iteration would fatal on the same empty scratch, so flowing
    through record/reconcile only cascades the same error three times.
    """
    if _pending_clarification(state):
        logger.debug("[routing] route_after_execute → await_user")
        return AWAIT_USER
    if state.get("execute_route") == FINALIZE:
        logger.debug("[routing] route_after_execute → finalize (terminal fatal)")
        return FINALIZE
    logger.debug("[routing] route_after_execute → record_progress")
    return RECORD_PROGRESS


def route_after_record_iteration(state: dict[str, Any]) -> str:
    """After record: RECONCILE, or FINALIZE for terminal one-shot fallbacks."""
    after = state.get("after_record_route")
    if after in AFTER_RECORD_ROUTES:
        return FINALIZE
    return RECONCILE


def route_after_plan_review(state: dict[str, Any]) -> str:
    """Plan review → FINALIZE (approve/reject) or AWAIT_USER (pending/refine)."""
    if state.get("plan_approved_follow_on"):
        logger.debug(
            "[routing] route_after_plan_review → finalize (plan approved; exec goal follows)"
        )
        return FINALIZE
    if state.get("plan_rejected_terminal"):
        logger.debug("[routing] route_after_plan_review → finalize (plan rejected)")
        return FINALIZE
    if _pending_clarification(state):
        logger.debug("[routing] route_after_plan_review → await_user")
        return AWAIT_USER
    logger.debug("[routing] route_after_plan_review → END (no pending, no approve)")
    return END


def route_after_clarification(state: dict[str, Any]) -> str:
    """Return to origin station, FINALIZE on plan approve, or END on defer."""
    if state.get("last_outcome") == "deferred":
        return END
    from soothe.sloop.clarification.origins import ORIGIN_PLAN_MODE_REVIEW
    from soothe.sloop.relay.router import resume_node_for_clarification_origin

    origin = _active_origin(state)
    if origin == ORIGIN_PLAN_MODE_REVIEW:
        if state.get("plan_approved_follow_on"):
            logger.debug(
                "[routing] route_after_clarification → finalize (plan approved; exec goal follows)"
            )
            return FINALIZE
        if _pending_clarification(state) or _has_relay_answer(state):
            logger.debug("[routing] route_after_clarification → plan_review (process plan action)")
            return PLAN_REVIEW
        logger.debug("[routing] route_after_clarification → END (no pending, no approve)")
        return END
    resume = resume_node_for_clarification_origin(origin)
    return resume if resume is not None else END


def _active_origin(state: dict[str, Any]) -> str | None:
    """Read the active clarification origin from the `relay_state` channel."""
    relay_state = state.get("relay_state")
    if not isinstance(relay_state, dict):
        return None
    origin = relay_state.get("active_origin")
    if origin:
        return str(origin)
    inbox = relay_state.get("inbox")
    if isinstance(inbox, list) and inbox:
        head = inbox[0]
        if isinstance(head, dict):
            request = head.get("request")
            if isinstance(request, dict):
                return request.get("origin_node")
    return None
