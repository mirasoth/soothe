# IG-831: Execute wave performance — report off the drain path, cached checkpoint ids, envelope reuse

> Implementation guide for four measured performance fixes in the execute wave
> path: step-completion report calls blocking the live-event drain, per-step
> full checkpoint reads (twice per step), triple envelope composition, and
> full-args JSON serialization on the identical-repeat breaker hot path.
>
> **Crate/Module**: `soothe/sloop/engine/execute/executor.py`
> **Source**: step-execution chain review (2026-12-08), findings P11-P14
> **Related IGs**: IG-827 (step completion report — whose follow-up §7 flags
> the latency concern this IG resolves), IG-828 (per-step ledger writes),
> IG-830 (stream-collector output contract)
> **Language**: Python 3.11+ (no new dependencies)
> **Repos**: soothe monorepo, `packages/soothe` only

---

## 1. Overview

### 1.1 Problems

- **P11 — report awaits block the drain loop (most user-visible).** When a
  step's done sentinel arrives, the consumer does
  `pair = await report_task` inline (`executor.py:2662-2663`). The report is a
  fast-model structured call with a 30 s deadline
  (`step_completion_report.py:24`). Multiple near-simultaneous step completions
  serialize on these awaits **inside the live-event drain**: TUI cards, tool
  events and subagent activity from still-running siblings stall for up to
  30 s per finished step.
- **P12 — two full checkpoint reads per step.** Every dispatch calls
  `_checkpoint_message_ids_for_thread` (executor.py:3000, pre-stream) and a
  second `aget_state` for skill snapshots + core-agent message ids
  (executor.py:3413, post-stream). Each read materializes the thread's whole
  `messages` list; with large checkpoints and `max_parallel_steps` waves this
  is O(steps × checkpoint) work per wave.
- **P13 — envelope composed three times per step.**
  `_compose_execute_step_envelope` runs at dispatch (3030), again per ledger
  pair (1936, via `_append_step_ledger_pair` after IG-828), and again for the
  report pair content (2145). AI-content resolution is likewise computed twice
  (ledger pair + report pair) — IG-830 collapses the latter, this IG caches the
  former.
- **P14 — full-args JSON on the repeat-breaker hot path.** The
  identical-repeat signature serializes the whole logged-args dict per tool
  call: `json.dumps(logged_args, sort_keys=True, default=str)`
  (executor.py:4149-4150). For `write_file`-sized arguments this is pure
  overhead on every tool result.

### 1.2 Decisions

| Decision | Choice |
|---|---|
| P11 | Report tasks are **awaited after the drain loop completes**, before `_update_prior_progress`/finalize: drain loop yields `StepExecutionRecord` immediately on step done (reports stay decoupled); a post-drain loop over the surviving `completion_report_tasks` collects `(report, step_report)` pairs, yields the display reports, and backfills `step_report` onto the already-recorded ledger row via `LedgerManager.set_step_report` (`wave_reports` is deleted — no remaining consumer). The wave's `finally` is gated by a `drain_completed` flag so report tasks survive on the normal path and are cancelled on any unwind (cancel, interrupt, `GeneratorExit`); a nested `finally` around the post-drain gather strands nothing if the consumer stops at a `yield report` |
| P11 ordering | Display report events now arrive **after** the step's `StepExecutionRecord`; station emit order (`step_completed` then card) re-verified — existing ordering assertions tolerate late cards, no station change needed |
| P12 | Per-thread message-id cache: `Executor` keeps `_thread_message_ids: dict[str, frozenset[str]]`; pre-stream reads hit the cache when the thread was seen this run. The post-stream `aget_state` (3413) — still required for skill/MCP/tool-activation snapshots — **replaces** the cached set from the freshly read `values["messages"]` (replacement, not union: exact if the checkpoint shrank), so steady-state per-step checkpoint reads drop from 2 → 1. `aget_state` remains only for threads not in the cache |
| P12 invalidation | `_checkpoint_message_ids_for_dispatch(fork_thread_id)` wraps the cache read: when `self._clarification_resume_answer_payload is not None` (clarification resume / `Command(resume=...)`-style external mutation) the thread's cached ids are dropped first. While the resume payload stays set, every dispatch re-reads — same cost as the uncached path, so no regression. Fork threads are written exclusively by our own dispatches (root steps get fresh forks; linear chains reuse the parent fork), so no other invalidation vector exists on the execute path |
| P13 | `_ExecuteStepResult` gains `envelope: str` (composed once at 3030, empty on failure paths that never composed one); `_append_step_ledger_pair` and `_build_step_report_pair_content` read `result.envelope` and **fall back to recomposition when it is empty** — the fallback is load-bearing for gather-failure slots (`raw` is an exception, no envelope exists) and direct-construction test fixtures |
| P14 | Signature = `(tool_name, _stable_tool_args_key(logged_args))` where the key is a sorted `(name, repr(value))` tuple; values whose repr exceeds 256 chars collapse to a blake2b-8 digest (`#…`). Collision safety: the previous call's full `logged_args` dict is cached and compared with `==` on **every** key match (equality on already-materialized dicts is a cheap memcmp; `json.dumps` allocations are gone), resetting the streak on mismatch |
| Guardrails | No behavior change to budget/breaker semantics, retry policy, or wire events; all latency-sensitive paths keep their existing caps |

