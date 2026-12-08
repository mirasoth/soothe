# IG-832: Executor hygiene — budget accounting, shared-sink isolation, failure-classification convergence, structural split

> Implementation guide for the remaining executor findings: budget accounting
> asymmetry, parallel-eval shared mutable sinks, budget-cut dangling tool-call
> diagnostics, the near-dead retry exception branch, failure-classification
> convergence, the English-keyword progress heuristic, and the structural
> split of the 4600-line executor god-file.
>
> **Crate/Module**: `soothe/sloop/engine/execute/executor.py`,
> `soothe/sloop/engine/execute/{step_wave_types,step_failure,stream_budget}.py` (new),
> `soothe/sloop/engine/execute/step_predecessor_context.py` (read-only)
> **Source**: step-execution chain review (2026-12-08), findings B6/B7/B8/B10,
> optimizations O15/O18/O19
> **Related IGs**: IG-822 (tiered tool budget — accounting semantics this IG
> extends), IG-825 (clarification pause termination), IG-828/IG-830/IG-831
> (companion refactors), IG-833 (function naming pass over the split result),
> code-style.md rule 9 (no keyword heuristics),
> development-process.md rule 19 (dead code removal)
> **Language**: Python 3.11+ (no new dependencies)
> **Repos**: soothe monorepo, `packages/soothe` only

---

## 1. Overview

### 1.1 Problems

- **B6 — budget accounting asymmetry.** `_ActStreamBudget.tool_call_count`
  counts only main-graph `ToolMessage`s (`_aggregate_tool_message`,
  executor.py:4030/4138); subgraph tool results are tallied separately
  (`subgraph_tool_call_count`) but never count against the per-step budget.
  The cumulative draw-down (`step_tool_calls_spent`, 3697-3699) has the same
  blind spot. A step that delegates heavy work to `task` subagents consumes a
  fraction of its configured tier while wall-clock and token cost far exceed
  it. Counter-argument on record: subagent fan-out is already capped by
  `max_subagent_tasks_per_wave`; counting subgraph tools would couple the
  main budget to subagent implementation depth.
- **B7 — budget-cut dangling tool calls.** When the tool budget trips
  (`executor.py:4141-4147`) the Act stream is abandoned; the last AIMessage on
  the CoreAgent checkpoint can carry `tool_calls` with no matching
  `ToolMessage`. The identical-repeat breaker exists precisely because resume
  re-emits the same call, but nothing records *which* tool calls were cut —
  diagnosis relies on inference.
- **B8 — parallel-eval shared mutable sinks.** `self.coverage_verdicts`,
  `self.coverage_clarifications` and `self.decompose_proposals` are Executor
  instance lists fed by `bind_decompose_runtime` per step
  (executor.py:2983-2992). Two eval steps in one parallel wave would
  cross-contaminate verdicts (`coverage_verdicts[-1]` last-wins at 3635) and
  proposals (text recovery appends at 3621). No assertion currently pins eval
  steps to exclusive waves.
- **B10 — near-dead retry branch.** `_run_parallel_step`'s
  `except Exception` (2501-2505) is almost unreachable:
  `_execute_step_collecting_events` converts `Exception` into a failed
  `_ExecuteStepResult` (3786-3877); only exceptions raised outside its `try`
  body or non-`Exception` `BaseException`s escape.
- **O18 — failure classification in three places.** Severity is classified at
  executor level (`_classify_error_severity`, 3845), parallel-consumer level
  (2635, for escaped exceptions), and again at station level
  (`execute.py:1136`, `error_type == "fatal"` routing). The parallel layer can
  disagree with the executor for the same failure.
- **O19 — keyword heuristic.** `_PROGRESS_HINT_KEYWORDS` /
  `_excerpt_has_progress_signal` (executor.py:2263-2291) detect "progress" via
  English keywords plus a `"|"` glyph — an English-keyword heuristic in
  conflict with rule 9, and inconsistent with the codebase's stated
  "language-independent semantic signal" standard elsewhere.
- **O15 — god file.** `executor.py` is 4607 lines carrying budgets, four
  breaker families, retries, continuation, ledger resolution, projection
  assembly and reporting in one class.

### 1.2 Decisions

