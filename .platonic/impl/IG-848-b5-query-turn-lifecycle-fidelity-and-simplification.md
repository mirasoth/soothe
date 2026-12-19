# IG-848: B5 query turn-lifecycle fidelity and simplification batch

> Implementation guide for the B5 review batch (P0 decision items + A-series
> behavior-invariant simplifications). Line references verified against HEAD
> `fac8d88c2`.
>
> **Crate/Module**: `packages/soothe-daemon/query` (`engine.py`,
> `stream_delivery.py`, `error_format.py`, `stream_replay.py`,
> `turn_boundary.py`) + `tests/unit/query`.
> **Rules**: development-process.md rules 1/4/5/6/20; code-style.md rules
> 9/17/18; package-boundaries.md rules 7b/16; persistence-and-loops.md rule 15.
> **Language**: Python 3.11+ (no new dependencies)
> **Status**: Implemented

---

## 1. Problem

B5 scope measures 3,733 lines in 6 files; `run_query` is 962 lines, its nested
`_run_stream` 700, and `_process_stream` 224. The invariant-first lens finds
two termination paths that were copied and then diverged: the pending-cancel
early abort and the intent-hint turn each reimplement part of `_run_stream`'s
finally. Where the divergence changes observable behavior it is a fidelity
defect (P0 decision item); where the copies are still identical it is a
simplification opportunity (A-series).

## 2. Fidelity defects (P0, operator-approved)

### 2.1 Pending-cancel abort leaves a finished task registered

`engine.py:1382-1409` observes `_pending_cancels` and returns before the
`try` at `:1424`, so it never runs `_unregister_query_task` (`:778-791`) or
clears `_current_query_task` (`:2049-2051`). After the abort the daemon keeps
`{'thread-1': <Task finished>}` in `_active_threads`. That dict feeds
`_admit_query`'s concurrency count (`:749`), `_has_active_queries`
(`server/core.py:1813-1815`), the heartbeat state (`server/core.py:1448-1458`)
and the clear/exit/cancel command gates (`server/commands.py:193`, `:254`,
`:297`); a long-lived daemon can report `running` forever and eventually reject
with `DAEMON_BUSY`. Fix: wrap the abort path in a `try/finally` that unregisters
the task and clears the shared pointer only when it still points at this task.

### 2.2 Stale finally clears the successor's finalize state

`_run_stream`'s add is ownership-gated (`:1831-1832`), and the intent-hint
path's add/discard pair is gated (`:2238`, `:2256-2259`), but `_run_stream`'s
inner finally discards `_loops_finalizing` and pops
`_broadcast_turn_generation` unconditionally (`:2052-2055`). A superseded turn
can therefore erase the successor's phase-4 admission marker (`await_loop_ready_for_turn`
`:432-439`, `_admit_query` `:753`) and stop `_stamp_active_turn_on_broadcast`
(`server/core.py:1730-1751`) from stamping `turn_id` on card mutations. Fix:
gate both teardowns by the same `owns_turn` snapshot used for the rest of the
finally, and mirror that gate in the abort path.

## 3. Behavior-invariant simplifications (A-series)

1. `_shared_execution_pool(daemon)`: `AsyncCancelOrchestrator._get_execution_pool`
   (`:210-215`) and `QueryEngine._get_execution_pool` (`:393-398`) had identical
   bodies; both delegate to one module-level helper.
2. `_turn_id_for_broadcast`: `_loop_scoped_client_message` (`:670`) and
   `_emit_turn_stream_end` (`:718`) each recomputed the generation →
   `format_turn_id` recipe; one method now owns it, with a module-level import
   of `format_turn_id`.
3. `_touch_thread_activity`: the runner timestamp + registry `last_activity`
   recipe was duplicated in `run_query` (`:1287-1291`) and
   `_run_intent_hint_body` (`:2181-2184`).
4. `_release_failed_query_creation`: the task-creation `except Exception` tails
   of `run_query` (`:2057-2084`) and `_start_intent_hint_background`
   (`:2123-2137`) are one helper; log messages stay path-specific.
5. `_broadcast_custom_event`: four copies of the root-namespace custom-event
   envelope (rejection, timeout warning, query error, intent-hint error) now
   build their payload verbatim and share the envelope.
6. `_bounded_text_parts` and `_turn_event_signals`: pure cores extracted from
   `_process_stream`'s inline multi-function block. The first preserves part
   order and the strict `< _MAX_FULL_RESPONSE_CHARS` cap for both the legacy
   assistant row and the goal-completion text; the second folds clarification
   park state and the max-token telemetry in one place.

## 4. Withdrawals and untouched items

- **W1 reuse `streaming_cfg` across the turn**: withdrawn. Agent config is
  hot-reloaded in place (`server/core.py:323`), so the second
  `_get_output_streaming_config(d)` call (`:1914`) can legitimately see a new
  `streaming_interval_ms`; reusing the first snapshot changes behavior.
- **W2 unify `_MSG_PAIR_LENGTH` / `_MSG_PAIR_LEN`**: withdrawn. A public
  constant would expand the API surface (rule 16) and both are local shape
  guards with no drift evidence.
- **W3 unify four `_daemon_factory` harness copies**: withdrawn. Signatures
  and per-scenario fakes differ; rewriting the safety net brings no product
  invariant gain.
- **P3 `[necessity]`** `StreamReplayBuffer.drop_loop` has no production caller,
  but the buffer is LRU-bounded (`STREAM_REPLAY_BUFFER_MAX_LOOPS = 64`); the
  test-visible API is left untouched.

## 5. Nail-first order and verification

1. `test_pending_cancel_abort_unregisters_query_task` and
   `test_stale_turn_finalize_preserves_successor_broadcast_state` were added
   and observed failing before any product change.
2. Unit nails for the new pure cores: `_bounded_text_parts` cap boundary,
   `_turn_event_signals` park/token transitions, and
   `_release_failed_query_creation` cleanup.
3. Directed suite `tests/unit/query` +
   `tests/unit/server/test_clear_cancels_query.py`: 108 passed.
4. `ruff format` / `ruff check`, then `./scripts/verify_finally.sh --force`
   full green before pathspec commits.

## 6. Risk gradient

The two P0 fixes touch only terminal-state teardown and are covered by nails
plus the existing cancel/termination golden traces. A1–A5 are local extractions
whose call order and payload shapes are preserved verbatim; A6 moves pure
computation behind nails. No persistence schema, wire contract, or package
boundary changes.
