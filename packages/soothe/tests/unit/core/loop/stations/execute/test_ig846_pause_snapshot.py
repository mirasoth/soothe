"""IG-846: pause-segment snapshot semantics — a pause is progress, not failure."""

from __future__ import annotations

from soothe.context.models import StepExecution
from soothe.sloop.engine.execute.step_wave_types import StepExecutionRecord
from soothe.sloop.stations.execute.execute import _pause_snapshot_execution


def _record(**overrides: object) -> StepExecutionRecord:
    fields: dict[str, object] = {
        "step_id": "VKV-01",
        "success": True,
        "outcome": {
            "type": "tool_summary",
            "step_input": "envelope",
            "prior_ai_output": "long tail",
            "tool_preview": "108 tools ran",
        },
        "error": "File not found: crates/gs-app/src/http.rs",
        "error_type": "tool",
        "duration_ms": 683938,
        "thread_id": "t1",
        "tool_call_count": 108,
    }
    fields.update(overrides)
    return StepExecutionRecord(**fields)  # type: ignore[arg-type]


class TestPauseSnapshotExecution:
    def test_snapshot_marks_paused_and_clears_error(self) -> None:
        snapshot = _pause_snapshot_execution(_record())
        assert isinstance(snapshot, StepExecution)
        assert snapshot.paused is True
        # A stale tool error from the interrupted segment must not read as a
        # step failure (loop 7e4b: pause[0] snapshots carried error text).
        assert snapshot.error is None
        assert snapshot.error_type is None
        assert snapshot.duration_ms == 683938
        assert snapshot.tool_call_count == 108

    def test_snapshot_drops_envelope_keys_but_keeps_outcome(self) -> None:
        snapshot = _pause_snapshot_execution(_record())
        assert snapshot.outcome is not None
        assert "step_input" not in snapshot.outcome
        assert "prior_ai_output" not in snapshot.outcome
        assert snapshot.outcome["tool_preview"] == "108 tools ran"

    def test_model_defaults_not_paused(self) -> None:
        execution = StepExecution()
        assert execution.paused is False
        assert execution.pause_interrupt_id is None
