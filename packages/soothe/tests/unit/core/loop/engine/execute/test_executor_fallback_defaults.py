"""Executor None-config fallback defaults must mirror the config schema.

The executor accessors hard-code fallbacks for the no-config path while
`soothe.config.models` owns the schema defaults for the same fields — two
owners for one value. This test pins them together: a silent drift in either
side turns red here instead of shipping.
"""

from __future__ import annotations

from unittest.mock import MagicMock

from soothe.config.models import StrangeLoopConfig
from soothe.sloop.engine.execute.executor import Executor


def _executor_without_config() -> Executor:
    core = MagicMock()
    core.execution_astream = MagicMock()
    core.can_read_graph_state = False
    return Executor(core)


def _schema_default(field: str) -> object:
    return StrangeLoopConfig.model_fields[field].default


class TestFallbackDefaultsMirrorConfigSchema:
    def test_execute_min_answer_chars(self) -> None:
        ex = _executor_without_config()
        assert ex._execute_min_answer_chars() == _schema_default("execute_min_answer_chars")

    def test_execute_deliverable_assess(self) -> None:
        ex = _executor_without_config()
        assert ex._execute_deliverable_assess_mode() == _schema_default(
            "execute_deliverable_assess"
        )

    def test_token_continuation_enabled(self) -> None:
        ex = _executor_without_config()
        assert ex._token_continuation_enabled() == _schema_default("token_continuation_enabled")

    def test_token_continuation_max(self) -> None:
        ex = _executor_without_config()
        assert ex._token_continuation_max() == _schema_default("token_continuation_max")

    def test_token_continuation_min_delta(self) -> None:
        ex = _executor_without_config()
        assert ex._token_continuation_min_delta() == _schema_default("token_continuation_min_delta")

    def test_todo_continuation_max(self) -> None:
        ex = _executor_without_config()
        assert ex._todo_continuation_max() == _schema_default("todo_continuation_max")