| Decision | Choice |
|---|---|
| B6 | Subgraph tool results **count toward the per-step budget**: namespaced `ToolMessage`s are routed through the same `_aggregate_tool_message` with `from_subgraph=True`; `budget.tool_call_count` counts main + subgraph when the new config knob is on. Config knob `agent.loop.tool_budget_count_subgraph: bool = True` permits the documented per-goal exemption for delegation-heavy plans. `step_tool_calls_spent` draws down identically (main + subgraph when on). Behavioral gates preserved inside the aggregator for `from_subgraph=True`: subgraph `task` results skip payload append and delegate-final capture (the delegate-scan loop keeps owning subgraph task finals — it sees provider ids while the aggregator sees rewritten unified ids, so both capturing would double-count), and `_maybe_cap_subagent_tasks` stays main-only. **Sanctioned semantic change**: subgraph tool outcomes now enter `outcomes`, so subgraph errors participate in the `all_tool_outcomes_failed` step-success gate and appear in report heads; previously they were invisible |
| B7 | On any collector stop (budget trip / identical-repeat trip / no-progress watchdog), the collector snapshots unanswered tool-call ids onto `budget.cut_pending_tool_calls`; `_execute_step_collecting_events` attaches `primary_outcome["budget_cut_pending_tool_calls"] = ids[-16:]` and logs a warning naming the step and ids. Tracking: AIMessage `tool_call` ids seen since the last answering `ToolMessage`, cleared per answering ToolMessage. No resume-semantics change (nano recovery stays authoritative) |
| B8 | Per-step sinks: `_execute_step_collecting_events` binds **step-scoped lists** (`step_proposals`, `step_verdicts`, `step_clarifications`) into `bind_decompose_runtime`; the verdict is read into `primary_outcome["coverage_verdict"]` from the step-local list (executor-level `self.coverage_verdicts` is deleted); the RFC-905 text recovery checks the step-local proposals list. The step coroutine drains `step_proposals` / `step_clarifications` into the executor-level `self.decompose_proposals` / `self.coverage_clarifications` in its `finally` — the station and reconcile keep draining those executor lists unchanged, but only step coroutines ever append (serialized by construction: `list.extend` from one event loop). Add a debug-level warning when a wave chunk contains >1 `kind == "eval"` step |
| B10 | The raw-`Exception` handler in `_run_parallel_step` is **reduced to a single-attempt sentinel producer**: it logs, enqueues `_ParallelStepDone(sid, exc)` and returns. Deleting it outright would hang the wave — the drain loop blocks on `live_queue.get()` until `n_steps` sentinels arrive, and a task dying without a sentinel never releases it; the finally-gather only reaps after the loop. The near-dead retry loop for raw escapes is what gets deleted (the step collector already implements dispatch retries for in-stream exceptions; raw escapes are outside-try config/programming errors where retrying is noise). `CancelledError` / `GraphInterrupt` handlers unchanged |
| O18 | `StepExecutionRecord.error_type` becomes the single authority: `_classify_error_severity` moves to the new `step_failure.py` as `classify_error_severity` (with `failure_mode_signature` and `extract_error_message`); the step collector is the only classification call site. The parallel consumer's escaped-slot placeholder assigns `error_type="fatal"` directly (no executor classification exists for raw escapes; tool-network timeouts are already converted to failed records by the collector). The station **already** reads `record.error_type` verbatim (`execute.py`: `error_type == "fatal"` routing, pass-through at the StepNode build) — no station change needed |
| O19 | Replace keyword matching with structural signals only: drop `_PROGRESS_HINT_KEYWORDS`, `_PROGRESS_HINT_GLYPHS`, `_STRUCTURED_PROGRESS_KEYS`, and `_excerpt_has_progress_signal`; `_derive_progress_hint` keeps its four-level output computed from counts: `low` when failures exist, `none` when no tools and no excerpts, `high` when both tool calls and excerpts exist, `medium` otherwise. `PriorProgressDigest` schema unchanged |
| O15 | Split into three collaborators (final state after IG-828/830/831 land): `step_failure.py` — `classify_error_severity`, `failure_mode_signature`, `extract_error_message`; the network predicates (`is_recoverable_tool_network_error`, `format_tool_network_error`) already live in `sloop/utils/network_errors.py` and stay there (imported, not moved — one home). `stream_budget.py` — `_ActStreamBudget` (moved from `step_wave_types.py`), identical-repeat constants (`_IDENTICAL_REPEAT_EXEMPT`, `_ARG_KEY_HASH_CHARS`, `_stable_tool_args_key`), budget-cap helpers. `executor.py` retains dispatch/orchestration only. No public API changes; helpers move with their tests |

