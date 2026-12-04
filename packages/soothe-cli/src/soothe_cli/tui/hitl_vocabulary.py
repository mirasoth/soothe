"""Single CLI-side vocabulary for human-interaction (HITL) origins and decisions.

The CLI cannot import the host's ``approval_options`` / ``origins`` modules
(the dependency DAG forbids ``soothe_cli`` → ``soothe``), so the wire strings
are mirrored here as the one local source of truth. Every TUI surface that
renders or decodes a human decision reads from this module; the client-axis
copy is kept aligned with the host by ``test_hitl_vocabulary_contract.py``.
"""

from __future__ import annotations

# Wire origin constants (mirror host ``sloop/clarification/origins.py``).
ORIGIN_PLAN_MODE_REVIEW: str = "plan_mode_review"
ORIGIN_TOOL_APPROVAL: str = "tool_approval"

HITL_ORIGINS: frozenset[str] = frozenset({ORIGIN_PLAN_MODE_REVIEW, ORIGIN_TOOL_APPROVAL})

# Decision labels (mirror host ``approval_options.py`` / ``plan_mode_review.py``).
APPROVE_LABEL: str = "Approve"
APPROVE_REMEMBER_LABEL: str = "Approve & remember"
REJECT_LABEL: str = "Reject"
REFINE_LABEL: str = "Refine"

# Plan-review cards offer Approve / Reject / Refine.
PLAN_REVIEW_ACTIONS: frozenset[str] = frozenset({APPROVE_LABEL, REJECT_LABEL, REFINE_LABEL})

# Tool-approval cards offer the shared decision vocabulary only. The host
# ``decision_options()`` never emits a refine/edit option, so no edit token
# belongs here (Rule 19: dead branch for a producer that does not exist).
TOOL_APPROVAL_ACTIONS: frozenset[str] = frozenset(
    {APPROVE_LABEL, APPROVE_REMEMBER_LABEL, REJECT_LABEL}
)

# Every action token a HITL card can emit; used to distinguish a refinement
# text slot from a second decision in multi-tool batches.
ALL_DECISION_ACTIONS: frozenset[str] = PLAN_REVIEW_ACTIONS | TOOL_APPROVAL_ACTIONS

# Stable ``<prefix>:`` headers for clarification wire content.
PLAN_REVIEW_PREFIX: str = "Plan review"
TOOL_APPROVAL_PREFIX: str = "Tool approval"

__all__ = [
    "ALL_DECISION_ACTIONS",
    "APPROVE_LABEL",
    "APPROVE_REMEMBER_LABEL",
    "HITL_ORIGINS",
    "ORIGIN_PLAN_MODE_REVIEW",
    "ORIGIN_TOOL_APPROVAL",
    "PLAN_REVIEW_ACTIONS",
    "PLAN_REVIEW_PREFIX",
    "REFINE_LABEL",
    "REJECT_LABEL",
    "TOOL_APPROVAL_ACTIONS",
    "TOOL_APPROVAL_PREFIX",
]
