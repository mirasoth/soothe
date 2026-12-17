"""Global constants for Soothe configuration."""

import re

# Re-export facade — canonical source: soothe_nano.config.constants
from soothe_nano.config.constants import (  # noqa: F401
    DEFAULT_CODE_EXEC_MAX_OUTPUT_CHARS,
    DEFAULT_EXECUTE_TIMEOUT,
    DEFAULT_IDENTICAL_TOOL_CALL_THRESHOLD,
    DEFAULT_TASK_TIMEOUT_SECONDS,
    DEFAULT_TOOL_OUTPUT_CHARS,
    MAX_EXECUTE_TIMEOUT,
    clamp_execute_timeout,
)

# ============================================================================
# Agent Loop Iteration Limits
# ============================================================================

# Default maximum iterations for agent loop execution (RFC-201)
# Higher values allow more complex multi-step reasoning and execution
DEFAULT_MAX_ITERATIONS = 99

# Per execute-step cap on root-graph tool results consumed from the Act stream.
# Fallback for steps whose task complexity is unknown; steps with a known
# complexity take their cap from DEFAULT_TOOL_CALL_BUDGET_BY_COMPLEXITY instead.
DEFAULT_MAX_TOOL_CALLS_PER_STEP = 500

# Per-complexity caps on tool results per execute step. Tiers scale with the
# expected work: minimal steps need few lookups, complex steps may legitimately
# run long tool chains, so the complex tier keeps the flat 500 cap that
# DEFAULT_MAX_TOOL_CALLS_PER_STEP grants to unknown-complexity steps.
DEFAULT_TOOL_CALL_BUDGET_BY_COMPLEXITY: dict[str, int] = {
    "minimal": 100,
    "simple": 300,
    "complex": 500,
}

# Max dispatches one step may receive within a goal run before the re-dispatch
# breaker trips. Counts every dispatch, including successful ones the DAG never
# consumed, so a livelock cannot hide behind repeated cheap successes.
DEFAULT_MAX_REDISPATCH_PER_STEP = 3

# Scope of the per-step tool-call budget: "per_goal" spends it across every
# dispatch of a step in a goal run; "per_dispatch" re-grants the full cap to
# each dispatch.
DEFAULT_TOOL_BUDGET_SCOPE = "per_goal"
TOOL_BUDGET_SCOPES = ("per_goal", "per_dispatch")

# Soft lookup guidance per execute step: a convergence hint when read-only
# lookup calls cross each multiple of the threshold, and a batching hint after
# this many consecutive single-lookup model waves with the same tool.
DEFAULT_LOOKUP_CONVERGENCE_THRESHOLD = 15
DEFAULT_LOOKUP_SERIAL_WAVE_STREAK = 3

# Max resolved clarifications retained per goal run. Older entries are evicted
# FIFO; a larger cap preserves human directives across longer clarification runs.
DEFAULT_CLARIFICATION_HISTORY_CAP = 100

# StrangeLoop visits ~10 graph nodes per iteration; clarification rounds and
# plan reviews add cycles that don't increment the iteration counter, so the
# recursion limit must scale with max_iterations and stay above LangGraph's
# default (10007) to survive merge_configs.
_STRANGE_LOOP_RECURSION_MULTIPLIER = 20
_STRANGE_LOOP_RECURSION_BASE = 500


def strange_loop_recursion_limit(max_iterations: int) -> int:
    """LangGraph recursion_limit for a StrangeLoop graph invoke.

    Scales with `max_iterations`; always exceeds LangGraph's default (10007)
    so `merge_configs` cannot clamp it back down.
    """
    return max(
        _STRANGE_LOOP_RECURSION_BASE + max(1, max_iterations) * _STRANGE_LOOP_RECURSION_MULTIPLIER,
        10_008,  # must exceed DEFAULT_RECURSION_LIMIT (10007) to survive merge
    )


# ============================================================================
# Prompt / Render Character-Cap Registry
# ============================================================================
#
# Every *_CHARS / *_MAX_CHARS sentinel that bounds text fed to an LLM prompt
# or rendered TUI surface lives here so operators and reviewers can audit
# truncation budgets in one place.

# ── Selector rails field caps ───────────────────────────────────────────────

DEFAULT_MAX_FIELD_CHARS: int = 2000
DEFAULT_MAX_DESCRIPTION_CHARS: int = 2000

# ── Phase / evidence summary ────────────────────────────────────────────────

_EVIDENCE_SUMMARY_MAX_CHARS: int = 2000

# ── Continuation & predecessor context ──────────────────────────────────────

CONTINUATION_ASSESS_REASONING_MAX_CHARS: int = 240
PRIOR_STEP_EVIDENCE_MAX_CHARS: int = 4000
PRIOR_STEPS_SUMMARY_OUTCOME_PREVIEW_CHARS: int = 160

# ── Pass-2 intention classifier ─────────────────────────────────────────────

_PASS2_PRIOR_MAX_CHARS: int = 2400
_PASS2_REASONING_MAX_CHARS: int = 200

# ── Planner assembly ────────────────────────────────────────────────────────

GOAL_PREVIEW_MAX_CHARS: int = 120

# ── Goal completion report projection ───────────────────────────────────────
# Bounds the prior-goal completion report (synthesis output) when projected
# forward into intake classify, plan, execute, and synthesis prompts. 100k
# accommodates the full ~60k reports seen in practice with headroom. When a
# report exceeds the char cap, it is truncated head+tail (40% beginning +
# 60% tail) rather than front-only, so conclusions/recommendations survive.
GOAL_COMPLETION_REPORT_MAX_CHARS: int = 100_000
GOAL_COMPLETION_REPORT_MAX_MESSAGES: int = 500
GOAL_COMPLETION_REPORT_MAX_PER_MESSAGE_CHARS: int = 100_000

# ============================================================================
# Security
# ============================================================================

# ── HITL run_command interrupt ──────────────────────────────────────────────

# Overlaps with the nano security evaluator's banned patterns and the deny
# rules in ToolApprovalConfig — checked here so the interrupt fires *before*
# execution.
DANGEROUS_COMMAND_RE: re.Pattern[str] = re.compile(
    r"|".join(
        [
            r"\bsudo\b",
            r"\bsu\b\s",
            r"\bdoas\b",
            r"\brm\s+-rf?\b",
            r"\bmkfs\b",
            r"\bdd\s+if=",
            r"\bdd\s+of=/dev/",
            r"\bshred\b",
            r"\bchmod\s+-?R\b",
            r"\bchown\s+-?R\b",
            r"\bchgrp\s+-?R\b",
            r"\bchmod\s+\d{3,4}\b.*\s+/",  # chmod against root paths
            r"\b(apt|apt-get|brew|pip)\b.*\b(install|uninstall|remove)\b",
            r"\bnpm\s+install\s+-g\b",
            r"\b(fdisk|diskutil)\b",
            r"\b(shutdown|reboot|halt)\b",
            r"\bgit\s+push\s+(-f|--force)\b",
            r"\b(curl|wget)\b.*\|\s*(sh|bash)",
            r">\s*/(etc|bin|sbin|usr|System|Library)(/|$)",
        ]
    ),
    re.IGNORECASE,
)
