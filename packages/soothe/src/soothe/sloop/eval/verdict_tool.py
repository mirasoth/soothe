"""Executor-bound `coverage_verdict` tool for Eval steps."""

from __future__ import annotations

import logging
from typing import Any

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

from soothe.context.decomposition import (
    CoverageClarification,
    CoverageVerdict,
    DecompositionProposal,
    ProposedSubtask,
)
from soothe.prompts import COVERAGE_VERDICT_TOOL_DESCRIPTION
from soothe.sloop.decompose.runtime import (
    current_clarification_sink,
    current_proposal_sink,
    current_step_id,
    current_verdict_sink,
    current_wave_seq,
)

logger = logging.getLogger(__name__)


class _CoverageVerdictArgs(BaseModel):
    complete: bool = Field(description="True when the original user goal is fully covered.")
    reasoning: str = Field(default="", description="One-line verdict citing the decisive evidence.")
    acknowledged_human_directives: list[str] = Field(
        default_factory=list,
        description=(
            "IDs (H1, H2, ...) of every human directive listed in the eval envelope that "
            "this verdict accounted for. Required for complete=true when the envelope "
            "lists human directives; a directive whose work is absent from the step "
            "history requires complete=false with remaining_subtasks."
        ),
    )
    remaining_subtasks: list[ProposedSubtask] = Field(
        default_factory=list,
        description=(
            "Continuation steps for the next plan-execute wave when complete is false. "
            "Each must be independently executable and grounded in evidence already gathered. "
            "Do NOT put user-decision gates here — use `pending_clarification` for those."
        ),
    )
    pending_clarification: CoverageClarification | None = Field(
        default=None,
        description=(
            "A user-decision gate blocking the goal (e.g. an unresolved design choice, "
            "approval, or routing decision). Set this instead of a `remaining_subtask` "
            "whose brief would be 'ask the user'. Routed straight to the relay; no "
            "execution step is created."
        ),
    )


def _parse_subtask(item: Any) -> ProposedSubtask:
    if isinstance(item, ProposedSubtask):
        return item
    return ProposedSubtask.model_validate(item)


def _record_verdict(verdict: CoverageVerdict, *, step_id: str) -> str:
    sink = current_verdict_sink()
    if sink is None:
        return (
            "Error: coverage_verdict is only available inside a StrangeLoop Eval step "
            "thread with a verdict sink bound."
        )
    sink.append(verdict.model_dump(mode="python"))

    # IG-784: a user-decision gate routes straight to the clarification
    # relay — never materialized as an execution step (closes the b047
    # search_tools spiral where the agent was handed "present via ask_user").
    if verdict.pending_clarification is not None:
        clar_sink = current_clarification_sink()
        if clar_sink is None:
            return (
                "Error: no clarification sink bound; pending user-decision gate "
                "could not be queued."
            )
        clar_sink.append(verdict.pending_clarification.model_dump(mode="python"))
        logger.info(
            "[coverage_verdict] queued user-decision gate step=%s questions=%d reason=%s",
            step_id,
            len(verdict.pending_clarification.questions),
            verdict.pending_clarification.reason[:120],
        )
        return (
            "Coverage verdict recorded (blocked on user decision): clarification "
            "queued to the relay. This thread should end; do not continue working."
        )

    if not verdict.complete and verdict.remaining_subtasks:
        proposal_sink = current_proposal_sink()
        if proposal_sink is None:
            return "Error: no proposal sink bound; continuation subtasks could not be queued."
        proposal = DecompositionProposal(
            parent_step_id=step_id,
            subtasks=verdict.remaining_subtasks,
            wave_seq=current_wave_seq(),
        )
        proposal_sink.append(proposal)
        logger.info(
            "[coverage_verdict] queued continuation proposal parent=%s subtasks=%d wave=%d",
            step_id,
            len(proposal.subtasks),
            proposal.wave_seq,
        )
        return (
            f"Coverage verdict recorded (complete=false, {len(proposal.subtasks)} "
            "continuation subtask(s) queued). This thread should end; do not continue working."
        )
    state = "complete" if verdict.complete else "incomplete (no subtasks queued)"
    logger.info(
        "[coverage_verdict] recorded verdict step=%s complete=%s", step_id, verdict.complete
    )
    return f"Coverage verdict recorded ({state}). This thread should end; do not continue working."


async def _arun_coverage_verdict(
    complete: bool,
    reasoning: str = "",
    acknowledged_human_directives: list[str] | None = None,
    remaining_subtasks: list[Any] | None = None,
    pending_clarification: CoverageClarification | None = None,
) -> str:
    step_id = current_step_id()
    if not step_id:
        return (
            "Error: coverage_verdict is only available inside a StrangeLoop Eval step "
            "thread with a verdict sink bound."
        )
    parsed = [_parse_subtask(s) for s in (remaining_subtasks or [])]
    verdict = CoverageVerdict(
        complete=complete,
        reasoning=reasoning,
        acknowledged_human_directives=list(acknowledged_human_directives or []),
        remaining_subtasks=parsed,
        pending_clarification=pending_clarification,
    )
    return _record_verdict(verdict, step_id=step_id)


def _run_coverage_verdict(
    complete: bool,
    reasoning: str = "",
    acknowledged_human_directives: list[str] | None = None,
    remaining_subtasks: list[Any] | None = None,
    pending_clarification: CoverageClarification | None = None,
) -> str:
    step_id = current_step_id()
    if not step_id:
        return (
            "Error: coverage_verdict is only available inside a StrangeLoop Eval step "
            "thread with a verdict sink bound."
        )
    parsed = [_parse_subtask(s) for s in (remaining_subtasks or [])]
    verdict = CoverageVerdict(
        complete=complete,
        reasoning=reasoning,
        acknowledged_human_directives=list(acknowledged_human_directives or []),
        remaining_subtasks=parsed,
        pending_clarification=pending_clarification,
    )
    return _record_verdict(verdict, step_id=step_id)


def build_coverage_verdict_tool() -> StructuredTool:
    """Build the loop-scoped `coverage_verdict` tool for Eval steps."""
    return StructuredTool.from_function(
        name="coverage_verdict",
        description=COVERAGE_VERDICT_TOOL_DESCRIPTION,
        func=_run_coverage_verdict,
        coroutine=_arun_coverage_verdict,
        args_schema=_CoverageVerdictArgs,
        infer_schema=False,
    )


__all__ = ["build_coverage_verdict_tool"]
