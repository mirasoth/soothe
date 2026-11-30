"""Tests for hot/cold checkpoint field split."""

from __future__ import annotations

from datetime import UTC, datetime

from soothe.persistence.checkpoint_split import (
    _PERSIST_STATUS_KEY,
    clear_persist_degraded,
    extract_cold_blob,
    extract_hot_index,
    mark_persist_degraded,
    merge_hot_into_checkpoint,
)
from soothe.sloop.state.checkpoint import StrangeLoopCheckpoint, ThreadHealthMetrics


def _sample_checkpoint() -> StrangeLoopCheckpoint:
    now = datetime.now(UTC)
    return StrangeLoopCheckpoint(
        loop_id="loop-1",
        current_thread_id="loop-1",
        status="running",
        current_goal_index=0,
        total_goals_completed=1,
        goal_history=[],
        execution_checkpoint={"iteration": 2},
        thread_health_metrics=ThreadHealthMetrics(
            thread_id="loop-1",
            last_updated=now,
        ),
        created_at=now,
        updated_at=now,
    )


def test_extract_hot_index_contains_status_fields() -> None:
    cp = _sample_checkpoint()
    hot = extract_hot_index(cp)
    assert hot["status"] == "running"
    assert hot["current_goal_index"] == 0
    assert hot["execution_checkpoint"]["iteration"] == 2


def test_extract_cold_blob_omits_hot_fields() -> None:
    cp = _sample_checkpoint()
    cold = extract_cold_blob(cp)
    assert "status" not in cold
    assert "current_goal_index" not in cold
    assert "loop_id" in cold


def test_extract_cold_blob_reuses_pre_dumped_without_mutation() -> None:
    cp = _sample_checkpoint()
    pre_dumped = cp.model_dump(mode="json")
    pre_dumped_before = dict(pre_dumped)
    cold = extract_cold_blob(cp, pre_dumped=pre_dumped)
    assert "status" not in cold
    assert "loop_id" in cold
    # The caller's payload must be left untouched (no in-place pop).
    assert pre_dumped == pre_dumped_before
    assert cold == extract_cold_blob(cp)


def test_merge_hot_into_checkpoint_overlays_index() -> None:
    base = {"loop_id": "loop-1", "status": "idle", "current_goal_index": -1}
    hot = {"status": "running", "current_goal_index": 2}
    merged = merge_hot_into_checkpoint(base, hot)
    assert merged["status"] == "running"
    assert merged["current_goal_index"] == 2


def test_persist_degraded_markers() -> None:
    cp = _sample_checkpoint()
    assert (cp.execution_checkpoint or {}).get(_PERSIST_STATUS_KEY) != "degraded"
    mark_persist_degraded(cp)
    assert (cp.execution_checkpoint or {}).get(_PERSIST_STATUS_KEY) == "degraded"
    clear_persist_degraded(cp)
    assert (cp.execution_checkpoint or {}).get(_PERSIST_STATUS_KEY) != "degraded"
