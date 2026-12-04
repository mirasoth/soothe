# IG-820: Extract `execute_task_textual` custom-event dispatch

**Scope**: `packages/soothe-cli/` (`tui/textual_adapter.py`, `runtime/turn/events.py`, `tests/unit/tui/`)

## Problem

`execute_task_textual` was a single 1968-line function whose `custom` stream
branch held 21 hard-coded `if event_type ==` / `if event_type in (...)` branches
interleaved in one `if/elif` chain. All branches closed over the same local
variables (`clarification_pending`, `goal_completed_logged`,
`goal_loop_start_monotonic`, `summarization_in_progress`, per-namespace text
buffers, router, coalescer). Adding a new wire event meant editing the whole
function and re-understanding every local; there was no handler registry and no
way to unit-test a single branch in isolation. A code review of the HITL change
set (`WNE-02`) returned verdict `Decompose`.

## Solution

Minimal-slice decomposition: move the 21 custom-event branches into a new
`runtime/turn/events.py` module with an explicit `TurnEventContext` and a
`dict[event_type, handler]` registry. `execute_task_textual` keeps the stream
lifecycle and turn state machine; its `custom` branch now builds a context,
calls `dispatch_custom_event`, and syncs the four mutable flags back. No wire
fields, event ordering, or behavior change — bodies are transcribed verbatim.

This is deliberately a *slice*, not a rewrite: helpers stay on
`textual_adapter` and are reached through `ctx.helpers` (the module object,
passed in by the caller) to avoid an import cycle. No signature or API churn.

## Changes

### NEW `runtime/turn/events.py`
- `TurnEventContext` dataclass: adapter, event data/type, namespace, router,
  coalescer, file tracker, stats, daemon session, timing, per-namespace buffers,
  clarification mode, helpers module, and the four mutable turn flags.
- `dispatch_custom_event(ctx)`: generic wire appliers (heartbeat/retry, card
  frames, tool-call wire updates batch + single, `soothe.error*` prefix) run in
  the original order, then the exact-type handler, then subagent wire
  fallthrough. First consumer stops dispatch.
- `_EXACT_HANDLERS`: 17 exact-type handlers (started/completed/stream-end,
  clarification trio, plan decision/phase, step queued/started/completed, LLM
  call boundary, plan reasoned, wired subagent started + terminal trio).
- Two local event constants (`LLM_CALL_BOUNDARY`, `STRANGE_LOOP_REASONED`)
  move here and are exported from `events.py`. No compatibility re-exports:
  no consumer imported them from `textual_adapter`, so the old surface is
  deleted rather than aliased.

### `tui/textual_adapter.py`
- Replace the ~690-line `custom` branch with a ~30-line context build + dispatch
  + flag sync.
- Drop imports that moved to `events.py`; keep imports still used by the
  remaining helpers and class annotations. The `STRANGE_LOOP_*` constants and
  the two local event constants were imported only to re-export via `__all__`;
  with the custom branch gone they are unused, so the imports and the stale
  `__all__` entries are removed (no compatibility aliases). The shadowed
  duplicate `__all__` near the coalescer is removed too.

### `tests/unit/tui/test_turn_custom_event_dispatch.py`
- Registry coverage (17 exact + generic/prefix appliers = 21 branches).
- Dispatch order (card frame before exact handler, heartbeat short-circuit,
  error prefix).
- Mutable-flag propagation through the context.
- Representative handlers: step queued goal-tree sync, clarification answered
  flag/card eviction, error finalize/mount, plan-decision namespace guard,
  step started/completed empty-step-id fallthrough.

## Cleanse (WNE-03)

Cleanse → Verify → Fix pass after the decomposition. Deletion/consolidation
only, no behavior rewrite:
- Removed the `LLM_CALL_BOUNDARY` / `STRANGE_LOOP_REASONED` compatibility
  re-exports from `textual_adapter` (imports + `__all__` entries). No consumer
  ever imported them from that module.
- Removed the five `STRANGE_LOOP_*` imports and `__all__` entries in
  `textual_adapter`: they were used only by the extracted custom branch and
  were never consumed externally.
- Removed the shadowed duplicate `__all__` near `TurnToolUiCoalescer` and the
  ASCII separator block around the public API section.
- In `events.py`: replaced the inert string `CustomEventHandler` alias with a
  real `TYPE_CHECKING`-based annotation, and corrected the
  `dispatch_custom_event` docstring to match the actual consume/fallthrough
  semantics.

## Verification

`./scripts/verify_finally.sh` (lint, format, vulture, full unit suite).
All 1462 CLI TUI unit tests pass (1453 pre-existing + 9 new).
