"""Shared compact outcome evidence rendering for coverage-audit paths.

Every coverage consumer (Eval envelope, close assessment segment previews,
Eval-required decision table) renders one step's outcome through these helpers
so they agree on what the evidence is:

- the step's **final answer** (``output_summary["last"]`` / recorded
  ``final_answer``) rather than the head of the accumulated stream buffer;
- the **last non-bookkeeping action tool** rather than a trailing
  ``write_todos``;
- **landed evidence** derived structurally from tool outcome metadata
  (successful ``file_write`` entities, ``code_exec`` exit code).

All classification here is structural (tool registry names / outcome types
from tool metadata), never text-content heuristics.
"""

from __future__ import annotations

import json
from typing import Any

# Tool registry names that only record intent/bookkeeping and must not be
# surfaced as a step's last meaningful action (same set as the identical-repeat
# exempt tools). Structural allowlist, not content sniffing.
BOOKKEEPING_TOOL_NAMES = frozenset({"write_todos"})

# Bound recorded final-answer text on the persisted outcome.
FINAL_ANSWER_CAP = 2000

# Bound the outcome preview rendered per step row (IG-843): the full outcome
# (step envelope, prior-AI tails, metrics) rides the ledger; audit prompts
# need only the structured tail.
STEP_OUTCOME_PREVIEW_CAP = 240

# Marker for a close report whose structured assessment could not run.
# Shared so every audit prompt spells the untrusted marker identically.
UNTRUSTED_ASSESSMENT_NOTE = "[UNTRUSTED: assessment unavailable]"

_FILES_CAP = 5


def outcome_final_answer_text(outcome: Any) -> str:
    """Return the step's final answer text from an outcome dict.

    Preference order: recorded ``final_answer`` (resolved assistant text),
    then ``output_summary["last"]`` (tail of the stream), then
    ``output_summary["first"]`` (single-chunk short outputs / legacy records).
    """
    if not isinstance(outcome, dict):
        return ""
    final = outcome.get("final_answer")
    if isinstance(final, str) and final.strip():
        return final
    summary = outcome.get("output_summary")
    if isinstance(summary, dict):
        for key in ("last", "first"):
            value = summary.get(key)
            if isinstance(value, str) and value.strip():
                return value
        return ""
    if summary is not None:
        return str(summary)
    return ""


def outcome_action_tool_name(outcome: Any) -> str | None:
    """Return the last meaningful (non-bookkeeping) tool name, if any."""
    if not isinstance(outcome, dict):
        return None
    action = outcome.get("last_action_tool")
    if isinstance(action, dict):
        name = action.get("tool_name")
        if isinstance(name, str) and name and name not in BOOKKEEPING_TOOL_NAMES:
            return name
    for key in ("tool_name", "type"):
        name = outcome.get(key)
        if isinstance(name, str) and name and name not in BOOKKEEPING_TOOL_NAMES:
            return name
    return None


def _derive_landed_evidence(meta: Any) -> dict[str, Any]:
    """Derive landed evidence from one tool outcome's metadata dict."""
    if not isinstance(meta, dict):
        return {}
    outcome_type = meta.get("type")
    indicators = meta.get("success_indicators")
    if not isinstance(indicators, dict):
        indicators = {}
    has_error = bool(meta.get("has_error"))
    if outcome_type == "file_write" and not has_error:
        entities = [str(e) for e in (meta.get("entities") or []) if e][:_FILES_CAP]
        written = bool(indicators.get("written"))
        try:
            written_files = int(indicators.get("files_written") or 0)
        except (TypeError, ValueError):
            written_files = 0
        file_writes = max(1, written_files) if (written or written_files or entities) else 0
        if entities or file_writes:
            return {
                "file_writes": file_writes,
                "files_changed": entities,
                "verification": None,
            }
    elif outcome_type == "code_exec":
        return {
            "file_writes": 0,
            "files_changed": [],
            "verification": {
                "tool_name": str(meta.get("tool_name") or ""),
                "exit_code": indicators.get("exit_code"),
                "has_error": has_error or bool(indicators.get("has_error")),
            },
        }
    return {}


