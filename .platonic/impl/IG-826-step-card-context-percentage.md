# Implementation Guide: Step-Card Context Percentage — Per-Step Occupancy + Dynamic Window

> Implementation guide for fixing the step-card `ctx N%` segment: the numerator becomes
> the step's own context occupancy (not loop-cumulative consumption) and the denominator
> becomes the model's advertised context window (not a static 200K), with per-step values
> plumbed through step lifecycle events so parallel steps no longer show one shared value.
>
> **Crate/Module**: `soothe/sloop/utils/context_window.py` (new),
> `soothe/sloop/engine/execute/{executor,context_window_manager,step_wave_types}.py`,
> `soothe/sloop/state/schemas.py`, `soothe/sloop/stations/execute/execute.py`,
> `soothe/events/catalog.py`, `soothe/runner/_runner_strange_loop.py`,
> `soothe/display/{transcript_types,card_binder}.py`,
> `soothe_cli/{display/card_binder,runtime/turn/events,tui/widgets/messages/cognition_step}.py`
> **Related IGs**: IG-761 (unified token estimation), IG-824 (step-completion card)
> **Language**: Python 3.11+ (no new dependencies)
> **Repos**: soothe monorepo (`packages/soothe`, `packages/soothe-cli`); `client/*` untouched

---

## 1. Overview

### 1.1 Bugs

1. **Wrong numerator.** `state.context_percentage_consumed` was derived from
   `state.total_tokens_used`, a *cumulative* per-hop sum across waves
   (`executor._aggregate_wave_metrics`). Re-sent context is counted again on every
   hop, so the value climbed monotonically and saturated at 100% via `min(1.0, …)`.
   A second writer (`ContextWindowManager.compact_checkpoint_inplace`) assigned the
   same field with *post-compaction occupancy* semantics, so one field carried two
   incompatible meanings.
2. **Wrong denominator.** The base was the static `agent.loop.context_window_limit`
   (default `200_000`) — never 300K, and never derived from the model. Models with a
   128K or 1M window were measured against 200K.
3. **Parallel steps showed one value.** The percentage lived on thread-level
   `LoopState`, and `step_started` / `step_retry` / `step_completed` relayed it verbatim,
   so every concurrently running step card rendered the same number.

### 1.2 Decisions

| Decision | Choice |
|---|---|
| Numerator | Per-step context **occupancy**: the last AI hop's reported prompt + completion (what the next hop must re-send); tokenizer estimate of the whole message list when no usage was reported |
| Denominator | `resolve_context_window_limit(config)`: an explicitly configured `agent.loop.context_window_limit` wins; otherwise the smallest window advertised by the execute-role models via `litellm.get_model_info`; otherwise the configured value |
| Per-step plumbing | New `StepExecutionRecord.context_occupancy_tokens` / `.context_percentage_consumed`; `step_completed` and `step_retry` carry the step's own value |
| `step_started` | Carries no percentage — a step has no own context before it runs |
| Thread-level field | `LoopState.context_percentage_consumed` **removed** (dead once events are per-step); `total_tokens_used` stays as cumulative consumption |
| Compaction | `ContextWindowManager` unified on the same occupancy + limit helpers; its now-dead `state` parameter removed |

### 1.3 Constraints

- `client/*` submodules are not edited; host `transcript_types.py` / `card_binder.py`
  changes stay wire-compatible (`step_context_pct` keeps its name and 0..1 range).
- Wire golden fixture is unchanged (card shape untouched).
- No keyword/regex heuristics; litellm lookup is `lru_cache`d and failure-tolerant
  (unmapped models fall back to the configured limit).

---

## 2. Data Contract

| Layer | Field | Type / Default |
|---|---|---|
| `StepExecutionRecord` | `context_occupancy_tokens` | `int = 0` |
| `StepExecutionRecord` | `context_percentage_consumed` | `float = 0.0` (0..1) |
| `StepRetryNotice` | `context_percentage_consumed` | `float = 0.0` (failed attempt's own value) |
| `StrangeLoopStepCompletedEvent` / `StrangeLoopStepRetryEvent` | `context_percentage_consumed` | `float = 0.0` |
| `StrangeLoopStepStartedEvent` | — | field removed |
| `MessageData` (STEP_PROGRESS) | `step_context_pct` | `float \| None = None` (unchanged) |

## 3. Data Flow

1. `_execute_step_collecting_events` measures its own `messages` via
   `Executor._step_context_metrics` → `(occupancy_tokens, percentage)` and stores both
   on the returned `StepExecutionRecord` (success and failure paths).
2. `_run_parallel_step` copies the failed attempt's percentage onto `StepRetryNotice`.
3. The execute station emits `step_completed` from `result.context_percentage_consumed`
   and `step_retry` from `item.context_percentage_consumed`; `step_started` emits no
   percentage.
4. The runner maps both events onto the typed catalog events; card binders read
   `context_percentage_consumed` into `step_context_pct`; the live TUI applies it on
   `step_completed` (before `set_complete`, while the card still repaints).

## 4. Testing

- `tests/unit/core/loop/utils/test_context_window.py` — last-hop-wins, response-metadata
  usage, estimate path, saturation guards, explicit-vs-dynamic limit resolution.
- `test_context_window_manager.py` — occupancy-based checkpoint measurement, dropped
  `state` parameter.
- `test_executor_wave_metrics.py` / `test_token_usage_breakdown.py` — no longer assert
  the removed thread-level field.
- `test_strange_loop_step_events_step_id.py` / `test_card_binder_step_retry.py` —
  `step_started` carries no percentage; completion/retry still relay it.