### 1.3 Constraints

- Report generation must remain **fail-closed** and must never delay wave
  teardown: the post-drain gather is wrapped so a hanging task is cancelled by
  the existing `finally` logic.
- The id-cache must invalidate when a step re-enters a prior fork thread
  (`reuse_prior_thread`) after an external checkpoint restore — cache entries
  are keyed by thread id and dropped on `GraphInterrupt`/clarification resume
  where the checkpoint may have been mutated outside this process.
- `langfuse` tracing: report runs keep their existing trace attributes; moving
  the await does not change span nesting (tasks already run detached).
- No config changes; no wire/event schema changes.

---

## 2. Implementation Details

### 2.1 Drain-loop restructure (P11)

- `completion_report_tasks.pop(sid)` call removed from the done branch; the
  branch yields `res.step_result` / `StepClarificationPause` immediately and
  writes the ledger pair (IG-828) with `step_report=None`.
- After `completed + unknown_done == n_steps` (before `_update_prior_progress`):
  ```python
  for sid, report_task in completion_report_tasks.items():
      try:
          pair = await report_task
      except asyncio.CancelledError:
          raise
      except GraphInterrupt:
          raise  # a pause must never be swallowed by report gathering
      except Exception:
          logger.warning("Step completion report for %s failed; skipping", sid, ...)
          continue
      report, step_report = pair
      if step_report:
          self._backfill_step_report_ledger_row(sid, step_report)
      if report is not None:
          yield report
  ```
  A nested `finally` cancels still-pending report tasks if the consumer
  stops at a `yield report` (`GeneratorExit`).
- With IG-828's per-step ledger writes, the `step_report` backfill updates
  the already-recorded `LoopAIMessage` via the new
  `LedgerManager.set_step_report(step_id, step_report)`: it finds the most
  recent live `execute_step` AI row with a matching `step_id` and
  `step_report is None`, mutates the field, drops the entry's
  `model_dump` cache and bumps the revision (IG-829's memoization
  contract). The executor wrapper
  `_backfill_step_report_ledger_row` guards mock/None CEs and is
  best-effort — a failed backfill only drops the report detail.
- Exception/cancel paths unchanged: the wave `finally` is gated by a
  `drain_completed` flag set after the drain loop — on unwind (cancel,
  interrupt, `GeneratorExit`) it cancels outstanding report tasks exactly as
  before; on normal completion they survive for the post-drain gather.
- `wave_reports: dict[str, str]` is deleted (no remaining consumer).

### 2.2 Message-id cache (P12)

```python
self._thread_message_ids: dict[str, frozenset[str]] = {}
```

- `_checkpoint_message_ids_for_thread(thread_id)`: return cache value when
  present; otherwise `aget_state` once and store.
- Pre-stream call site goes through `_checkpoint_message_ids_for_dispatch`:
  it drops the thread's cached ids when
  `self._clarification_resume_answer_payload is not None` (clarification
  resume re-enters a checkpoint the graph runtime may have mutated via
  `Command(resume=...)`), then delegates to the cached read.