def outcome_landed_evidence(outcome: Any) -> dict[str, Any]:
    """Return structural landed evidence for one step outcome.

    Shape: ``{"file_writes": int, "files_changed": [str], "verification":
    {"tool_name": str, "exit_code": int | None, "has_error": bool} | None}``.
    Empty dict when no structural evidence exists. When the aggregated
    ``landed_evidence`` field is absent, derives from the last action tool the
    executor recorded on the outcome.
    """
    if not isinstance(outcome, dict):
        return {}
    raw = outcome.get("landed_evidence")
    file_writes = 0
    files: list[str] = []
    verification: dict[str, Any] | None = None
    if isinstance(raw, dict):
        try:
            file_writes = int(raw.get("file_writes") or 0)
        except (TypeError, ValueError):
            file_writes = 0
        raw_files = raw.get("files_changed") or []
        if isinstance(raw_files, list):
            files = [str(item) for item in raw_files if item][:_FILES_CAP]
        raw_verification = raw.get("verification")
        if isinstance(raw_verification, dict):
            verification = {
                "tool_name": str(raw_verification.get("tool_name") or ""),
                "exit_code": raw_verification.get("exit_code"),
                "has_error": bool(raw_verification.get("has_error")),
            }
    if not files and not file_writes and verification is None:
        derived: dict[str, Any] = {}
        action = outcome.get("last_action_tool")
        if isinstance(action, dict):
            derived = _derive_landed_evidence(action)
        files = derived.get("files_changed") or []
        file_writes = int(derived.get("file_writes") or 0)
        verification = derived.get("verification")
    if not files and not file_writes and verification is None:
        return {}
    return {
        "file_writes": file_writes,
        "files_changed": files,
        "verification": verification,
    }


def render_outcome_parts(
    outcome: Any,
    *,
    preview_cap: int,
    include_error: bool = False,
) -> list[str]:
    """Render bounded ``key=value`` evidence parts for one outcome.

    Args:
        outcome: Persisted step outcome dict (or ``None``).
        preview_cap: Max characters rendered for the output preview.
        include_error: Include the step error / tool error preview.

    Returns:
        Ordered list of ``key=value`` strings.
    """
    if not isinstance(outcome, dict):
        return ["last_tool=unknown"]
    parts: list[str] = []
    tool = outcome_action_tool_name(outcome) or "unknown"
    parts.append(f"last_tool={tool}")
    tools_completed = outcome.get("tools_completed")
    if isinstance(tools_completed, int):
        parts.append(f"tools_completed={tools_completed}")
    text = outcome_final_answer_text(outcome)
    if text:
        joined = " ".join(text.split())
        if joined:
            parts.append(f"output_preview={joined[:preview_cap]!r}")
    landed = outcome_landed_evidence(outcome)
    if landed:
        verification = landed.get("verification")
        if isinstance(verification, dict):
            parts.append("verification=" + json.dumps(verification, sort_keys=True, default=str))
        files = landed.get("files_changed") or []
        if files:
            parts.append(f"files_changed={files!r}")
        elif landed.get("file_writes"):
            parts.append(f"file_writes={int(landed['file_writes'])}")
    action = outcome.get("last_action_tool")
    if isinstance(action, dict):
        action_summary: dict[str, Any] = {
            "tool_name": action.get("tool_name"),
            "type": action.get("type"),
            "has_error": bool(action.get("has_error")),
        }
        indicators = action.get("success_indicators")
        if isinstance(indicators, dict) and indicators:
            action_summary["success_indicators"] = indicators
        parts.append(
            "last_action_result=" + json.dumps(action_summary, sort_keys=True, default=str)
        )
    if include_error:
        error = outcome.get("error") or outcome.get("error_preview")
        if error:
            parts.append(f"error={str(error)[:200]!r}")
    return parts


def render_step_row(node: Any, *, untrusted_note: str = UNTRUSTED_ASSESSMENT_NOTE) -> str:
    """Render one step's compact audit row: header, expected, close, outcome.

    The row core shared by the Eval envelope and the Eval-required decision
    table so both prompts agree on what step evidence is. Callers append
    their own derived/lineage sections.
    """
    close = node.close_report.model_dump() if node.close_report is not None else None
    close_text = f"close_report={close or '(none)'}"
    if (
        node.close_report is not None
        and getattr(node.close_report, "assessment_unavailable", False)
    ):
        close_text += f" {untrusted_note}"
    outcome = node.execution.outcome if node.execution is not None else None
    if isinstance(outcome, dict):
        outcome_text = (
            "{"
            + ", ".join(
                render_outcome_parts(
                    outcome,
                    preview_cap=STEP_OUTCOME_PREVIEW_CAP,
                    include_error=True,
                )
            )
            + "}"
        )
    else:
        outcome_text = "(none)"
    return (
        f"- {node.id} kind={node.kind} status={node.status}: {node.description}\n"
        f"  expected={node.expected_output or '(unspecified)'}\n"
        f"  {close_text}\n"
        f"  outcome={outcome_text}"
    )


def landed_evidence_summary(outcome: Any) -> bool:
    """True when the outcome carries landed evidence (files changed or exec)."""
    return bool(outcome_landed_evidence(outcome))


__all__ = [
    "BOOKKEEPING_TOOL_NAMES",
    "FINAL_ANSWER_CAP",
    "STEP_OUTCOME_PREVIEW_CAP",
    "UNTRUSTED_ASSESSMENT_NOTE",
    "landed_evidence_summary",
    "outcome_action_tool_name",
    "outcome_final_answer_text",
    "outcome_landed_evidence",
    "render_outcome_parts",
    "render_step_row",
]
