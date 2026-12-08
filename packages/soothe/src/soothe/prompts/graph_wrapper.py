"""Centralized graph prompt wrapper for synthesis and step-completion injection."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage

if TYPE_CHECKING:
    from soothe.config import SootheConfig
    from soothe.config.models import PlanPromptLedgerConfig
    from soothe.sloop.engine.completion.scenario_classifier import ScenarioClassification
    from soothe.sloop.state.schemas import LoopState

GraphCallKind = Literal["synthesis", "step_completion"]
"""Discriminator for LLM calls assembled by this wrapper."""


@dataclass
class ProjectionResult:
    """Result of centralized ledger projection for one LLM call."""

    messages: list[BaseMessage] = field(default_factory=list)
    mode: str | None = None
    completion_in_ledger: bool = False


class GraphPromptWrapper:
    """Prompt injection and message projection for synthesis / step_completion.

    Assembles `[SystemMessage, projected_ledger, HumanMessage]` (or the
    step-completion triple) so nodes share projection and wiring.

    Usage:

        wrapper = GraphPromptWrapper(config)
        messages = wrapper.build_synthesis_messages(
            state=state,
            classification=classification,
        )
    """

    def __init__(self, config: SootheConfig | None = None) -> None:
        """Initialize wrapper with optional config.

        Args:
            config: Optional Soothe configuration for ledger caps.
                `None` disables all limits.
        """
        self.config = config

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def project_ledger(
        self,
        *,
        kind: GraphCallKind,
        state: LoopState,
        ledger_cfg: PlanPromptLedgerConfig | None = None,
    ) -> ProjectionResult:
        """Project the CE ledger for synthesis (step_completion has no ledger).

        Args:
            kind: Call kind discriminator.
            state: Loop state whose `loop_messages` are projected.
            ledger_cfg: Optional caps; `None` inherits from config.

        Returns:
            `ProjectionResult` with projected messages and completion flag.
        """
        cfg = ledger_cfg
        if cfg is None and self.config is not None:
            cfg = self.config.agent.loop.plan_prompt_ledger

        if kind == "synthesis":
            from soothe.sloop.context_projection import LoopContextProjector, ProjectionSpec

            projector = LoopContextProjector(self.config)
            projected = projector.project(
                state.loop_messages,
                ProjectionSpec(phase="synthesis"),
                plan_cfg=cfg,
            )
            return ProjectionResult(
                messages=list(projected.messages),
                mode=None,
                completion_in_ledger=projected.completion_in_ledger,
            )

        # step_completion uses no projection.
        return ProjectionResult()

    def build_synthesis_messages(
        self,
        *,
        state: LoopState,
        classification: ScenarioClassification,
        user_query: str | None = None,
        max_chars: int = 0,
        ledger_cfg: PlanPromptLedgerConfig | None = None,
        agent_instructions_max_chars: int = 8000,
    ) -> list[BaseMessage]:
        """Assemble messages for goal-completion synthesis.

        Delegates projection to :meth:`project_ledger`.

        Output shape::

            [SystemMessage(synthesis_system)]
              + projected execute ledger
              + HumanMessage(TASK trigger)
        """
        from soothe.prompts.user_message import UserMessageBuilder

        user_goal = self._normalize_user_query(user_query if user_query is not None else state.goal)

        system_text = self._render_synthesis_system_prompt(
            classification,
            user_goal=user_goal,
            workspace=state.workspace,
            agent_instructions_max_chars=agent_instructions_max_chars,
        )

        projection = self.project_ledger(kind="synthesis", state=state, ledger_cfg=ledger_cfg)
        ledger_msgs = list(projection.messages)

        human_text = UserMessageBuilder().build_synthesis_message()

        budget = max_chars
        if budget > 0:
            # Single-pass O(N): precompute fixed costs and per-message lengths,
            # then find the cut index without re-summing on each iteration.
            from soothe.utils.messages import (
                extract_text_from_message_content,
            )

            fixed = len(system_text) + len(human_text)
            msg_lengths = [
                len(extract_text_from_message_content(getattr(m, "content", "")))
                for m in ledger_msgs
            ]
            ledger_total = sum(msg_lengths)
            total = fixed + ledger_total
            if total > budget:
                start = 0
                while start < len(ledger_msgs) and total > budget:
                    total -= msg_lengths[start]
                    start += 1
                ledger_msgs = ledger_msgs[start:]

        out: list[BaseMessage] = [SystemMessage(content=system_text)]
        out.extend(ledger_msgs)
        out.append(HumanMessage(content=human_text))
        return out

    def build_step_completion_messages(
        self,
        *,
        human_content: str,
        ai_content: str,
        outcome_content: str = "",
        max_words: int = 50,
        max_chars: int = 10000,
    ) -> list[BaseMessage]:
        """Assemble messages for the structured step-completion call.

        Output shape::

            [
                SystemMessage(step_completion_system),
                HumanMessage(task + quoted step output + execution outcome),
            ]
        """
        system = self._build_step_completion_system_fragment().format(
            max_words=max_words, max_chars=max_chars
        )
        human = (human_content or "").strip()[:8000]
        ai = (ai_content or "").strip()[:8000]
        outcome = (outcome_content or "").strip()[:8000]
        # Quote the step output inside the user turn: a trailing AIMessage
        # invites the model to continue the step's text instead of summarizing.
        body = (
            f"Execution task:\n{human or '(no step input)'}\n\n"
            f"Assistant output:\n{ai or '(no step output)'}"
        )
        if outcome:
            body += f"\n\nExecution outcome:\n{outcome}"
        return [
            SystemMessage(content=system),
            HumanMessage(content=body),
        ]

    def _build_step_completion_system_fragment(self) -> str:
        """Return the step-completion system-prompt template with limit placeholders."""
        return (
            "You report a completed execute step in two structured fields.\n"
            "summary: exactly one first-person sentence (I/we) of at most {max_words} words "
            "for the user watching progress. Describe what was produced or answered; "
            "never restate completion status. No preamble, quotes, or bullet points.\n"
            "report: a detailed, self-contained account of at most {max_chars} characters. "
            "State the work performed, concrete outputs (paths, identifiers), "
            "verification results, and unresolved items. No next-step recommendations, "
            "no speculation, no restating the task brief."
        )

    def _render_synthesis_system_prompt(
        self,
        classification: ScenarioClassification,
        *,
        user_goal: str,
        workspace: str | None = None,
        agent_instructions_max_chars: int = 8000,
        scratchpad_mode: bool = False,
    ) -> str:
        """Delegate to synthesis_projection.render_synthesis_system_prompt."""
        from soothe.sloop.engine.completion.synthesis_projection import (
            render_synthesis_system_prompt,
        )

        return render_synthesis_system_prompt(
            classification,
            user_goal=user_goal,
            workspace=workspace,
            agent_instructions_max_chars=agent_instructions_max_chars,
            scratchpad_mode=scratchpad_mode,
        )

    def _normalize_user_query(self, goal: str | None) -> str:
        """Normalize stored goal text for the user-facing synthesis request."""
        from soothe.prompts.user_message import _goal_text

        text = _goal_text(goal)
        if text == "No goal specified":
            return "No request specified"
        return text


__all__ = [
    "GraphCallKind",
    "GraphPromptWrapper",
    "ProjectionResult",
]
