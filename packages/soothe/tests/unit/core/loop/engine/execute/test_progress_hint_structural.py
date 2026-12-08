"""Progress hint is derived from structural counts only (no keyword heuristics)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

import soothe.sloop.engine.execute.executor as executor_module
from soothe.context.engine import ContextEngine
from soothe.context.store_sqlite import SqliteContextPersistence
from soothe.sloop.engine.execute.executor import Executor
from soothe.sloop.state.schemas import ToolCallHead


def _make_ce() -> ContextEngine:
    return ContextEngine(
        persistence=SqliteContextPersistence(loop_id="test", db_path=Path(":memory:"))
    )


def _head(name: str = "read_file") -> ToolCallHead:
    return ToolCallHead(name=name, head="result line")


def _hint(
    *,
    steps_completed: int = 0,
    steps_failed: int = 0,
    tool_calls: list[ToolCallHead] | None = None,
    evidence_excerpts: list[str] | None = None,
) -> str:
    return Executor._derive_progress_hint(
        steps_completed=steps_completed,
        steps_failed=steps_failed,
        tool_calls=tool_calls or [],
        evidence_excerpts=evidence_excerpts or [],
    )


def test_failures_force_low_even_with_rich_progress() -> None:
    assert _hint(steps_failed=1, tool_calls=[_head()], evidence_excerpts=["found it"]) == "low"


def test_no_tools_and_no_excerpts_is_none() -> None:
    assert _hint(steps_completed=2) == "none"


def test_tools_and_excerpts_is_high() -> None:
    assert _hint(tool_calls=[_head()], evidence_excerpts=["found it"]) == "high"


def test_tools_only_is_medium() -> None:
    assert _hint(tool_calls=[_head()]) == "medium"


def test_excerpts_only_is_medium() -> None:
    assert _hint(evidence_excerpts=["found it"]) == "medium"


def test_keyword_heuristic_helpers_are_deleted() -> None:
    """The English-keyword signal matcher and its tables no longer exist."""
    assert not hasattr(executor_module, "_excerpt_has_progress_signal")
    assert not hasattr(executor_module, "_PROGRESS_HINT_KEYWORDS")
    assert not hasattr(executor_module, "_PROGRESS_HINT_GLYPHS")
    assert not hasattr(executor_module, "_STRUCTURED_PROGRESS_KEYS")


@pytest.mark.parametrize(
    "text",
    [
        "progress made",
        "successfully completed the task",
        "| structured output |",
        "进展顺利",
    ],
)
def test_hint_ignores_text_content_of_excerpts(text: str) -> None:
    """Excerpt wording (progress-flavored or not) never changes the level."""
    assert _hint(tool_calls=[_head()], evidence_excerpts=[text]) == "high"
    assert _hint(evidence_excerpts=[text]) == "medium"


def test_hint_is_a_pure_classmethod() -> None:
    """The hint needs no executor state — callable without an instance."""
    ex = Executor(MagicMock(), max_parallel_steps=1, context_engine=_make_ce())
    assert (
        ex._derive_progress_hint(
            steps_completed=0,
            steps_failed=0,
            tool_calls=[],
            evidence_excerpts=[],
        )
        == "none"
    )
