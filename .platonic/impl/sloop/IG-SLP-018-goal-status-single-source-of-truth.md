# IG-SLP-018: Goal Status Single-Source-of-Truth

**Created**: 2026-12-02
**Status**: In Progress
**RFC**: RFC-SDK-003 §6 (Phase 5a)
**Related**: IG-LOOP-021 (clarification park integrity), IG-496 (checkpoint schema 5.0)
**Scope**: `packages/soothe/src/soothe/sloop/`, `packages/soothe/src/soothe/context/`

## Problem

`GoalIndexEntry.status` (checkpoint) and `GoalNode.status` (CE) form a parallel
goal status state machine. Five files contain manual dual-write bridge code to
keep them in sync. Two production incidents resulted from drift:

- **bf99**: CE auto-answered while checkpoint stayed `awaiting_clarification`.
- **6e19**: checkpoint marked `awaiting_clarification` but CE stayed `active`;
  resume dropped the user's answer; repeated identical clarifications.

## Goal

1. CE `GoalNode.status` is the sole source of truth for goal lifecycle status.
2. `GoalIndexEntry.status` is a derived read-through cache, reconciled from CE.
3. A single `GoalLifecycleFacade` owns all status transitions; no caller writes
   both systems directly.
4. Zero drift vectors remain — no dual-write sites outside the facade.

## Scope

### In

- New `GoalLifecycleFacade` in `soothe/sloop/lifecycle/facade.py`
- Status mapper in `status_vocabulary.py` (`map_ce_to_index_status`)
- Checkpoint reconciliation on load (`sloop_manager.py`)
- Refactor 5 dual-write call sites to delegate to the facade
- Remove direct `state_manager.mark_goal_awaiting_clarification` /
  `mark_goal_clarification_resolved` calls from non-facade code

### Out

- Eliminating `GoalIndexEntry` entirely (metrics fields remain)
- Merging persistence stores
- LoopState elimination (RFC-SDK-003 Phases 1–5)
- PostgreSQL transactional bridge changes

## Design

### Status mapper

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

### Facade API

```python
class GoalLifecycleFacade:
    async def park_for_clarification(self, pending, *, reason) -> None
    async def resolve_clarification(self, answers) -> bool
    async def complete(self, *, status="completed") -> None
    async def fail(self, *, error=None) -> None
    async def cancel(self, *, reason="cancelled") -> None
    async def interrupt(self, *, iteration, reason) -> None
    async def resume_interrupted(self) -> None
    def reconcile_from_ce(self, ce_goal) -> None  # sync, in-memory
```

Each method writes CE first, then derives `GoalIndexEntry.status` via the
mapper. The facade is constructed per-goal from the `LoopRuntimeContext`.

### Reconciliation on load

`sloop_manager.load()` calls `reconcile_from_ce()` for each in-flight goal
after CE is loaded. The orphan-loop repair fast-path (loop `status=idle`, no
in-flight goals) skips CE entirely.

## Implementation Steps

### Step 1: Status mapper

**File**: `packages/soothe/src/soothe/sloop/state/status_vocabulary.py`

Add `map_ce_to_index_status(ce_status: str) -> str` using the table above.

### Step 2: GoalLifecycleFacade

**File**: `packages/soothe/src/soothe/sloop/lifecycle/facade.py` (NEW)

Construct from `LoopRuntimeContext` (ce, ce_goal_id, goal_record,
state_manager). Each method writes CE, then derives checkpoint status.

### Step 3: Refactor call sites

| File | Current | After |
|------|---------|-------|
| `runtime_context.py:116-163` | `park_for_clarification` writes both | Delegate to facade |
| `await_user.py:133-160` | Inline CE mark + checkpoint mark | Use facade.park |
| `await_user.py:215-221` | `mark_goal_clarification_resolved` | Use facade.resolve |
| `strange_loop.py:790-824` | Reads CE status, writes CE | Use facade for transitions |
| `finalize.py:62-95` | Reads CE, writes both | Use facade.complete |

### Step 4: Checkpoint reconciliation

**File**: `packages/soothe/src/soothe/sloop/state/sloop_manager.py`

In `load()`, after CE is loaded, reconcile each in-flight goal's
`GoalIndexEntry.status` from CE via the mapper.

### Step 5: Tests

- Facade unit tests (park/resolve/complete/fail/cancel/interrupt)
- Reconciliation test (CE status → index status)
- Regression: 6e19 scenario (CE parked on interrupt path, answer threaded on resume)
- Regression: bf99 scenario (no false-positive completion gate)

## Verification

- `./scripts/verify_finally.sh` green
- All existing clarification/park tests pass
- No direct `state_manager.mark_goal_awaiting_clarification` calls outside facade
- No direct `ce.mark_awaiting_clarification` calls outside facade
