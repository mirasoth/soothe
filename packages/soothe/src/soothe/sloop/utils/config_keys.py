"""Host LangGraph configurable keys for CoreAgent orchestration hooks."""

from __future__ import annotations

from typing import Any

# Set True during goal-completion synthesis so CoreAgent runs read-only.
SOOTHE_GOAL_SYNTHESIS_CONFIG_KEY = "soothe_goal_synthesis"

# Step id owning the current StrangeLoop step THREAD; mirrors the decompose
# runtime contextvar. When set, DecomposeTaskMiddleware injects decompose_task.
SOOTHE_DECOMPOSE_STEP_ID_KEY = "soothe_decompose_step_id"

# Eval step id owning the current coverage-audit thread.
SOOTHE_EVAL_STEP_ID_KEY = "soothe_eval_step_id"

# Interaction mode propagated to CoreAgent step threads ("agent" | "ask" | "plan").
SOOTHE_INTERACTION_MODE_KEY = "soothe_interaction_mode"

# Max children per root-level decompose_task proposal (from DecomposeLoopConfig).
# Propagated so middleware can inject the live limit into the decompose prompt.
SOOTHE_MAX_BRANCH_ROOT_KEY = "soothe_max_branch_root"

# Client-forced task complexity ("minimal" | "simple" | "complex") from
# ``loop_state.routing_classification.task_complexity``. Propagated so the
# decompose middleware can apply a soft parallelization nudge on complex root
# steps (language-independent semantic signal — no keyword matching).
SOOTHE_TASK_COMPLEXITY_KEY = "soothe_task_complexity"

# Whether the owning step is a DAG root (``StepAction.is_dag_root``).
# Propagated so the soft nudge fires only on root steps, never on children
# (prevents recursive fan-out nudging at every decompose layer).
SOOTHE_IS_DAG_ROOT_KEY = "soothe_is_dag_root"

# RFC-634: resolved clarification mode ("auto" | "manual") for the live goal
# run. Read by AutoModeMiddleware to decide interrupt vs inline resolution.
SOOTHE_CLARIFICATION_MODE_KEY = "soothe_clarification_mode"

# RFC-634: whether a human relay is attached to the live goal run. When
# False (autopilot), safety escalations degrade to inline instructive rejects.
SOOTHE_HUMAN_ATTACHED_KEY = "soothe_human_attached"

# IG-816: an armed `AskUserResumeMarker` on a clarification-resume
# invoke. The ask_user gate skips its veritas call while the marker is armed
# (the human answer is already queued as the interrupt's resume value).
SOOTHE_ASK_USER_RESUME_KEY = "soothe_ask_user_resume"

# Per-step LoopStateView written by the executor for the veritas inline
# fast path (ask_user gate / auto-mode middleware). Single source of the
# channel name — previously spelled as a private constant in two middleware
# files plus a raw literal at the executor writer (a rename miss silently
# disabled veritas).
SOOTHE_VERITAS_LOOP_VIEW_KEY = "soothe_veritas_loop_view"

# StrangeLoop loop id for the same veritas fast path.
SOOTHE_VERITAS_LOOP_ID_KEY = "soothe_loop_id"


def read_veritas_loop_view(configurable: Any) -> Any | None:
    """Read the per-step LoopStateView a step thread carries, if any.

    The shared reader for both veritas middlewares (previously a duplicated
    isinstance-check copy in each); returns `None` when the key is absent or
    holds a stale non-view value from a checkpointed older run.
    """
    from soothe.sloop.clarification.protocol import LoopStateView

    view = (configurable or {}).get(SOOTHE_VERITAS_LOOP_VIEW_KEY)
    return view if isinstance(view, LoopStateView) else None


# Step description + user goal text propagated so the DecomposeTaskMiddleware
# can run a TypeSafe (JEV) finish-vs-split decision before injecting the tool.
SOOTHE_STEP_DESCRIPTION_KEY = "soothe_step_description"
SOOTHE_USER_GOAL_KEY = "soothe_user_goal"


def positive_config_int(value: Any, default: int, *, minimum: int = 1) -> int:
    """Coerce a config budget to an int at or above `minimum`.

    MagicMock and other non-ints must not collapse to `1` via `int()`.
    """
    if type(value) is int and value >= minimum:
        return value
    return default


__all__ = [
    "SOOTHE_GOAL_SYNTHESIS_CONFIG_KEY",
    "SOOTHE_DECOMPOSE_STEP_ID_KEY",
    "SOOTHE_EVAL_STEP_ID_KEY",
    "SOOTHE_INTERACTION_MODE_KEY",
    "SOOTHE_MAX_BRANCH_ROOT_KEY",
    "SOOTHE_TASK_COMPLEXITY_KEY",
    "SOOTHE_IS_DAG_ROOT_KEY",
    "SOOTHE_CLARIFICATION_MODE_KEY",
    "SOOTHE_HUMAN_ATTACHED_KEY",
    "SOOTHE_ASK_USER_RESUME_KEY",
    "SOOTHE_USER_GOAL_KEY",
    "SOOTHE_VERITAS_LOOP_ID_KEY",
    "SOOTHE_VERITAS_LOOP_VIEW_KEY",
    "SOOTHE_STEP_DESCRIPTION_KEY",
    "positive_config_int",
    "read_veritas_loop_view",
]
