# IG-SLP-016: Plan execution fidelity and cost (refinement evidence, plan grounding reach, retry classification)

## Context

Measured incident (loop `01a22a4e-f7e8-7431-9dbd-61583fcfbe7a`, 2026-11-30, chirpy
workspace): the full goal → plan → refine → execute chain ran with five concrete
defects/waste sinks. Numbers from `runner.log`:

| # | Defect | Measured cost |
|---|--------|---------------|
| 1 | Plan **refinement** re-synthesis ran with `evidence_msgs=0` — the 15-min research ledger (1.47M tokens) was not projected; the LLM saw only the 8K prior plan + one feedback line and regenerated the whole plan from scratch | 1 wasted full re-synthesis (58 s); revision quality hostage to prior-plan self-containment |
| 2 | Plan-mode agent ended its final message without the `## Plan:` marker → `PlanModeReview` fell back to a full synthesis pass | 1 extra LLM synthesis call per plan-mode goal when the addendum is ignored |
| 3 | Decomposed sub-step executors receive only their `full_description`; the approved plan body is grounded onto the root `full_description` only, and the state fields are consumed at grounding — sub-steps cannot recover plan details their description omitted | silent information narrowing for every sub-step |
| 4 | litellm `InternalServerError` wrapping a deterministic SDK `TypeError` (openai `_httpx2.normalize_httpx_timeout`: `isinstance(value, module.Timeout)` with `module.Timeout` not a type) is classified `"execution"` → the executor re-ran the whole step 4+ times | each retry replays the step (~250K tokens); 4/6 attempts burned on a crash that cannot heal |
| 5 | Every step retry attempt re-binds the decompose runtime → fresh `JevStepState` → the t=0 finish-vs-split classifier re-runs on an identical trajectory | ~30 classifier calls in one loop were untrusted/below-bar verdicts that changed nothing |
| 6 | Plan/ask mode re-executes `_strip_decompose_tool` per model hop and logs `stripped decompose_task for plan mode (tools=8→8)` every hop (a no-op strip) | 31 log lines/loop; per-hop list rebuild |
| 7 | `plan_decision` reports `total_steps=len(decision.steps)` (root + claimed only); dependency-blocked steps are invisible — reconcile committed 4 steps, TUI showed "Plan: 2 steps (cumulative: 3 total)" | user-facing plan size understated |
| 8 | A goal cancelled mid-first-wave produced `goal_interrupted marker skipped (no execute evidence)` despite 85+ tool calls — the digest only counts closed-step rows and `execute_step` AI ledger rows, both of which do not exist before the first step closes | user's pre-cancel work context lost; resume re-researches from zero |

## Design

Eight independently landable changes; all land here.

### 1 — Refinement carries ledger evidence (minus the stale plan body)

`plan_synthesizer.synthesize_plan` refinement branch projects the synthesis
ledger (`kind="synthesis"` — execute_step rows of the current segment) and
prepends it to the refinement trigger. The historical reason for skipping the
projection (re-injecting the plan body anchors the model on the stale plan) is
preserved by dropping any projected message whose text contains the
`## Plan:` title marker — that is exactly the plan-mode step's final row that
produced the draft. Projection failures are swallowed (best-effort evidence);
with no evidence the message list is identical to today's behavior.

### 2 — Hard `## Plan:` final-message requirement in the plan-mode addendum

`plan_mode_addendum.xml` gains an explicit hard requirement in its output
discipline section: the LAST message must be the plan document starting with
the `## Plan: <title>` line; ending with narration forces an extra synthesis
pass. Wording only — no code change.

### 3 — Approved-plan path reference on sub-step envelopes

- `grounding.py`: new `peek_approved_plan_path` (path only, no disk reload)
  and `approved_plan_reference_body(path)`.
- `dispatch._ground_root_with_approved_plan`: after grounding, clear only
  `approved_plan_markdown`; keep `approved_plan_path` on `loop_state`
  (new `consume_approved_plan_body_from_state`).
