"""LLM step-completion progress line for TUI display (no ledger write)."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from soothe.sloop.engine.execute.step_wave_types import _CONTENT_CAP
from soothe.utils.messages import extract_text_from_message_content

if TYPE_CHECKING:
    from langchain_core.language_models import BaseChatModel

    from soothe.config import SootheConfig

logger = logging.getLogger(__name__)

# A reply this far past the word budget means the model continued the step
# output instead of summarizing; it is discarded, not clipped.
_WORD_BUDGET_TOLERANCE = 3


async def summarize_step_completion_report(
    *,
    human_content: str,
    ai_content: str,
    fast_model: BaseChatModel,
    soothe_config: SootheConfig | None = None,
    goal_trace: Any | None = None,
    max_words: int | None = None,
) -> str | None:
    """Summarize a completed execute step for TUI cognition display.

    Inputs are clipped to `_CONTENT_CAP` before the LLM call. Returns the
    summary text, or None when the input is empty or the call fails.
    """
    from soothe_nano.llm import ainvoke_traced

    from soothe.prompts.graph_wrapper import GraphPromptWrapper

    human = (human_content or "").strip()[:_CONTENT_CAP]
    ai = (ai_content or "").strip()[:_CONTENT_CAP]
    if not human and not ai:
        return None

    word_limit = max_words
    if word_limit is None:
        word_limit = (
            soothe_config.agent.loop.step_completion_report_max_words
            if soothe_config is not None
            else 50
        )

    wrapper = GraphPromptWrapper(soothe_config)
    messages = wrapper.build_step_completion_messages(
        human_content=human,
        ai_content=ai,
        max_words=word_limit,
    )

    from soothe.utils.observability.langfuse import (
        step_completion_report_langfuse_run_display_name,
    )

    cfg = getattr(goal_trace, "soothe_config", None) or soothe_config
    tn = (cfg.observability.langfuse.trace_name or "").strip() if cfg is not None else ""

    try:
        response = await ainvoke_traced(
            fast_model,
            messages,
            soothe_config=soothe_config,
            purpose="step_completion_report",
            component="executor.step_completion_report",
            phase="execute_step",
            run_name=step_completion_report_langfuse_run_display_name(tn or None),
            goal_trace=goal_trace,
        )
        content = getattr(response, "content", response)
        if isinstance(content, list):
            content = extract_text_from_message_content(content).replace("\n", " ")
        raw = str(content or "").strip()
    except Exception:
        logger.warning("Step completion report LLM call failed", exc_info=True)
        return None

    word_count = len(raw.split())
    if raw and word_count > word_limit * _WORD_BUDGET_TOLERANCE:
        logger.warning(
            "Step completion report discarded: %d words exceeds budget %d",
            word_count,
            word_limit * _WORD_BUDGET_TOLERANCE,
        )
        return None

    return raw or None


__all__ = ["summarize_step_completion_report"]
