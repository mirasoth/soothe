# IG-828: Execute wave ledger integrity — per-step flush, cancel survival, pause dedup

> Implementation guide for fixing three integrity defects in the parallel/dependency
> wave ledger append path: whole-wave ledger loss on cancel/interrupt, duplicate
> ledger pairs for clarification-paused steps, and a potential drain-loop hang on
> unknown step ids.
>
> **Crate/Module**: `soothe/sloop/engine/execute/executor.py`,
> `soothe/sloop/engine/execute/step_wave_types.py`
> **Source**: step-execution chain review (2026-12-08), findings B1/B4/B5
> **Related IGs**: IG-825 (clarification pause termination), IG-827 (step report
> ledger field), IG-214/RFC-LOOP-006 (one ledger pair per step), IG-542 (execute
> ledger projection)
> **Language**: Python 3.11+ (no new dependencies)
> **Repos**: soothe monorepo, `packages/soothe` only

---

## 1. Overview

### 1.1 Problem

`Executor._execute_parallel` records ledger pairs **once per wave**, after the
drain loop completes (`executor.py:2707`). Three defects follow from this
batching:

- **B1 (high) — whole-wave ledger loss.** When any step surfaces
  `asyncio.CancelledError` or an escaping `GraphInterrupt`, the consumer raises
  (`executor.py:2594-2605`); the `finally` cancels sibling tasks and the
  function unwinds **before** `_append_parallel_wave_ledger` (2707),
  `_record_execute_wave_for_finalize` (2712-2724) and metric aggregation
  (2727-2735) run. Sibling steps that had already completed and yielded their
  `StepExecutionRecord` (firing `step_completed` events, writing working
  memory) end up with **no ledger pair**: CE `StepNode` says completed while
  the ledger has no `execute_step` row, and subsequent predecessor projections
  (`project_predecessor_execute_ledger_for_step`) lose that evidence.
- **B5 (medium) — duplicate pairs for paused steps.** A clarification-paused
  step returns a normal `_ExecuteStepResult(paused_by_clarification=True)`
  through `_ParallelStepDone`; it lands in `gather_results`, so the wave-end
  append writes a **partial** Human/AI pair for a step that has not finished.
  On clarification resume the step re-dispatches and the next wave appends a
  second pair. Consumers that take the last pair
  (`last_ledger_ai_content`, `last_step_output_content`) can read the partial
  text.
- **B4 (medium, defensive) — drain hang on unknown step id.** In the drain
  loop, a `_ParallelStepDone` with an unmapped `step_id` hits
  `continue` (`executor.py:2586-2591`) without incrementing `completed`; the
  loop then waits forever for a sentinel that will never arrive. There is no
  watchdog at this layer.

### 1.2 Decisions

| Decision | Choice |
|---|---|
| Ledger write granularity | **Per-step, on step completion** (success, failure, or wave-gather failure) — not batched at wave end. The pair is written **before** the step's `StepExecutionRecord`/pause event is yielded (a consumer that stops consuming throws `GeneratorExit` at the yield point, so code after the yield never runs). Wave end keeps only `_update_prior_progress`, `_record_execute_wave_for_finalize`, and metric aggregation |
| Cancel/interrupt | Per-step writes already flushed every gathered slot (including wave-gather-failure placeholders) by the time the cancel sentinel is processed — re-flushing would duplicate pairs. Before re-raising `CancelledError`/`GraphInterrupt`, run `_record_execute_wave_for_finalize` and `_aggregate_wave_metrics` over the gathered subset. The interrupted step itself writes no pair — the post-resume re-dispatch owns the single pair (same invariant as paused steps) |
| Paused steps | `_append_parallel_wave_ledger` **skips** slots with `paused_by_clarification=True`; the resumed wave writes the single authoritative pair (preserves the RFC-LOOP-006 one-pair-per-step invariant) |
| Unknown step id | Count the sentinel in a separate `unknown_done` counter; when `completed + unknown_done == n_steps`, exit the drain loop and log an error (never hang) |
| Ordering | Pairs append in completion order; projections already tolerate interleaved pairs (they filter by step id / phase) |
| Finalize/metrics on cancel | On cancel/interrupt, run `_record_execute_wave_for_finalize` and `_aggregate_wave_metrics` over gathered slots before unwinding — same treatment as the ledger flush |

### 1.3 Constraints

- RFC-LOOP-006 §3: one `(LoopHumanMessage, LoopAIMessage)` pair per step, no
  tool messages. Per-step writes must produce the same pairs the wave-end
  append produces today — reuse the existing pair-construction code
  (`_compose_execute_step_envelope`, `compact_execute_human_content`,
  `_resolve_execute_step_ledger_ai_content`) unchanged.
- `_update_prior_progress` semantics unchanged: still called once per wave with
  the full wave gather (it computes wave_index and digests).