- `executor._compose_execute_step_envelope`: read the state fields directly
  (no disk reload) — body present ⇒ full `APPROVED PLAN` section as before;
  body absent but path present ⇒ compact `APPROVED PLAN` reference section
  (`path: …` + one-line hint to read the file).
- `user_message.build_execute_step_message`: renders the reference section
  when only the path is available.

The full body is never re-injected per sub-step; executors gain a durable
pointer instead.

### 4 — Deterministic SDK crashes are non-retryable

`executor._classify_error_severity` walks the exception chain
(`__cause__`/`__context__`) and returns `"fatal"` when a `TypeError` is found:
a Python-side type error inside the SDK stack (e.g. the openai httpx2 timeout
shim) reproduces identically on retry, so burning step attempts cannot heal
it. Rate-limit/timeout classifications are unchanged.

### 5 — JEV verdict seeds step retry attempts

`LoopState.step_jev_verdicts: dict[str, str]` persists each step's final
finish-vs-split verdict (written by the executor before the decompose runtime
resets). `bind_decompose_runtime` gains `verdict_seed`: a retry attempt seeds
its fresh `JevStepState` as pre-evaluated, so the t=0 classifier does not
re-run on an identical tool trajectory. Re-check milestones still clear
`evaluated` and re-run the classifier with fresh tool evidence. No
module-level memo (step ids alone are not a safe key across goals/tests).

### 6 — Plan/ask strip logging is once-per-(mode, step)

The per-hop strip itself is kept (tool surfaces are rebuilt per hop), but the
debug log is gated by a `(mode, step_id)` memo mirroring
`_INJECTION_LOGGED_STEPS`.

### 7 — `plan_decision.total_steps` counts the actionable DAG

`dispatch.DispatchNode.process` reports
`total_steps = open_step_count(goal)` where actionable = status in
(`pending`, `active`, `failed`); decomposed parents / completed /
superseded / skipped nodes are excluded. `done_steps` semantics unchanged.

### 8 — In-flight todo list as interrupt evidence

- `LoopState.step_todo_snapshots: dict[str, list[dict]]` — latest
  `write_todos` payload per step.
- `_StreamCollectChunk` carries `latest_todos`; `_stream_and_collect`
  captures the step-level `write_todos` args; `_execute_step_collecting_events`
  writes them onto `loop_state`.
- `goal_interrupt_record._build_interrupted_digest` renders the most recent
  non-empty snapshot as an "In-flight todo list" section and treats its
  presence as execute evidence, so a mid-first-wave cancel still produces the
  `goal_interrupted` marker.

## Cost model

- (1) removes a full re-synthesis call per refinement round and restores
  research grounding for the revision.
- (2) removes one synthesis call per plan-mode goal whose agent ignored the
  addendum.
- (4) removes N−1 whole-step replays per deterministic SDK crash (be7a: 3+).
- (5) removes one classifier call per retry attempt (be7a: 4) plus the
  t=0 call on any same-id re-bind.
- (3)/(6)/(7)/(8) are correctness/observability with negligible cost (one
  path line per sub-step envelope; one dict field on state).

## Tests

- `test_plan_synthesizer_refinement_evidence.py`: refinement prepends ledger
  evidence; plan-shaped rows are dropped; projection failure degrades to the
  previous message list.
- `test_decompose_middleware.py` (additions): a `verdict_seed` pre-evaluates
  the fresh JEV state (no classifier call at t=0); strip log emitted once per
  (mode, step).
- `test_decompose_runtime.py` additions: `bind_decompose_runtime(verdict_seed=...)`
  seeds `JevStepState(verdict=..., evaluated=True)`.
- `test_error_severity.py` (executor classification): `TypeError` anywhere in
  the exception chain → `"fatal"`; plain `InternalServerError` without one →
  `"execution"`.
- `test_goal_interrupt_record.py` (additions): todo-only evidence writes the
  marker; empty snapshots keep the skip path.
- `test_dispatch_reconcile.py` (additions): `open_step_count` counts
  pending/active/failed and excludes decomposed/completed/superseded/skipped.
- `test_user_message_approved_plan.py`: path-only envelope renders the
  reference section; body present keeps the full section.