### 1.3 Constraints

- Budget semantics change (B6) is config-gated with default **on**; ops can
  restore pre-change behavior with `tool_budget_count_subgraph: false`. Config
  sync (rule 2): `config/models.py` + `config/develop` / `config/production` /
  daemon nano template check.
- `StepExecutionRecord.error_type` Literal unchanged; only assignment sites
  consolidate.
- Sink refactor (B8) must preserve the `bind_decompose_runtime` context-var
  contract consumed by `DecomposeTaskMiddleware`; only the storage objects'
  scope changes.
- The structural split (O15) is mechanical: move functions with their module
  constants, keep import surface minimal, delete orphaned helpers (rule 19),
  no behavior rewrites in the same change.
- Tests live under `packages/soothe/tests/unit/core/loop/engine/execute/`.

---

## 2. Implementation Details

### 2.1 Budget accounting (B6)

- The subgraph loop's per-message body (id rewriting, placeholder updates,
  debug logs) stays; the counting/aggregation moves into
  `_aggregate_tool_message(rewritten_tm, from_subgraph=True)`. The loop
  rewrites the provider id to the unified id first (as today), then calls
  the aggregator, which handles: `messages.append`, payload lines (skipped
  for `task`), outcome metadata, search/evidence counters, breaker
  signature tracking, and the budget check.
- **Pre-existing double-count bug found during implementation (fixed in
  this change)**: execute-namespace `ToolMessage`s arriving in tuple form
  `(ns, "messages", (tm, meta))` were processed twice — once by the tuple
  path (main-graph aggregation via `_aggregate_tool_message(modified_msg)`)
  and again by the namespaced loop (subgraph count + a second
  `messages.append`), inflating token metrics and subgraph counts. Fix: the
  tuple path records `id(modified_msg)` into a per-chunk
  `tuple_aggregated_tool_msgs` set; the namespaced loop `continue`s on
  members. Identity is reliable because `emit_chunk` (which the namespaced
  walk iterates) carries `modified_msg` after promotion.
- `from_subgraph=True` gates: increment `subgraph_tool_call_count` (not
  `tool_call_count`); skip `_maybe_cap_subagent_tasks`; skip delegate-final
  capture (the delegate-scan loop owns subgraph task finals); skip payload
  for `task` names.
- Budget check becomes
  `budget.tool_call_count = tool_call_count + (subgraph_tool_call_count if self._tool_budget_counts_subgraph() else 0)`
  before the cap comparison. `_max_tool_calls_per_step` unchanged.
- Cumulative draw-down at the step-success site uses
  `main_tool_call_count + subgraph_tool_call_count` when the knob is on
  (main-only when off).
- Test-harness note: the CoreAgent stream is consumed from a separate
  asyncio task (`GraphStreamChunkReader._ensure_pending`), so test streams
  must mutate the tool-args registry **in place** — re-initializing it
  inside a scripted stream lands in the task-local context copy and never
  reaches the collector's lookups.

### 2.2 Budget-cut diagnostics (B7)

- `_ActStreamBudget` gains `cut_pending_tool_calls: list[str]`.
- The collector maintains `pending_tool_call_ids` (ordered, deduped): ids
  from AIMessage `tool_calls`/`tool_call_chunks` seen since the last
  answering `ToolMessage`; each answering `ToolMessage` (main or subgraph
  path) removes its id. The three stop sites (budget trip, repeat trip,
  watchdog raise) snapshot `budget.cut_pending_tool_calls = pending[-16:]`.
- `_execute_step_collecting_events` attaches
  `primary_outcome["budget_cut_pending_tool_calls"]` when the snapshot is
  non-empty (success and failure record paths) and logs one warning naming
  the step and ids.

### 2.3 Step-scoped sinks (B8)

- `_execute_step_collecting_events` creates
  `step_proposals: list, step_verdicts: list, step_clarifications: list`
  before the try-block and passes them to `bind_decompose_runtime(...)`; the
  bind moves from its current site into the same call (sinks become
  step-local).
- Verdict consumption (`primary_outcome["coverage_verdict"]`) and RFC-905
  text recovery (`not step_proposals` guard, recovered proposals extend the
  step-local list) read the step-local lists.
- The step coroutine's `finally` drains step-local lists into
  `self.decompose_proposals` / `self.coverage_clarifications` (executor-level
  merge targets the station/reconcile already drain); `self.coverage_verdicts`
  is deleted.
