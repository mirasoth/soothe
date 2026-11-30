"""Runtime context for executor-bound `decompose_task`."""

from __future__ import annotations

import logging
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from typing import Any

from soothe.context.decomposition import DecompositionProposal

logger = logging.getLogger(__name__)

_current_step_id: ContextVar[str | None] = ContextVar("decompose_step_id", default=None)
_current_step_kind: ContextVar[str | None] = ContextVar("decompose_step_kind", default=None)
_wave_seq: ContextVar[int] = ContextVar("decompose_wave_seq", default=0)
_proposal_sink: ContextVar[list[DecompositionProposal] | None] = ContextVar(
    "decompose_proposal_sink", default=None
)
_verdict_sink: ContextVar[list[dict[str, Any]] | None] = ContextVar(
    "coverage_verdict_sink", default=None
)
# IG-LOOP-015: Eval-step user-decision gates (CoverageClarification) queued by
# `coverage_verdict` for reconcile to route straight to `await_clarification`
# instead of materializing an "ask the user" execution step.
_clarification_sink: ContextVar[list[dict[str, Any]] | None] = ContextVar(
    "coverage_clarification_sink", default=None
)


@dataclass
class JevStepState:
    """Per-step finish-vs-split state, shared across LangGraph hops.

    LangGraph runs each node in a copied context, so ContextVar writes in
    one hop never reach the next — a bare ContextVar cache re-evaluates on
    every model call and the tool-call counter resets between the tool
    node and the model node. `bind_decompose_runtime` creates one instance
    per step before the agent runs; every hop mutates this shared object,
    so the verdict cache and re-check milestones accumulate.
    """

    verdict: str | None = None
    evaluated: bool = False
    tool_calls: int = 0
    recent_tools: list[str] = field(default_factory=list)
    rechecks_done: int = 0


_jev_state: ContextVar[JevStepState | None] = ContextVar("decompose_jev_state", default=None)


@dataclass
class DecomposeRuntimeTokens:
    """Tokens to reset after a step thread finishes."""

    step: Token[str | None]
    step_kind: Token[str | None]
    wave: Token[int]
    sink: Token[list[DecompositionProposal] | None]
    jev: Token[JevStepState | None]
    verdict: Token[list[dict[str, Any]] | None] | None = None
    clarification: Token[list[dict[str, Any]] | None] | None = None


def bind_decompose_runtime(
    *,
    step_id: str,
    sink: list[DecompositionProposal],
    wave_seq: int = 0,
    step_kind: str | None = None,
    verdict_sink: list[dict[str, Any]] | None = None,
    clarification_sink: list[dict[str, Any]] | None = None,
    verdict_seed: str | None = None,
) -> DecomposeRuntimeTokens:
    """Bind step id/kind, proposal sink, and optional verdict/clarification sinks.

    `verdict_seed` carries a prior attempt's finish-vs-split verdict into a
    retry: the seeded state counts as evaluated, so the t=0 classifier does
    not re-run on an identical tool trajectory. Re-check milestones still
    clear `evaluated` and re-decide with fresh evidence.
    """
    logger.debug(
        "[decompose] bind runtime step=%s wave=%d sink_id=%d sink_bound=%s verdict_bound=%s clar_bound=%s",
        step_id,
        wave_seq,
        id(sink),
        sink is not None,
        verdict_sink is not None,
        clarification_sink is not None,
    )
    verdict_token: Token[list[dict[str, Any]] | None] | None = None
    if verdict_sink is not None:
        verdict_token = _verdict_sink.set(verdict_sink)
    clarification_token: Token[list[dict[str, Any]] | None] | None = None
    if clarification_sink is not None:
        clarification_token = _clarification_sink.set(clarification_sink)
    return DecomposeRuntimeTokens(
        step=_current_step_id.set(step_id),
        step_kind=_current_step_kind.set(step_kind),
        wave=_wave_seq.set(wave_seq),
        sink=_proposal_sink.set(sink),
        jev=_jev_state.set(JevStepState(verdict=verdict_seed, evaluated=verdict_seed is not None)),
        verdict=verdict_token,
        clarification=clarification_token,
    )


def reset_decompose_runtime(tokens: DecomposeRuntimeTokens) -> None:
    """Restore prior contextvar values."""
    step_id = _current_step_id.get()
    sink = _proposal_sink.get()
    verdict = _verdict_sink.get()
    clarification = _clarification_sink.get()
    queued = len(sink) if sink else 0
    verdict_count = len(verdict) if verdict else 0
    clar_count = len(clarification) if clarification else 0
    logger.debug(
        "[decompose] reset runtime step=%s proposals_queued=%d verdicts_queued=%d clarifications_queued=%d",
        step_id,
        queued,
        verdict_count,
        clar_count,
    )
    _current_step_id.reset(tokens.step)
    _current_step_kind.reset(tokens.step_kind)
    _wave_seq.reset(tokens.wave)
    _proposal_sink.reset(tokens.sink)
    _jev_state.reset(tokens.jev)
    if tokens.verdict is not None:
        _verdict_sink.reset(tokens.verdict)
    if tokens.clarification is not None:
        _clarification_sink.reset(tokens.clarification)


def current_step_id() -> str | None:
    """Return the decompose step id for the current task context, if any."""
    return _current_step_id.get()


def current_jev_state() -> JevStepState | None:
    """Return the runtime-bound finish-vs-split state for the current step, if any."""
    return _jev_state.get()


def current_step_kind() -> str | None:
    """Return the bound step's kind ("action" / "eval"), if any."""
    return _current_step_kind.get()


def current_wave_seq() -> int:
    """Return the current execution wave sequence number."""
    return _wave_seq.get()


def current_proposal_sink() -> list[DecompositionProposal] | None:
    """Return the proposal sink list for the current task context, if any."""
    return _proposal_sink.get()


def current_verdict_sink() -> list[dict[str, Any]] | None:
    """Return the coverage-verdict sink list bound for the current eval step, if any."""
    return _verdict_sink.get()


def current_clarification_sink() -> list[dict[str, Any]] | None:
    """Return the coverage-clarification sink list bound for the current eval step, if any.

    Populated by `coverage_verdict` when an Eval step reports a user-decision
    gate (`CoverageClarification`); drained by reconcile to route straight to
    `await_clarification`.
    """
    return _clarification_sink.get()


def langgraph_configurable() -> dict[str, Any]:
    """Return the LangGraph `configurable` dict for the current task context.

    Shared by the decompose middleware and tool handler to read workspace /
    step-binding keys without duplicating the `get_config` boilerplate.
    Returns `{}` when no LangGraph runtime context is active.
    """
    try:
        from langgraph.config import get_config

        lg_cfg = get_config()
    except Exception:
        return {}
    if not isinstance(lg_cfg, dict):
        return {}
    conf = lg_cfg.get("configurable")
    return conf if isinstance(conf, dict) else {}
