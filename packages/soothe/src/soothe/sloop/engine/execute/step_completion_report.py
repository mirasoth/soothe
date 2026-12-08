"""Single structured step-completion call: TUI line plus detailed ledger report."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field
from soothe_nano.llm import ainvoke_structured_traced

from soothe.sloop.engine.execute.step_wave_types import _CONTENT_CAP

if TYPE_CHECKING:
    from langchain_core.language_models import BaseChatModel

    from soothe.config import SootheConfig

logger = logging.getLogger(__name__)

# A reply this far past the word budget means the model continued the step
# output instead of summarizing; it is discarded, not clipped.
_WORD_BUDGET_TOLERANCE = 3
_OUTCOME_CAP = 4000
_REPORT_DEADLINE_S = 30.0
_DEFAULT_MAX_CHARS = 10000


class StepCompletionOutput(BaseModel):
    """Structured output of the single step-completion fast-model call."""

    summary: str = Field(..., description="One first-person sentence for the TUI cognition card")
    report: str = Field(
        ...,
        description="Detailed account of work, concrete outputs, verification, unresolved items",
    )


def _config_limit(config: Any, name: str, default: int) -> int:
    """Return an integer loop-config limit, or the default when unavailable."""
    value = getattr(getattr(getattr(config, "agent", None), "loop", None), name, None)
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return default


def _clip_report(text: str, limit: int) -> str:
    """Clip at the last whitespace before the character limit."""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    boundary = cut.rfind(" ")
    if boundary > limit // 2:
        cut = cut[:boundary]
    return cut.rstrip() + "…"


async def summarize_step_completion_report(
    *,
    human_content: str,
    ai_content: str,
    outcome_content: str = "",
    fast_model: BaseChatModel,
    soothe_config: SootheConfig | None = None,
    goal_trace: Any | None = None,
    max_words: int | None = None,
    max_chars: int | None = None,
) -> StepCompletionOutput | None:
    """Produce the display line and the detailed report in one LLM call.

    Inputs are clipped before the call. Returns None when the pair is empty,
    the call fails, or the summary is a runaway continuation.
    """
    from soothe.prompts.graph_wrapper import GraphPromptWrapper

    human = (human_content or "").strip()[:_CONTENT_CAP]
    ai = (ai_content or "").strip()[:_CONTENT_CAP]
    if not human and not ai:
        return None
    outcome = (outcome_content or "").strip()[:_OUTCOME_CAP]

    word_limit = max_words or _config_limit(soothe_config, "step_completion_report_max_words", 50)
    char_limit = max_chars or _config_limit(
        soothe_config, "step_completion_report_max_chars", _DEFAULT_MAX_CHARS
    )

    wrapper = GraphPromptWrapper(soothe_config)
    messages = wrapper.build_step_completion_messages(
        human_content=human,
        ai_content=ai,
        outcome_content=outcome,
        max_words=word_limit,
        max_chars=char_limit,
    )

    from soothe.utils.observability.langfuse import (
        step_completion_report_langfuse_run_display_name,
    )

    cfg = getattr(goal_trace, "soothe_config", None) or soothe_config
    tn = (cfg.observability.langfuse.trace_name or "").strip() if cfg is not None else ""

    try:
        data = await ainvoke_structured_traced(
            fast_model,
            messages,
            json_schema=StepCompletionOutput.model_json_schema(),
            schema_name="StepCompletionOutput",
            strict=True,
            soothe_config=soothe_config,
            purpose="step_completion_report",
            component="executor.step_completion_report",
            phase="execute_step",
            run_name=step_completion_report_langfuse_run_display_name(tn or None),
            goal_trace=goal_trace,
            deadline_s=_REPORT_DEADLINE_S,
        )
        output = StepCompletionOutput.model_validate(data)
    except Exception:
        logger.warning("Step completion report LLM call failed", exc_info=True)
        return None

    word_count = len(output.summary.split())
    if word_count > word_limit * _WORD_BUDGET_TOLERANCE:
        logger.warning(
            "Step completion report discarded: %d words exceeds budget %d",
            word_count,
            word_limit * _WORD_BUDGET_TOLERANCE,
        )
        return None

    output.report = _clip_report(output.report.strip(), char_limit)
    return output


__all__ = ["StepCompletionOutput", "summarize_step_completion_report"]