- Eval-wave scheduler check: `_execute_parallel_waves` logs one debug
  warning when a wave chunk contains more than one `kind == "eval"` step.

### 2.4 Retry-branch removal (B10) + classification convergence (O18)

- The raw-`Exception` handler in `_run_parallel_step` enqueues the sentinel
  immediately (log + `_ParallelStepDone(sid, exc)` + return); its retry loop
  and `error_preview` plumbing are deleted. Record-based retry semantics
  are untouched.
- `step_failure.py` houses `classify_error_severity`, `failure_mode_signature`,
  `extract_error_message`; it imports the network predicates from
  `sloop/utils/network_errors.py` (their existing home). The step collector
  calls `classify_error_severity` at its failure-record sites; the parallel
  consumer's escaped-slot placeholder assigns `error_type="fatal"` directly,
  documented as the wave-gather placeholder severity.
- Station routing: verified already `record.error_type`-verbatim — no
  change.

### 2.5 Progress hint de-heuristic (O19)

- `_excerpt_has_progress_signal`, `_PROGRESS_HINT_KEYWORDS`,
  `_PROGRESS_HINT_GLYPHS`, `_STRUCTURED_PROGRESS_KEYS` deleted.
- `_derive_progress_hint`: `low` on failures, `none` when no tool calls and
  no excerpts, `high` when both exist, `medium` otherwise — counts only.
  `PriorProgressDigest` schema unchanged.

### 2.6 Structural split (O15)

- `stream_budget.py`: `_ActStreamBudget` (moved from `step_wave_types.py`),
  identical-repeat constants (`_IDENTICAL_REPEAT_EXEMPT`,
  `_ARG_KEY_HASH_CHARS`, `_stable_tool_args_key`), the budget-cap helper.
- `step_failure.py`: classification/signature/error-text family.
- Executor keeps: `execute`, wave orchestration, `_execute_step_collecting_events`
  (shrunk by IG-830/831 extractions), envelope composition, projection
  assembly, ledger pair construction.

---

## 3. Testing

| Test file | Scope |
|---|---|
| `tests/unit/core/loop/engine/execute/test_budget_subgraph_accounting.py` (new) | subgraph tool results increment the budget; config-off path restores main-only counting; cumulative draw-down includes subgraph spend |
| `tests/unit/core/loop/engine/execute/test_budget_cut_diagnostics.py` (new) | outcome records pending tool-call ids on budget trip / repeat trip / watchdog; answering ToolMessages clear them |
| `tests/unit/core/loop/engine/execute/test_eval_sink_isolation.py` (new) | two sequential eval steps: verdicts/proposals never cross; parallel double-eval wave logs the scheduler warning |
| `tests/unit/core/loop/engine/execute/test_executor_step_retry.py` (update) | escaped raw exception produces placeholder pair + failed record with `error_type="fatal"`; record-based retry counts unchanged |
| `tests/unit/core/loop/engine/execute/test_failure_classification.py` (new) | single classifier in `step_failure.py`; wave-gather placeholder is "fatal"; station routing reads `error_type` verbatim |
| `tests/unit/core/loop/engine/execute/test_progress_hint_structural.py` (new) | hint levels from counts only; `_excerpt_has_progress_signal` gone (rule 9) |
| existing executor tests | mechanical-split import updates; all suites unchanged behaviorally |

---

## 4. Coding Plan

**Total Tasks**: 6  **Estimated Files**: 2-3 modified + 2 new modules + 6 test files

1. B6 budget accounting + config knob + config sync.
2. B7 pending-tool-call diagnostics.
3. B8 step-scoped sinks + scheduler warning.
4. B10 + O18: retry-branch deletion, `step_failure.py`, classification convergence.
5. O19 structural progress hint.
6. O15 `stream_budget.py` split; tests; `./scripts/verify_finally.sh`;
   Cleanse → Verify → Fix (per-change dead-code removal per rule 19).

### Verification Checklist

- [x] Delegation-heavy step consumes budget proportional to total tool traffic (main + subgraph)
- [x] Budget-cut outcome names the pending tool calls it abandoned
- [x] No cross-step verdict/proposal contamination possible by construction
- [x] Exactly one error-severity classifier; station routing reads `error_type` verbatim
- [x] No English-keyword heuristics in the progress path (rule 9)
- [ ] `executor.py` reduced; split modules carry their tests; vulture clean
- [ ] `./scripts/verify_finally.sh` green; CHANGELOG entry added
