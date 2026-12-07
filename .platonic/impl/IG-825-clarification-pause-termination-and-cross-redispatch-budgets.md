# IG-825: Clarification-Pause Termination and Cross-Redispatch Budgets

**Status**: Implemented (2026-12-07).

## Context

Incident (loop `01a24e54-78b2-7421-8700-859e1c747243` "7243", 2026-12-07, goal
"refer to ../chirpy livekit depoyment, add helm of livekit to veya and deploy
livekit to veya namespace in local k8s to bridge livekit and veya for
development"). The loop started at 10:44:59 and was still running at 13:23 with
a 13.5k-line `runner.log`. One step, `GNH-02`, was dispatched **513 times** in a
row; each dispatch reported `success=True`.

Evidence chain from `~/.soothe/data/loops/01a24e54-…/runner.log`:

| # | Event | Evidence |
|---|-------|----------|
| 1 | Loop-level iteration stops advancing after iteration 2 | `[Loop] Iteration 2 completed` is the last one; `[execute] start` appears only 5 times in total |
| 2 | One `node_execute` drains the dependency DAG in an unbounded loop | `[Execute] steps=1 mode=dependency` at 10:59:10, then 513 `execute step: id=GNH-02` lines with no further `[execute] start` |
| 3 | Step pauses on a clarification interrupt | 11:00:06 `GraphInterrupt during stream (step=GNH-02)`; `RelayInbox enqueued interrupt_id=898d25cd… queue_len=1`; veritas `result defer=True confidence=0.00` (port conflict tradeoff not authorized) |
| 4 | Nobody answers; the drain loop re-dispatches instead of parking | 11:00:06.281 `execute step: id=GNH-02` immediately after the pause, then `[thread] retry: step GNH-02 re-enters prior thread` — 514 occurrences |
| 5 | Every dispatch is a cheap success | 429× `main_tools=1`, 46× `main_tools=0`; 515× `tool_budget_hit=False`; 0× `tool_budget_hit=True` |
| 6 | The re-dispatch breaker never fires | 0 occurrences of `circuit breaker`, `stalled deterministically`, or `failed (attempt` |
| 7 | The loop-level cap is never reached | `max_iterations=99` at 10:44:59; iteration counter frozen at 3 |

Three independent defects compose into the livelock. Each is sufficient on its
own to make the loop unbounded.

### Defect 1 — a clarification pause does not terminate the wave drain

`_execute_dependency` (`executor.py`) advances `local_done` only from the
`StepExecutionRecord` items that `_execute_parallel` yields:

```python
async for item in self._execute_parallel(chunk, state):
    yield item
    if isinstance(item, StepExecutionRecord):
        if item.success:
            local_done.add(item.step_id)
        else:
            failed_sticky.add(item.step_id)
```

`_execute_parallel` deliberately withholds the record for a clarification-paused
step, so the TUI does not mark the card done and then duplicate it on resume:

```python
if not res.paused_by_clarification:
    yield res.step_result
```

Withholding the record is correct for the display contract and fatal for the
drain loop: no record means `local_done` never gains `GNH-02`, so
`decision.get_ready_steps(local_done)` keeps returning it and the surrounding
`while True` re-dispatches forever. The routing that should park the loop —
`stations/execute/execute.py:1304`, `if clarification_capture.head is not None`
— sits *after* `executor.execute()` returns, and `execute()` never returns.

The same shape exists in `_execute_parallel_waves`, which iterates a fixed
`ready_steps` list; it terminates by index, so it does not livelock, but it also
cannot stop early when a wave parks.

### Defect 2 — the breaker knob is shadowed, so it cannot be tuned

The breaker trips past `max_redispatch_per_step` (default 3), but that value is
read with
`getattr(self._config.agent.loop, "max_redispatch_per_step", _REDISPATCH_DEFAULT)`
and is **not declared** on `StrangeLoopConfig`. With a real `SootheConfig` the
`getattr` default always wins, so the knob is not configurable at all; existing
tests pass only because they inject a `MagicMock`.

A second observation looked like a defect and is not: `step_dispatch_counts` is
popped when a dispatch succeeds, which reads as "the breaker is blind to a step
that keeps succeeding". It is not — the f07f regression
(`test_interrupt_resume_with_tool_progress_resets_redispatch_count`) pins that
reset deliberately: a productive pause is a hand-off to the user, not a retry,
and counting it would trip legitimate approval round-trips. Once M1 stops the
drain on a pause, an unconsumed success can no longer re-enter the loop, so the
reset is no longer exploitable. See the decision record.

### Defect 3 — the tool budget is per-stream, so re-dispatch refills it

`_max_tool_calls_per_step` resolves a tier cap for *one* dispatch
(IG-822). `_execute_step_collecting_events` builds a fresh `_ActStreamBudget`
per call, so a step that is re-dispatched gets a full new budget. 513
dispatches × a 75-call tier cap is a 38k-call ceiling that no single knob
bounds. `max_parallel_tools` (`tool_limit=99`) is a concurrency cap, unrelated.

## Design

Three invariants, three mechanisms.

### Invariants

- **INV-1 (pause terminates)**: a step that pauses on a clarification
  (tool_approval / ask_user) ends the current wave drain. Control returns to
  `node_execute`, which routes to `await_clarification`. A pause is never
  re-dispatched inside the same `execute()` call.
- **INV-2 (breaker stays progress-aware)**: the re-dispatch breaker counts
  consecutive *unproductive* dispatches. A successful dispatch, or a pause that
  made tool progress, resets it — an approval round-trip is a hand-off, not a
  retry. The livelock is closed by INV-1, not by making the counter monotonic.
- **INV-3 (budget is cumulative)**: a step's tool-call budget is spent across
  re-dispatches within a goal run, not re-granted per dispatch.

### M1 — pause signal out of the wave (INV-1)

`_execute_parallel` already knows a step paused. It stops withholding the
information: a new `StepClarificationPause` event is yielded for a paused step,
carrying the step id. The record stays withheld — the display contract is
unchanged.

Both drain loops consume it:

- `_execute_dependency` breaks its `while True` when any step in the wave
  paused, after the wave finishes (siblings keep their results).
- `_execute_parallel_waves` stops scheduling further waves.

`node_execute` ignores the new event type, exactly as it ignores
`StepWaveQueued`/`StepWaveStart` beyond their emits; the routing decision stays
where it already is, at `stations/execute/execute.py:1304`.

### M2 — declare the breaker knob (INV-2)

`max_redispatch_per_step` is declared on `StrangeLoopConfig` (default 3, range
1–100) so the `getattr` fallback stops shadowing a real knob.

The duplicate breaker bodies in `execute()` and `_execute_dependency` collapse
into one `_apply_redispatch_breaker(ready, state)` helper. Its semantics are
unchanged: same counting, same guided-retry-then-trip ladder. Only the
duplication is removed.

### M3 — cumulative per-step tool budget (INV-3)

`LoopState` gains `step_tool_calls_spent: dict[str, int]`, accumulating
`tool_call_count` per step across dispatches. `_max_tool_calls_per_step` returns
the tier cap minus what the step already spent, floored at 1 so a re-dispatch
always gets at least one call and can report rather than silently no-op. A 0
cap still means unlimited and is returned unchanged.

`agent.loop.tool_budget_scope` selects the behavior:
`per_goal` (default, cumulative — INV-3) or `per_dispatch` (legacy, per-stream
cap). The default flips to cumulative because per-dispatch is what let 7243
spend 500+ calls.

## Decision record

| Question | Options | Choice |
|---|---|---|
| How does the drain learn about a pause | (a) raise `GraphInterrupt` out of `_execute_parallel`; (b) yield a pause event | (b) — a raise would cancel siblings mid-flight and lose their completed work; an event lets the wave finish and then stops scheduling |
| Where to stop | (a) break on first pause; (b) let the wave finish, then break | (b) — sibling results are real work and the ledger records them |
| Should the breaker count successful dispatches | (a) add a monotonic counter that success never resets; (b) keep progress-aware counting and rely on M1 | (b) — (a) breaks the f07f contract: a productive approval pause must reset the budget, and three existing tests pin it. With M1 the unconsumed-success path no longer exists, so (a) would only add a way to trip legitimate round-trips |
| Cumulative budget default | (a) `per_dispatch` (no behavior change); (b) `per_goal` | (b) — the incident is precisely the per-dispatch refill; a config knob keeps the old shape available |
| Floor for a re-dispatch budget | (a) 0 (unlimited, per existing convention); (b) 1 | (b) — 0 means unlimited in this codebase, which would invert the intent |

## Task Plan

| # | Task | Files (anchors) | Status |
|---|------|-----------------|--------|
| T1 | `StepClarificationPause` event + yield from `_execute_parallel` | `engine/execute/step_wave_types.py`, `engine/execute/executor.py` | Done |
| T2 | Drain loops break on pause | `engine/execute/executor.py` (`_execute_dependency`, `_execute_parallel_waves`) | Done |
| T3 | Collapse duplicated breaker bodies into `_apply_redispatch_breaker` | `engine/execute/executor.py` | Done |
| T4 | Declare `max_redispatch_per_step` + `tool_budget_scope` | `config/models.py`, `config/constants.py` | Done |
| T5 | Cumulative tool budget | `state/schemas.py`, `engine/execute/executor.py` | Done |
| T6 | Tests | `tests/unit/core/loop/engine/execute/test_clarification_pause_termination.py` | Done |

## Testing Strategy

- **Repro-first**: a step whose stream raises a clarification interrupt, in
  `dependency` mode, must yield exactly one dispatch and return — not loop.
  Verified by reverting the drain break: the test hangs indefinitely, which is
  the 7243 livelock reproducing.
- Parallel-waves mode: a pause in wave 1 stops wave 2 from being scheduled.
- No pause means no pause event and a normal completion record.
- Budget: cumulative spend across dispatches draws down the cap; a re-dispatch
  gets at least one call; `per_dispatch` restores the legacy cap; a 0 cap stays
  unlimited; spend accumulates on state.
- Config: `max_redispatch_per_step` is read from a real `SootheConfig` rather
  than the `getattr` default.
- Unchanged and still green: the f07f progress-aware breaker tests in
  `test_executor_tool_budget.py` (guided retry, productive-pause reset,
  consecutive-empty watchdog).

## Non-Goals

- No change to the relay channel, clarification protocol, veritas prompts, or
  the ask widget.
- No retroactive repair of loop 7243's data.
- No change to `max_iterations` semantics at the loop level; the defect was
  that the loop never reached it.
- No new client surface: the pause already renders as an ask card.

## References

- IG-822 (tiered per-step tool budget — the per-dispatch cap this design makes
  cumulative)
- IG-812 (clarification park integrity — park precedence at the goal boundary;
  this design fixes the same class of defect one layer down, inside the wave)
- Incident data: `~/.soothe/data/loops/01a24e54-78b2-7421-8700-859e1c747243/runner.log`
