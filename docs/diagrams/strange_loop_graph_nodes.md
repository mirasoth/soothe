# StrangeLoop LangGraph Design

Canonical architecture view: [`strange_loop_stem.mmd`](strange_loop_stem.mmd)
(preprocess → DISPATCH ⇄ EXECUTE → RECONCILE → ROOT_EVAL → finalize).
Full-edge dumps from ``draw_mermaid()`` are an appendix for implementers —
regenerate with ``python scripts/visualize_strange_loop_graph.py``.

Orchestrator modules: [`orchestrator_modules.mmd`](orchestrator_modules.mmd).

Spec: [RFC-904](../../.platonic/specs/sloop/RFC-SLP-002-sloop-recursive-decomposition.md).
Legacy plan-spine stations (`gather_evidence` / `evaluate` / `generate_plan` /
`commit_plan` / `check_limits`) are removed from the live graph (IG-752).
The pre-loop `intake` node was removed by IG-SLP-010 (no intake
classification; every user input enters the loop).

## Graph entry (preprocess)

Every goal turn runs:

1. ``enter_loop`` — loop-graph entry; resolves a wired subagent from
   ``routing_classification`` / ``preferred_subagent`` (client-forced
   ``intake_scope`` or slash routing only) and sets graph flags
   (``intent_route``, ``interaction_mode``)
2. ``route_after_enter`` — branch from ``enter_loop``

## ``route_after_enter`` priority (RFC-904)

Evaluated in order; first match wins:

| Priority | Condition | Target | Notes |
|----------|-----------|--------|-------|
| 1 | ``intent_route == wired_subagent`` | ``delegate`` | Intake-only specialist → finalize / review / DISPATCH handoff |
| 2 | default | ``dispatch`` | Everything else; DISPATCH owns the root StepNode |

```mermaid
flowchart TD
    IOR[enter_loop] --> R{{route_after_enter}}
    R -->|wired_subagent| IWS[delegate]
    R -->|default| D[dispatch]
    D -->|ready| EX[execute]
    D -->|tree green| RE[root_eval]
    EX --> RP[record_progress]
    RP --> RC[reconcile]
    RC -->|more work| D
    RC -->|quiet| RE
    RE -->|done| F[finalize]
    RE -->|gap| D
```

## Stations (canonical IDs)

| Station | Stage | Notes |
|---------|-------|-------|
| `enter_loop` | preprocess | Loop-graph entry; wired-subagent resolution; graph flags |
| `dispatch` | decompose | Claim CE ready steps; loop budget; Approve grounding |
| `execute` | execute | CoreAgent thread wave |
| `record_progress` | execute | Persist wave outcomes |
| `reconcile` | decompose | Commit `decompose_task` proposals into CE StepDAG |
| `root_eval` | decompose | Tree-green → finalize, or gap re-dispatch |
| `finalize` | complete | Goal completion / synthesis |
| `plan_review` | complete | Plan-mode draft review (approve / reject / refine) |
| `await_user` | sidecar | Clarification park; resume → execute / DISPATCH / delegate / plan_review |
| `delegate` | sidecar | Wired intake subagent (e.g. planner Approve) |

Removed from the live graph (ledger dual-read / clarification resume only):
``gather_evidence``, ``evaluate``, ``generate_plan``, ``commit_plan``,
``check_limits``, ``intake``. Legacy clarification origins resume at
``dispatch``.

Registry: `soothe.sloop.orchestrator.stations`. Wire deliverable phases
`goal_completion` / `execute_step` remain unchanged (soothe-sdk contract).