- The clarification resume path must not regress: paused step yields
  `StepClarificationPause` (not a record), no report task, and — after this IG —
  no ledger pair until the resumed dispatch completes.
- Thread safety: ledger writes move into the drain loop (single consumer
  coroutine), so no new locking is required. Do **not** write the ledger from
  inside `_run_parallel_step` tasks.
- No wire/CLI/daemon changes; `StepExecutionRecord`, `StepClarificationPause`,
  event payloads unchanged.

---

## 2. Implementation Details

### 2.1 Extract `_append_step_ledger_pair`

Factor the per-step body of `_append_parallel_wave_ledger`
(`executor.py:1934-2004`) into

```python
def _append_step_ledger_pair(
    self,
    state: LoopState,
    step: StepAction,
    raw: Any,                       # gather slot: None | BaseException | _ExecuteStepResult
    step_report: str | None = None,
) -> None
```

Behavior identical to today's loop body (human message construction,
`wave_gather_failed` placeholder path, AI content resolution, debug log), plus:

- skip entirely when `isinstance(raw, _ExecuteStepResult) and
  raw.paused_by_clarification` (B5);
- wave-gather-failure slots (`None` / exception) keep the human + empty-AI
  placeholder pair so evidence loss stays visible in the ledger.

### 2.2 Drain-loop writes

In `_execute_parallel`'s drain loop:

- success/failed `_ExecuteStepResult` branch: after appending the record to
  `all_step_results` but **before** yielding `res.step_result` (or
  `StepClarificationPause`), call
  `_append_step_ledger_pair(state, step, res, wave_reports.get(sid))`.
- exception-payload branch (slot holds `BaseException`): call
  `_append_step_ledger_pair(state, step, result)` before yielding the
  placeholder record — writes the placeholder pair immediately instead of
  deferring to wave end.
- `_ParallelStepDone` with unknown sid: record in `unknown_done`; the loop
  condition becomes `completed + unknown_done < n_steps`; each unknown
  sentinel logs at `error`. When the condition is met with `unknown_done > 0`,
  cancel still-running step tasks **at the detection point inside the loop** —
  the `finally` gather would otherwise wait for steps whose sentinels may
  never arrive — and the gather reaps them.
- cancel/interrupt branch (`executor.py:2594-2605`): run
  `_record_execute_wave_for_finalize` and the wave-metric aggregation on the
  gathered subset before `for task in tasks: task.cancel()` / `raise`. Ledger
  pairs need no re-flush — per-step writes already covered every gathered
  slot. The raised exception then propagates as before.

### 2.3 Simplify `_append_parallel_wave_ledger`

The wave-end call reduces to `_update_prior_progress(state, steps,
gather_results)`; the wrapper is deleted and the call site renamed (rule 19:
no compat shim). `reports: dict[str, str]` wiring from IG-827 moves to the
per-step call.

---

## 3. Testing

| Test file | Scope |
|---|---|
| `tests/unit/core/loop/engine/execute/test_wave_ledger_append.py` (new) | per-step pair written on success; failure slot writes placeholder pair; paused slot writes **no** pair; resumed dispatch writes exactly one pair |
| `tests/unit/core/loop/engine/execute/test_wave_cancel_ledger_flush.py` (new) | cancel one step mid-wave → gathered siblings have ledger pairs; `GraphInterrupt` same; finalize-record still produced |
| `tests/unit/core/loop/engine/execute/test_parallel_drain_robustness.py` (new) | unknown step id sentinel exits the drain loop instead of hanging |
| `tests/unit/core/loop/engine/execute/test_executor_clarification_pause_cost.py` (update) | paused step produces no ledger row before resume |
| existing projection tests | predecessor projection still finds prior-step evidence after per-step writes |
| `test_executor_parallel_ledger_ig374.py`, `test_step_report_ledger_field.py`, `test_update_prior_progress.py` (update) | direct `_append_parallel_wave_ledger` call sites rewired to per-step `_append_step_ledger_pair` calls / direct `_update_prior_progress` (rule 19: no wrapper kept) |

---

## 4. Coding Plan

**Total Tasks**: 4  **Estimated Files**: 1 modified (executor.py) + 3 new test files

1. Extract `_append_step_ledger_pair` with pause-skip; rewire wave-end wrapper.
2. Drain-loop per-step writes + cancel/interrupt pre-raise flush (ledger,
   finalize record, metrics).
3. Unknown-step-id counter and drain-loop exit guard.
4. Tests + `./scripts/verify_finally.sh`, Cleanse → Verify → Fix.

### Verification Checklist

- [ ] Cancel mid-wave leaves a ledger pair for every completed sibling
- [ ] Paused step has exactly one pair, written after resume
- [ ] Wave-end function no longer exists (dead code removed, rule 19)
- [ ] `./scripts/verify_finally.sh` green; CHANGELOG entry added
