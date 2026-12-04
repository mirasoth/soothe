# IG-822: Tiered per-step tool budget

## Context

The per-step tool budget is one scalar, `agent.loop.max_tool_calls_per_step`
(default 500). A cap that high never fires on a step that is meant to be a
single focused deliverable, so a step can keep issuing lookups and edits until
the model decides on its own that it is done. Lowering the scalar is not an
answer either: it would truncate the few steps that legitimately need many
calls.

Steps already carry the signal needed to tell the two apart. `StepAction`
has `task_complexity` (set by the decompose proposal or the dispatch root),
and the loop has the goal-level `routing_classification.task_complexity`
forced by the client's `intake_scope`. Nothing consumes either for budgets.

## Design

### Resolution

`Executor._max_tool_calls_per_step(step, loop_state)` resolves the step's
complexity label in order:

1. `step.task_complexity`, when it is a known `TaskComplexity` value.
2. Otherwise `loop_state.routing_classification.task_complexity` (object or
   dict form).
3. Otherwise no label — the step uses `agent.loop.max_tool_calls_per_step`.

A known label looks up `agent.loop.tool_call_budget_by_complexity`; a label
the mapping does not contain also falls back to the scalar.

### Config

| Field | Default | Meaning |
|-------|---------|---------|
| `agent.loop.max_tool_calls_per_step` | 500 | Cap for a step with no known complexity |
| `agent.loop.tool_call_budget_by_complexity` | `minimal: 25`, `simple: 75`, `complex: 300` | Cap per known complexity; 0 = unlimited |

`tool_call_budget_by_complexity` is merged over the defaults, so a partial
override keeps the other tiers. Keys must be `minimal`, `simple`, or `complex`
(case-insensitive) and values must be within 0–10,000.

### Why complex is not the largest multiple

A complex step is expected to fan out through `decompose_task` rather than run
long; the decompose middleware nudges it to do so. Its cap is headroom for the
case where it does not decompose, not a license to spend more calls.

### What reaching the cap does

Unchanged: the Act stream stops with the partial results collected so far,
the step record carries `hit_tool_budget`, and a guided retry re-enters the
same thread with a fresh cap. The tier only changes where that stop happens.

## Defaults and open questions

The three caps are provisional and are not derived from a measured
distribution of `tool_call_count` per step. 75 for a simple step is set well
above the lookup convergence hint (15 lookups) so a step that heeds the hint
finishes before the cap. Open: whether Eval steps should share the tier of the
step they verify instead of resolving their own complexity.

## Tests

`tests/unit/core/loop/engine/execute/test_executor_tool_budget.py`:

- Each known label picks its tier; no config behaves like the default config.
- A step without its own label falls back to the goal-level one; the step's
  own label wins over the goal's; the goal-level value is accepted in dict
  form.
- A partial override keeps the other defaults; 0 means unlimited; an unknown
  label uses the scalar.
- An execute wave stops at the tier cap and records `hit_tool_budget`.

`tests/unit/config/test_config.py`: defaults, partial override, rejected keys
and out-of-range values.
