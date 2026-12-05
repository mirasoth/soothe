"""Strange loop events for agentic execution."""

from __future__ import annotations

from typing import Literal

from soothe_nano.core.events import ProtocolEvent
from soothe_nano.core.verbosity import VerbosityTier

from soothe.events import register_event


class LoopAgentReasonEvent(ProtocolEvent):
    """User-visible cognition progress (assess cards, step completion summaries)."""

    type: Literal["soothe.cognition.strange_loop.reasoned"] = (
        "soothe.cognition.strange_loop.reasoned"
    )
    status: str
    progress: str
    assessment_reasoning: str = ""
    plan_reasoning: str = ""  # step-completion / strategy line; not plan-generate
    plan_action: Literal["keep", "new", ""] = "new"
    iteration: int
    last_agent_message: str = ""
    """Step-completion cards: the step's final assistant text (ledger AI content)."""


register_event(
    LoopAgentReasonEvent,
    verbosity=VerbosityTier.NORMAL,
    summary_template="{assessment_reasoning}",
)
