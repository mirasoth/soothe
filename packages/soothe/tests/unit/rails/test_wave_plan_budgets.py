"""WavePlan ingest and rail-YAML catalog agree on the `max_waves` range."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from soothe.rails.budgets import MAX_WAVES_MAX
from soothe.rails.catalog import RailCatalogError, _normalize_fanout
from soothe.rails.wave_plan import WavePlan, resolve_fanout_slices

_RAIL_PATH = Path("rail.yaml")


def test_wave_plan_accepts_the_catalog_max_waves() -> None:
    assert WavePlan(max_waves=MAX_WAVES_MAX).expansion_budget() == MAX_WAVES_MAX


def test_catalog_and_wave_plan_reject_the_same_out_of_range_value() -> None:
    too_many = MAX_WAVES_MAX + 1

    with pytest.raises(RailCatalogError):
        _normalize_fanout({"max_waves": too_many}, path=_RAIL_PATH)
    with pytest.raises(ValidationError):
        WavePlan(max_waves=too_many)


def test_catalog_accepts_the_value_wave_plan_accepts() -> None:
    out = _normalize_fanout({"max_waves": MAX_WAVES_MAX}, path=_RAIL_PATH)

    assert out["max_slices"] == MAX_WAVES_MAX


def test_resolve_fanout_slices_reports_missing_plan() -> None:
    resolution = resolve_fanout_slices(wave_slices=None, decompose_plan=None, max_slices=4)

    assert resolution.source == "missing_plan"
    assert resolution.slices == []
    assert resolution.detail


def test_resolve_fanout_slices_clamps_to_the_budget() -> None:
    resolution = resolve_fanout_slices(
        wave_slices=["a", "b", "c"], decompose_plan=None, max_slices=2
    )

    assert resolution.source == "wave_slices"
    assert resolution.slices == ["a", "b"]
    assert resolution.clamped_from == 3
