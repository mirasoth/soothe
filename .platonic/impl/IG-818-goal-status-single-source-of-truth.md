# IG-818: Goal Status Single-Source-of-Truth

**Created**: 2026-12-02
**Status**: Implemented (partial — see "Landed shape")
**RFC**: RFC-SDK-003 §6 (Phase 5a)
**Related**: IG-812 (clarification park integrity), IG-496 (checkpoint schema 5.0)
**Scope**: `packages/soothe/src/soothe/sloop/`, `packages/soothe/src/soothe/context/`

## Problem

`GoalIndexEntry.status` (checkpoint) and `GoalNode.status` (CE) form a parallel
goal status state machine. Manual dual-write bridge code kept them in sync.
Two production incidents resulted from drift:

- **bf99**: CE auto-answered while checkpoint stayed `awaiting_clarification`.
- **6e19**: checkpoint marked `awaiting_clarification` but CE stayed `active`;
  resume dropped the user's answer; repeated identical clarifications.

## Goal

1. CE `GoalNode.status` is the sole source of truth for goal lifecycle status.
2. `GoalIndexEntry.status` is a derived read-through cache, reconciled from CE.
3. A single owner owns the clarification park/resolve transitions.
4. The park never half-writes: a CE failure leaves the checkpoint untouched,
   and drift from a crash converges on the next load.

## Landed shape

The implementation is a **partial, differently-shaped subset** of the original
facade plan — there is no `sloop/lifecycle/` directory and no
`GoalLifecycleFacade` class. What shipped:

- `LoopRuntimeContext.park_for_clarification` /
  `LoopRuntimeContext.resolve_clarification`
  (`orchestrator/runtime_context.py`) are the single owner of the
  clarification park/resolve transitions. Both write CE first and derive the
  checkpoint status via `map_ce_to_index_status`; a failure propagates instead
  of being swallowed, so the two stores cannot end up half-parked.
- `state/status_vocabulary.py` — `map_ce_to_index_status` (CE → index mapper).
- `strange_loop.py` — load-time reconciliation
  (`_reconcile_goal_index_from_ce`) that persists the corrected checkpoint
  when entries change.
- `state/sloop_manager.py` — `mark_goal_awaiting_clarification` /
  `mark_goal_clarification_resolved` accept a mapper-derived `status`; the
  park's `iteration` defaults to `None` so callers that omit it preserve the
  existing cursor.

### Explicitly out of scope (not centralized)

`complete` / `fail` / `cancel` / `interrupt` / `resume_interrupted` were never
moved behind a facade. Direct status writes remain at:

- `strange_loop.py` (CE `activate_goal` / `cancel_goal` / `answer_clarification`
  and `goal_record.status = ...` during goal setup and finalize),
- `state/sloop_manager.py` (goal finalize / interrupt / force-terminal paths),
- `stations/execute/{execute,loop_budget,max_iterations_terminal}.py`.

These are **known remaining drift vectors**: goal 4 of the original plan
("zero drift vectors remain — no dual-write sites outside the facade") is
**not** met outside the clarification park/resolve path. A future phase that
introduces a full lifecycle facade should absorb these sites.

## Status mapper

| CE status | Index status | Rationale |
|---|---|---|
| `pending` | `running` | CE pending = not yet active; checkpoint treats as in-flight |
| `active` | `running` | Same concept, different name |
| `awaiting_clarification` | `awaiting_clarification` | Borrowed (unchanged) |
| `completed` | `completed` | Same |
| `failed` | `failed` | Same |
| `suspended` | `interrupted` | Resumable pause |
| `blocked` | `interrupted` | Collapsed (rare) |
| `cancelled` | `cancelled` | Same |
| `validated` | `completed` | CE-internal pre-terminal |

`map_ce_to_index_status` defaults unknown CE statuses to `running`.

## Reconciliation on load

`run_with_progress` calls `_reconcile_goal_index_from_ce` after CE is loaded
(not inside `sloop_manager.load()`, because CE is loop-scoped and loaded by
`StrangeLoop`). For each in-flight or `awaiting_clarification` index entry it
maps the CE goal's status and, when the derived value differs, updates the
entry and persists the checkpoint. Terminal index statuses are left untouched.

## Original facade plan (superseded)

The initial design proposed a `GoalLifecycleFacade` in
`soothe/sloop/lifecycle/facade.py` with methods
`park_for_clarification / resolve_clarification / complete / fail / cancel /
interrupt / resume_interrupted / reconcile_from_ce`, and a Step-3 table
refactoring 5 call sites. That file and class were never created; the two
park/resolve methods live on `LoopRuntimeContext` instead. This section is
retained as historical context, not as a description of current code.

## Verification

- `./scripts/verify_finally.sh` green.
- All existing clarification / park tests pass.
- Park failure-injection tests (CE-write failure, checkpoint-write failure)
  and reconciliation-persistence tests live in
  `packages/soothe/tests/unit/core/loop/state/test_goal_status_reconciliation.py`
  and `packages/soothe/tests/unit/core/loop/core/test_park_integrity.py`.
