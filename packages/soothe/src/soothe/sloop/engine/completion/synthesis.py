"""Synthesis execution logic for comprehensive final report generation."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any

from soothe_nano.observability.langfuse import merge_langfuse_runnable_config

from soothe.config.constants import GOAL_COMPLETION_REPORT_MAX_CHARS
from soothe.sloop.engine.completion.scenario_classifier import (
    ScenarioClassification,
    _extract_execution_summary,
    _heuristic_classify,
)
from soothe.sloop.engine.completion.synthesis_projection import (
    build_synthesis_messages,
    render_synthesis_system_prompt,
)
from soothe.sloop.engine.execute.graph_interrupt import (
    _STREAM_HEARTBEAT_SENTINEL,
    DispatchTimeoutError,
    GraphStreamChunkReader,
)
from soothe.sloop.orchestrator.checkpoint import synthesis_thread_id
from soothe.sloop.state.schemas import LoopState
from soothe.sloop.utils.config_keys import SOOTHE_GOAL_SYNTHESIS_CONFIG_KEY
from soothe.sloop.utils.messages import tag_chunk_for_phase
from soothe.sloop.utils.plan_action_text import resolve_plan_action_text
from soothe.sloop.utils.token_usage import direct_llm_token_call_scope
from soothe.utils.messages import extract_text_from_message_content

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from langchain_core.language_models.chat_models import BaseChatModel
    from soothe_nano.protocols.core_agent import CoreAgentProtocol

    from soothe.config import SootheConfig
    from soothe.sloop.state.schemas import PlanResult

logger = logging.getLogger(__name__)

_DEFAULT_SYNTHESIS_EVIDENCE_MAX = GOAL_COMPLETION_REPORT_MAX_CHARS

# Fresh-stream re-dispatches for a stalled synthesis stream before fallback.
_SYNTHESIS_STALL_RETRY_MAX = 1


class SynthesisGenerator:
    """Generate synthesis reports from execution evidence.

    Heuristic fast-path for obvious scenarios; otherwise single-pass
    scratchpad-mode LLM streaming with timeout-protected fallback.
    """

    def __init__(
        self,
        llm_client: BaseChatModel,
        core_agent: CoreAgentProtocol,
        soothe_config: SootheConfig | None = None,
        *,
        loop_id: str | None = None,
    ) -> None:
        """Initialize synthesis generator with LLM client and CoreAgent.

        Args:
            llm_client: Model for synthesis streaming.
            core_agent: CoreAgent for synthesis execution with streaming.
            soothe_config: Optional daemon config for evidence budgeting.
            loop_id: Optional loop identifier for Langfuse trace correlation.
        """
        self.llm = llm_client
        self.core_agent = core_agent
        self._soothe_config = soothe_config
        self._loop_id = loop_id

    async def generate_synthesis(
        self,
        goal: str,
        state: LoopState,
        *,
        fallback_text: str | None = None,
    ) -> AsyncGenerator:
        """Generate synthesis via LLM streaming.

        Heuristic fast-path for obvious scenarios (single-step, all-failed,
        high-step analysis). When the heuristic is inconclusive, renders the
        system prompt in scratchpad mode so the model self-classifies via
        `<analysis>` tags before writing the report body — collapsing the
        former two-phase classify→generate into a single LLM call.

        The scratchpad stream is wrapped in `asyncio.timeout` bounded by
        `dispatch_idle_seconds` (total-timeout semantics); the standard
        stream is guarded by an idle watchdog bounded by
        `goal_synthesis_idle_seconds` (a pure first-token/inter-chunk
        budget — synthesis runs no tools) with one fresh-stream
        re-dispatch; pinning a non-fast synthesis role without setting
        that field keeps the dispatch deadlock budget instead. Both fall
        back to `generate_user_fallback_summary` on persistent stalls.

        Uses isolated checkpoint thread to prevent replay of parent StrangeLoop
        history.

        Args:
            goal: Goal description.
            state: Loop state with thread context and execution ledger (`loop_messages`).
            fallback_text: Preferred body when the stream stalls (e.g. a
                validation-rejected ledger report); generated stub when None.

        Yields:
            LangGraph `messages`-mode stream tuples tagged with `phase=goal_completion`.
        """
        classification, scratchpad_mode = await self._resolve_classification(goal, state)

        max_total = self._synthesis_max_chars()
        ledger_cfg = None
        agent_instructions_max_chars = 8000
        if self._soothe_config is not None:
            ledger_cfg = self._soothe_config.agent.loop.plan_prompt_ledger
            agent_instructions_max_chars = int(
                self._soothe_config.agent.agent_instructions_max_chars
            )

        if scratchpad_mode:
            messages = self._build_scratchpad_messages(
                goal,
                state,
                classification,
                max_total,
                ledger_cfg,
                agent_instructions_max_chars,
            )
        else:
            messages = build_synthesis_messages(
                state,
                classification,
                user_query=goal,
                max_chars=max_total,
                ledger_cfg=ledger_cfg,
                agent_instructions_max_chars=agent_instructions_max_chars,
            )

        approx_chars = sum(
            len(extract_text_from_message_content(getattr(m, "content", ""))) for m in messages
        )
        execute_ledger_count = max(0, len(messages) - 2)
        logger.info(
            "Synthesis generator: scenario=%s sections=%d scratchpad=%s execute_ledger_msgs=%d prompt_msgs=%d approx_chars=%d",
            classification.scenario,
            len(classification.sections),
            scratchpad_mode,
            execute_ledger_count,
            len(messages),
            approx_chars,
        )

        graph_config = self._build_graph_config(state)

        synthesis_start = time.perf_counter()
        logger.info(
            "Synthesis (generate): starting stream scenario=%s scratchpad=%s approx_chars=%d",
            classification.scenario,
            scratchpad_mode,
            approx_chars,
        )

        if scratchpad_mode:
            timeout_seconds = self._dispatch_idle_seconds()
            try:
                with direct_llm_token_call_scope():
                    if timeout_seconds > 0:
                        async with asyncio.timeout(timeout_seconds):
                            async for chunk in self.llm.astream(messages, config=graph_config):
                                yield tag_chunk_for_phase(
                                    ((), "messages", (chunk, {})),
                                    phase="goal_completion",
                                    thread_id=state.thread_id,
                                    iteration=state.iteration,
                                )
                    else:
                        async for chunk in self.llm.astream(messages, config=graph_config):
                            yield tag_chunk_for_phase(
                                ((), "messages", (chunk, {})),
                                phase="goal_completion",
                                thread_id=state.thread_id,
                                iteration=state.iteration,
                            )
            except TimeoutError:
                logger.warning(
                    "Synthesis scratchpad stream timed out after %.1fs; using fallback summary",
                    timeout_seconds,
                )
                async for chunk in self._yield_fallback_chunk(state, fallback_text):
                    yield chunk
                synthesis_elapsed_ms = int((time.perf_counter() - synthesis_start) * 1000)
                logger.info(
                    "Synthesis (generate): fallback after timeout elapsed_ms=%d",
                    synthesis_elapsed_ms,
                )
                return
        else:
            idle_seconds = self._synthesis_idle_seconds()
            if idle_seconds <= 0:
                with direct_llm_token_call_scope():
                    async for chunk in self.llm.astream(messages, config=graph_config):
                        yield tag_chunk_for_phase(
                            ((), "messages", (chunk, {})),
                            phase="goal_completion",
                            thread_id=state.thread_id,
                            iteration=state.iteration,
                        )
            else:
                async for chunk in self._astream_with_stall_retry(
                    messages,
                    graph_config,
                    state,
                    idle_seconds,
                    fallback_text,
                ):
                    yield chunk

        synthesis_elapsed_ms = int((time.perf_counter() - synthesis_start) * 1000)
        logger.info(
            "Synthesis (generate): completed elapsed_ms=%d",
            synthesis_elapsed_ms,
        )

    async def _resolve_classification(
        self,
        goal: str,
        state: LoopState,
    ) -> tuple[ScenarioClassification, bool]:
        """Run heuristic fast-path, then JEV; return classification and scratchpad flag.

        Returns:
            Tuple of (classification, scratchpad_mode). When the heuristic is
            conclusive, scratchpad_mode is False and the classification drives
            the standard message-build path. When the heuristic returns None,
            the TypeSafe classifier is consulted: a trusted verdict returns a
            non-scratchpad classification; otherwise a minimal fallback
            classification is returned with scratchpad_mode=True so the model
            self-classifies inside ``<analysis>`` tags.
        """
        intent_type = "agentic"
        execution_summary = _extract_execution_summary(state)

        scenario_rules = None
        task_complexity = None
        if self._soothe_config is not None:
            scenario_rules = getattr(
                getattr(getattr(self._soothe_config, "agent", None), "loop", None),
                "rules",
                None,
            )
            if scenario_rules is not None:
                scenario_rules = scenario_rules.scenario

        heuristic = _heuristic_classify(
            goal,
            intent_type,
            execution_summary,
            scenario_rules=scenario_rules,
        )
        if heuristic is not None:
            logger.info(
                "Synthesis heuristic: scenario=%s steps=%d",
                heuristic.scenario,
                execution_summary["total_steps"],
            )
            return heuristic, False

        # Heuristic inconclusive — try TypeSafe before falling back to scratchpad.
        from soothe.sloop.engine.completion.scenario_typesafe import (
            classify_scenario_typesafe,
        )

        typesafe_result = await classify_scenario_typesafe(
            goal=goal,
            intent_type=intent_type,
            task_complexity=task_complexity,
            execution_summary=execution_summary,
            soothe_config=self._soothe_config,
        )
        if typesafe_result is not None:
            logger.info(
                "Synthesis typesafe: scenario=%s steps=%d",
                typesafe_result.scenario,
                execution_summary["total_steps"],
            )
            return typesafe_result, False

        logger.info(
            "Synthesis heuristic inconclusive (steps=%d); using scratchpad mode",
            execution_summary["total_steps"],
        )
        fallback = ScenarioClassification(
            scenario="custom",
            sections=[],
            contextual_focus=[f"Summarize key findings for: {goal[:120]}"],
            evidence_emphasis=(
                "Group evidence by concern or outcome in bullets/tables; "
                "do not replay turns chronologically"
            ),
        )
        return fallback, True

    def _build_scratchpad_messages(
        self,
        goal: str,
        state: LoopState,
        classification: ScenarioClassification,
        max_total: int,
        ledger_cfg: Any,
        agent_instructions_max_chars: int,
    ) -> list:
        """Build messages with scratchpad-mode system prompt for self-classification.

        Renders the system prompt via `render_synthesis_system_prompt` with
        `scratchpad_mode=True`, then delegates to `build_synthesis_messages`
        to attach the projected execute ledger and TASK human trigger.
        """
        from langchain_core.messages import SystemMessage

        from soothe.sloop.engine.completion.synthesis_projection import normalize_user_query

        system_text = render_synthesis_system_prompt(
            classification,
            user_goal=normalize_user_query(goal),
            workspace=state.workspace,
            agent_instructions_max_chars=agent_instructions_max_chars,
            scratchpad_mode=True,
        )

        base_messages = build_synthesis_messages(
            state,
            classification,
            user_query=goal,
            max_chars=max_total,
            ledger_cfg=ledger_cfg,
            agent_instructions_max_chars=agent_instructions_max_chars,
        )
        if base_messages and isinstance(base_messages[0], SystemMessage):
            base_messages[0] = SystemMessage(content=system_text)
        else:
            base_messages.insert(0, SystemMessage(content=system_text))
        return base_messages

    def _build_graph_config(self, state: LoopState) -> dict[str, Any]:
        """Build LangGraph config with isolated checkpoint thread and Langfuse wiring."""
        checkpoint_thread_id = synthesis_thread_id(state.thread_id)
        configurable: dict[str, Any] = {
            "thread_id": checkpoint_thread_id,
            SOOTHE_GOAL_SYNTHESIS_CONFIG_KEY: True,
        }
        if state.workspace:
            configurable["workspace"] = state.workspace
        logger.info(
            "Synthesis isolated checkpoint thread=%s parent_thread=%s",
            checkpoint_thread_id,
            state.thread_id,
        )

        graph_config: dict[str, Any] = {"configurable": configurable}
        parent_runnable_config: dict[str, Any] | None = None
        try:
            from langgraph.config import get_config as _lg_get_config

            parent_runnable_config = _lg_get_config()
        except RuntimeError:
            parent_runnable_config = None

        if self._soothe_config is not None:
            from soothe.utils.observability.langfuse import finalize_langfuse_run_display_name

            tn = (self._soothe_config.observability.langfuse.trace_name or "").strip()
            run_name = finalize_langfuse_run_display_name(tn or None)
            graph_config = merge_langfuse_runnable_config(
                graph_config,
                self._soothe_config,
                session_id=state.thread_id,
                run_name=run_name,
                loop_id=self._loop_id,
                inherit_callbacks_from=parent_runnable_config,
            )

        if parent_runnable_config is not None:
            from langchain_core.runnables.config import merge_configs

            from soothe.sloop.utils.graph_config import strip_parent_checkpoint_coordinates

            graph_config = strip_parent_checkpoint_coordinates(
                merge_configs(parent_runnable_config, graph_config)
            )
        return graph_config

    async def _astream_with_stall_retry(
        self,
        messages: list,
        graph_config: dict[str, Any],
        state: LoopState,
        idle_seconds: float,
        fallback_text: str | None = None,
    ) -> AsyncGenerator:
        """Yield tagged synthesis chunks guarded by the idle watchdog.

        A stall before any text re-dispatches a fresh stream up to
        _SYNTHESIS_STALL_RETRY_MAX times, then yields the fallback summary
        (`fallback_text` when provided); a stall after partial text keeps
        the partial report.
        """
        for attempt in range(_SYNTHESIS_STALL_RETRY_MAX + 1):
            reader = GraphStreamChunkReader(
                # aiter() normalizes mock and generator streams alike; calling
                # __anext__() on a raw MagicMock would loop forever.
                aiter(self.llm.astream(messages, config=graph_config)),
                idle_timeout=idle_seconds,
            )
            emitted_chars = 0
            stalled = False
            with direct_llm_token_call_scope():
                try:
                    while True:
                        try:
                            chunk = await reader.read_next()
                        except StopAsyncIteration:
                            break
                        if chunk is _STREAM_HEARTBEAT_SENTINEL:
                            continue
                        emitted_chars += len(
                            extract_text_from_message_content(getattr(chunk, "content", ""))
                        )
                        yield tag_chunk_for_phase(
                            ((), "messages", (chunk, {})),
                            phase="goal_completion",
                            thread_id=state.thread_id,
                            iteration=state.iteration,
                        )
                except DispatchTimeoutError:
                    stalled = True
                finally:
                    await reader.cancel()
            if not stalled:
                return
            if emitted_chars > 0:
                logger.warning(
                    "Synthesis stream stalled after %d chars; keeping partial report",
                    emitted_chars,
                )
                return
            if attempt < _SYNTHESIS_STALL_RETRY_MAX:
                backoff_seconds = min(5.0, idle_seconds * 0.1)
                logger.warning(
                    "Synthesis stream stalled (attempt %d/%d, idle=%.0fs); retrying in %.1fs",
                    attempt + 1,
                    _SYNTHESIS_STALL_RETRY_MAX + 1,
                    idle_seconds,
                    backoff_seconds,
                )
                await asyncio.sleep(backoff_seconds)
                continue
            logger.warning(
                "Synthesis stream stalled on all %d attempts; using fallback summary",
                _SYNTHESIS_STALL_RETRY_MAX + 1,
            )
            async for chunk in self._yield_fallback_chunk(state, fallback_text):
                yield chunk
            return

    def _dispatch_idle_seconds(self) -> float:
        """Return the total timeout used by the scratchpad stream guard."""
        if self._soothe_config is None:
            return 0.0
        return max(0.0, float(self._soothe_config.agent.loop.dispatch_idle_seconds))

    def _synthesis_idle_seconds(self) -> float:
        """Return the synthesis stream idle budget (0 disables the guard).

        Explicitly configured values always win. Otherwise the fast role uses
        the configured default, while heavier roles keep the deadlock-scale
        budget: those models can legitimately take minutes to emit the first
        token, and abandoning them would replace the report with a stub.
        """
        if self._soothe_config is None:
            return 0.0
        loop_cfg = self._soothe_config.agent.loop
        if "goal_synthesis_idle_seconds" in loop_cfg.model_fields_set:
            return max(0.0, float(loop_cfg.goal_synthesis_idle_seconds))
        if loop_cfg.goal_synthesis_model_role != "fast":
            return self._dispatch_idle_seconds()
        return max(0.0, float(loop_cfg.goal_synthesis_idle_seconds))

    async def _yield_fallback_chunk(
        self,
        state: LoopState,
        fallback_text: str | None = None,
    ) -> AsyncGenerator:
        """Yield a fallback summary as a tagged goal-completion message chunk."""
        from langchain_core.messages import AIMessage

        text = (fallback_text or "").strip()
        if text:
            logger.warning(
                "Synthesis fallback: using provided text (%d chars)",
                len(text),
            )
        else:
            plan_result = state.previous_plan
            text = generate_user_fallback_summary(state, plan_result)
        fallback_msg = AIMessage(content=text)
        yield tag_chunk_for_phase(
            ((), "messages", (fallback_msg, {})),
            phase="goal_completion",
            thread_id=state.thread_id,
            iteration=state.iteration,
        )

    def _synthesis_max_chars(self) -> int:
        """Return max total extracted text for system + evidence payload."""
        max_chars = _DEFAULT_SYNTHESIS_EVIDENCE_MAX
        if self._soothe_config is not None:
            cap = self._soothe_config.agent.loop.report_output.synthesis_max_chars
            if cap > 0:
                max_chars = cap
        return max_chars


def generate_user_fallback_summary(
    state: LoopState,
    plan_result: PlanResult | None,
) -> str:
    """Generate user-friendly fallback summary.

    NEVER leak internal evidence_summary to users.
    Generate user-friendly completion summary instead.

    Args:
        state: Loop state with step_results.
        plan_result: Plan result with full_output or next_action.

    Returns:
        User-friendly summary text.
    """
    # Use planner's full_output if available
    if plan_result is not None and plan_result.full_output:
        final_output = plan_result.full_output
        logger.info("Fallback summary: use full_output chars=%d", len(final_output))
        return final_output

    action_text = resolve_plan_action_text(plan_result)

    # Generate from step results if available
    if state.step_results:
        successful_count = sum(1 for r in state.step_results if r.success)
        total_count = len(state.step_results)
        final_output = (
            f"Completed {successful_count}/{total_count} steps successfully. {action_text}"
        )
        logger.info(
            "Fallback summary: generated from steps success=%d/%d",
            successful_count,
            total_count,
        )
        return final_output

    # No steps executed, use internal action text as summary
    final_output = action_text or "Goal achieved successfully"
    logger.info("Fallback summary: use plan action text chars=%d", len(final_output))
    return final_output
