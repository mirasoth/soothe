# IG-842: Context Engine as Instant Source of Truth

**Created**: 2026-12-17
**Status**: Implemented
**Scope**: `packages/soothe/src/soothe/context/`, `packages/soothe/src/soothe/sloop/`

## Problem

CE `GoalNode` / `StepNode` status flips were in-memory only. Durability happened at
coarse boundaries: `record_iteration` (`ce.save()`), `await_user` park, and goal
finalize. Between those points a status change was invisible to any reader of the
persisted DAG (daemon display reconciliation, PCE monitor, crash recovery, TUI
context view). Fine-grained events — step completion, tool-budget exhaustion,
clarification pause/resume — could be lost on worker exit and re-dispatch work that
was already done.

`defer_save()` marked CE dirty but nothing ever consumed `_save_dirty`; callers
relied on a later station to save. Goal lifecycle methods (`complete_goal`,
`fail_goal`, `activate_goal`, `mark_awaiting_clarification`, `answer_clarification`)
did not even mark dirty.

## Goal

1. Every CE object status change is projected to durable storage immediately,
   with no station-level save choreography.
2. Fine-grained execution facts (tool-budget exhaustion, retry, clarification
   pause) are recorded on the CE step node, not only on wire events.
3. CE remains the single source of truth; no new in-memory-only state layer.

## Design

### CE-owned status-event persistence (`context/engine.py`)

- `ContextEngine` gains an internal
  `_record_status_event(...)` that appends a bounded `StepStatusEvent` ring on the
  `GoalNode` and persists the DAG only (`_persist_status_now()`), so status
  changes never pay the ledger write cost. Persistence failures are non-fatal
  (logged, counted) and mark the engine dirty — status changes are in-memory
  authoritative and converge on the next `save_if_dirty()` / `save()`.
- Every status-mutating public method calls `_record_status_event` with a stable
  `kind` (`goal_created`, `goal_activated`, `goal_completed`, `step_activated`,
  `step_completed`, `step_failed`, `clarification_parked`, ...).
- `defer_save()` marks dirty; `save()` clears dirty and persists DAG + ledger.
  A new `save_if_dirty()` consumes the dirty flag; the graph-node wrapper in
  `orchestrator/builder.py` calls it after every station, so deferred status
  writes converge at the node boundary. Existing `save()` call sites are
  unchanged (idempotent re-persist).
- `StepStatusEvent` (bounded ring, `_CE_STATUS_EVENT_CAP`) records `kind`,
  `step_id`, `status`, `detail`, `created_at`. It is serialized with the DAG, so
  a restarted worker sees the last status transitions.

### Fine-grained execution facts (`stations/execute/execute.py`)

- Stream events in `node_execute` call `ce.record_step_progress(...)` through a
  best-effort helper (`_record_ce_step_progress`) so CE sees fine-grained
  changes before the terminal `complete_step` / `fail_step` transition:
  `step_queued`, `step_started`, `step_completion_report`, `step_retry`,
  `tool_budget_exhausted`, `clarification_paused`. `record_iteration` and
  `_persist_wave_outcomes_on_park` still own terminal status transitions, close
  reports, and the iteration counter — no double-write of terminal status.
- Terminal `complete_step` / `fail_step` events carry a small diagnostic payload
  from `StepExecution` (`tool_call_count`, `hit_tool_budget`, retry info, ...).
- `park_for_clarification` / `resolve_clarification` already write CE first; the
  CE methods now persist that write immediately.

## Verification

- Unit tests for CE status-event persistence, fine-grained event kinds,
  execute-station progress wiring, dirty-flag flush at graph-node boundaries,
  and persisted round-trip.
- `./scripts/verify_finally.sh` green.
