# IG-821: Lookup convergence guidance (soft thresholds for read-only lookups)

## Context

Execute steps accumulate tool calls because every read-only lookup (`ls`,
`glob`, `grep`, `read_file`) is one model round trip, and nothing bounds the
*decision* to make another one. What exists today is either post-hoc or hard:

| Mechanism | Location | Behavior |
|-----------|----------|----------|
| Per-step tool budget | `executor.py` Act stream | Hard stop at `max_tool_calls_per_step` (default 500); the step ends with partial results and no wrap-up |
| Identical-repeat breaker | `executor.py` Act stream | Hard stop after N consecutive identical calls |
| Lookup cache / dedup / search batching | soothe-nano `ToolOptimizationMiddleware`, `ReadCoalescingMiddleware` | Cheaper or blocked calls, only after the model already decided to call |
| Parallel-call guide | soothe-nano system prompt | Static advice; no trigger |
| `THREAD_POLICY` "~5 search/read calls then act" | `thread_policy_system.xml` | Static advice keyed on a *mutating* action; it does not fit investigation steps, whose deliverable is the answer |

Two waste patterns are visible in traces and are not addressed by any of the
above:

1. **Serial lookup waves** — consecutive model responses that each make one
   `read_file` (or one `grep`) for a different target. The calls are
   independent, so they could have been one response.
2. **Open-ended probing** — a step keeps issuing novel lookups long after the
   evidence suffices, because no signal tells the model it has crossed from
   "gathering" into "grinding".

## Design

One host middleware, `LookupGuidanceMiddleware`
(`soothe/sloop/middleware/lookup_guidance.py`), registered last in
`AgentBuilder._host_middleware_suffix`. It appends a short system-prompt hint
on the model call that follows a trigger. It never blocks, rejects, or stops a
tool call.

### Stateless trail

On every model call the middleware derives a `LookupTrail` from
`request.messages`:

- **Step boundary**: the last `HumanMessage` (the execute-step envelope). Only
  model responses after it are counted, so predecessor-step history replayed
  onto the thread does not inflate the count. Context is copied per LangGraph
  hop, so a ContextVar counter written in the tool node would not reach the
  model node (the lesson recorded in `decompose/runtime.py`); reading the
  message history avoids per-hop state entirely.
- **Waves**: each `AIMessage` with tool calls is one wave. For a wave the
  trail records the number of lookup calls and, when the wave made exactly one
  call and it was a lookup, that tool's name.
- **`lookups`**: lookup calls in the step so far. **`settled_lookups`**: the
  same count excluding the latest wave.
- **`serial_streak`**: trailing waves that each made one lookup call, all with
  the same tool. A wave that batches lookups, mixes tools, or changes tool
  ends the streak.

### Triggers

- **Convergence hint** — fires when `lookups // threshold` exceeds
  `settled_lookups // threshold`, i.e. on the model call right after the count
  crosses a multiple of `agent.loop.lookup_convergence_threshold`, and again
  at each further multiple. The hint states the count and asks for one batched
  round of any remaining independent lookups followed by a conclusion.
- **Serial-wave hint** — fires while `serial_streak` is at least
  `agent.loop.lookup_serial_wave_streak`. The hint distinguishes a real
  dependency chain (search → read its hits) from independent lookups. It stays
  on every hop while the streak lasts; the first batched or mixed wave clears
  it.

`run_command` is not counted: whether a shell command is read-only cannot be
decided structurally, and keyword inspection of command text is disallowed.

### Scope

Eval steps are exempt (`SOOTHE_EVAL_STEP_ID_KEY`); the coverage-audit policy
already caps their tool use. All other threads (agent, plan, ask) receive the
hints, since investigation happens in every mode.

### Config

Two fields on `StrangeLoopConfig`, next to `max_tool_calls_per_step`:

| Field | Default | Bounds | Meaning |
|-------|---------|--------|---------|
| `agent.loop.lookup_convergence_threshold` | 15 | 0–500 | Lookup count multiple at which the convergence hint fires; 0 disables |
| `agent.loop.lookup_serial_wave_streak` | 3 | 0–50 | Trailing single-lookup same-tool waves that trigger the batching hint; 0 disables |

## Cost model

- No extra model calls and no tool calls: both hints are appended to the
  system message of a model call that was already going to happen.
- Prompt cache: a hint is appended at the end of the system message, so the
  cached prefix is untouched. The serial-wave hint is constant text. The
  convergence hint embeds the count and appears only on the hops where it
  fires.
- The per-hop trail walk is linear in the number of model responses in the
  step.

## Defaults and open questions

The defaults (15, 3) are provisional: they are set from the shape of the
mechanism, not from a measured distribution of lookups per step. Before
tuning, read `search_calls_total` / `evidence_reads_total` already recorded
per step by the executor. Open: whether investigation steps should get a
different threshold from implementation steps — `StepKind` has no
investigation kind today, so there is nothing to key on.

## Tests

`packages/soothe/tests/unit/sloop/middleware/test_lookup_guidance.py`:

- `lookup_trail`: counts lookups only; ignores history before the step
  message; excludes the latest wave from `settled_lookups`; the streak
  requires single, same-tool lookup waves (batched, mixed, and tool-change
  waves end it).
- Serial-wave hint at 3 waves, not at 2, not on a grep → read_file chain,
  cleared by a batched wave, raised by config.
- Convergence hint fires at the threshold, not before or between multiples,
  again at the next multiple; both hints can fire together in order.
- Zero thresholds disable both hints; missing loop config falls back to the
  defaults; Eval threads are exempt; block-form system content receives a new
  text block; the middleware is in the host suffix.