- Post-stream (3413 block): after the existing snapshot logic, the cache is
  **replaced** from the just-read state:
  `self._thread_message_ids[fork_thread_id] = collect_core_agent_message_ids(values["messages"])`.
  Replacement (not union) keeps the cache exact if the checkpoint shrank.
  If `can_read_graph_state` is False, the cache stays empty and behavior is
  unchanged.

### 2.3 Envelope caching (P13)

- `_execute_step_collecting_events` initializes `envelope = ""` before the
  try-block (failure paths that never composed one) and stores the composed
  envelope on `_ExecuteStepResult(envelope=envelope)` at all three returns;
  the pre-existing `primary_outcome["step_input"]` assignment keeps using
  the same string.
- `_append_step_ledger_pair` (IG-828) and `_build_step_report_pair_content`
  take the envelope from the result, falling back to recomposition only
  when `result.envelope` is empty — load-bearing for gather-failure slots
  (`raw` is an exception) and direct-construction test fixtures;
  `loop_state`-dependent recomposition is otherwise unnecessary because
  both consumers operate on the *same dispatch* the envelope was built for
  (re-dispatch builds a new result).

### 2.4 Signature hashing (P14)

- `last_tool_signature` is `(tool_name, args_key)` where `args_key` is
  built by the module-level `_stable_tool_args_key(logged_args)`: a
  tuple of `(name, repr(value))` pairs sorted by name; values whose repr
  exceeds 256 chars (`_ARG_KEY_HASH_CHARS`) collapse to a
  `#`-prefixed `hashlib.blake2b(repr, digest_size=8)` hex digest.
  Small-args calls (the vast majority) pay tuple construction only.
- `last_tool_args: dict | None` caches the previous call's full logged-args
  dict; on every key match it is compared with `==` (cheap memcmp on
  already-materialized values, no `json.dumps` allocation) and a mismatch
  resets the streak — ruling out digest collisions.
- `identical_repeat_count` logic unchanged; `hit_identical_repeat` semantics
  unchanged.

---

## 3. Testing

| Test file | Scope |
|---|---|
| `tests/unit/core/loop/engine/execute/test_report_after_drain.py` (new) | display report emitted after `StepExecutionRecord`; reports backfilled onto ledger rows; cancelled wave cancels report tasks without hanging; failing report skipped without breaking the wave |
| `tests/unit/core/loop/engine/execute/test_thread_message_id_cache.py` (new) | second dispatch on same thread performs no `aget_state` for ids (read counter); distinct threads read once each; clarification resume invalidates and re-seeds; no graph state → empty ids |
| `tests/unit/core/loop/engine/execute/test_envelope_reuse.py` (new) | ledger pair and report pair use the dispatch-time envelope byte-identically without recomposing; empty envelope falls back to recomposition (fixtures, gather-failure slots) |
| `tests/unit/core/loop/engine/execute/test_executor_identical_repeat_breaker.py` (update) | identical-call streak still trips on small and large (digest-collapsed) args; different large args do not trip; structural key stability (order-independence, type distinction, digest collapse) |
| `tests/unit/core/loop/orchestrator/stations/test_execute_steps_completion_report.py` (verified) | unchanged — existing assertions already tolerate the card arriving after `step_completed` |
| `tests/unit/core/loop/engine/execute/test_executor_clarification_pause_cost.py` (update) | non-paused step now asserts the pair is recorded with `step_report=None` and backfilled via `ledger.set_step_report` |

---

## 4. Coding Plan

**Total Tasks**: 5  **Estimated Files**: 1-2 modified + 4 new/updated test files

1. P11 drain restructure + post-drain gather (+ ledger `step_report` backfill).
2. P12 id cache + invalidation rules.
3. P13 envelope field + two consumer rewires.
4. P14 stable args key + breaker update.
5. Tests + `./scripts/verify_finally.sh`, Cleanse → Verify → Fix.

### Verification Checklist

- [x] Wave drain no longer stalls on fast-model report calls (events flow while reports pending)
- [x] Steady-state checkpoint reads per step reduced from 2 to 1 (read-counter tests)
- [x] Envelope composed exactly once per dispatch (patched-composer assertions)
- [x] Breaker trip behavior unchanged (same thresholds, same outcomes; large-args + key-stability tests)
- [x] Full unit suite green (3584 passed, 16 skipped); ruff format/lint clean; CHANGELOG entry added
