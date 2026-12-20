"""Shared rail fan-out budget defaults and bounds.

Single source for the scout / slices / engine-parallel / feedback-round
budgets — the defaults and validation ranges previously lived as raw
literals across the `effective_*` helpers, the interpreter bind, catalog
validation, and the WavePlan schema, so raising one bound without the others
made rail YAML that validates reject at WavePlan ingest (or vice versa).

Note: the interpreter's fanout-bind default for `max_slices` (3) is a
deliberately different binding-time default and stays local to `bind_job`.
"""

from __future__ import annotations

from typing import Final

SCOUT_COUNT_DEFAULT: Final = 2
SCOUT_COUNT_MIN: Final = 1
SCOUT_COUNT_MAX: Final = 32

MAX_SLICES_DEFAULT: Final = 32
MAX_SLICES_MIN: Final = 1
MAX_SLICES_MAX: Final = 64

# `max_waves` is the ingest alias for `max_slices`; both the WavePlan schema
# and rail-YAML catalog validation accept this exact range.
MAX_WAVES_MIN: Final = 1
MAX_WAVES_MAX: Final = 32

ENGINE_PARALLEL_DEFAULT: Final = 32

MAX_FEEDBACK_ROUNDS_DEFAULT: Final = 8

__all__ = [
    "ENGINE_PARALLEL_DEFAULT",
    "MAX_FEEDBACK_ROUNDS_DEFAULT",
    "MAX_SLICES_DEFAULT",
    "MAX_SLICES_MAX",
    "MAX_SLICES_MIN",
    "MAX_WAVES_MAX",
    "MAX_WAVES_MIN",
    "SCOUT_COUNT_DEFAULT",
    "SCOUT_COUNT_MAX",
    "SCOUT_COUNT_MIN",
]
