# IG-840: Evidence-driven coverage gate — one chain, structured evidence

> Implementation guide for consolidating the complexity-keyed ROOT_EVAL
> decision tree and `root_eval_typesafe.py` into a single
> `sloop/eval/coverage_gate.py` chain (deterministic short-circuits → hard
> evidence → TypeSafe/LLM decision over a structured evidence bundle), and for
> the optimized coverage-invoking signal semantics: which close-report, step
> and monitor evidence actually forces a coverage Eval, unconsumed-signal
> handling, stagnation detection, `evidence_fingerprint` wiring, and the
> zero-cost skips when a high-confidence completion verdict and clean close
> reports agree.
>
> **Crate/Module**: `soothe/sloop/eval/coverage_gate.py` (new),
> `soothe/sloop/stations/decompose/root_eval.py`,
> `soothe/sloop/eval/eval_decision.py`,
> `soothe/sloop/eval/typesafe_eval_decision.py`,
> `soothe/sloop/engine/execute/executor.py`
> **Deleted**: `soothe/sloop/stations/decompose/root_eval_typesafe.py`
> **Source**: coverage-invocation chain review (2026-12-15), following the
> IG-810 soft-gate incident (`01a21c45-776f`, 2026-11-27)
> **Related IGs**: IG-810 (L1 signal softening + L2 decision-model gate),
> IG-809 (structured output stability — `coverage_verdict`),
> IG-832 (executor hygiene; code-style.md rule 9, no keyword heuristics),
> IG-831 (envelope reuse), IG-811 (plan fidelity and cost)
> **Rules**: code-style.md rule 9 (no keyword/regex heuristics),
> development-process.md rule 19 (dead code & legacy removal),
> persistence-and-loops.md (CE is the durable goal-DAG layer)
> **Language**: Python 3.11+ (no new dependencies)
> **Repos**: soothe monorepo, `packages/soothe` only
> **Status**: Implemented (`./scripts/verify_finally.sh` green; changes
> uncommitted)

---

## 1. Overview

### 1.1 Problem: two decision systems, complexity-keyed, with text heuristics

Before this IG, "should ROOT_EVAL insert a coverage Eval?" was answered by a
complexity-keyed decision tree embedded in `root_eval.py` (the state IG-810
records):

| Complexity | Gate | Hardness |
|---|---|---|
| MINIMAL | skip | hard skip |
| SIMPLE | `decide_eval_required` (TypeSafe → LLM; fail-safe run) | soft |
| COMPLEX | force Eval | hard |
| other / unknown, single leaf, `eval_required()` False | audit PCE signals → soft gate | soft |
| `eval_required()` True, toolless single leaf | skip | hard skip |

Re-audit after a completed Eval with no binding `complete` verdict was a
**second, separate** decision system: `root_eval_typesafe.py`'s
`decide_reaudit_vs_finalize_typesafe` (its own `Choice` classifier, its own
criteria, its own fail-safe re-audit). The two systems saw different state —
the first saw complexity and step history, the second saw only the eval
envelope — so a goal could be re-audited on evidence the first gate would
have skipped, or vice versa.

`eval_decision.py` compounded this with `_extract_structured_signals`: two
regexes (`_ARTIFACT_PATH_RE` for `.platonic/...` paths and source-file
extensions, `_ASK_USER_TOOL_RE` for `ask_user`/`AskUserQuestion`) scraped the
last completed step's output messages and outcome text to guess
`artifact_produced` / `ask_user_interrupt`. The TypeSafe criteria then keyed
off those guessed booleans ("the step produced an artifact", "the step ended
with an ask_user gate"). This is a keyword/regex heuristic over unstructured
text (code-style.md rule 9), is language- and tool-name-dependent, and is
fragile to prompt/tool renames. Structured `StepCloseReport`, `StepExecution`
and `CoverageSignal` fields already carry the same information authoritatively.

Net effect: complexity labels from intake — a coarse, pre-execution guess —
decided whether ~10 s of Eval + summary work happened, while the actual
post-execution evidence (close reports, deferred items, early exits, monitor
signals) was either ignored or regex-guessed. IG-810's measured incident (a
37.5 s silent vision call firing `stalled conf=0.68`, ~15 s wasted on a goal
the monitor rated 90% complete) was one symptom of this inversion.

### 1.2 Decisions

| Decision | Choice |
|---|---|
| D1 — single gate | One chain in `sloop/eval/coverage_gate.py`: `decide_coverage_eval(ctx, goal, user_goal, latest, envelope)` returns `False` (finalize), `True` (insert Eval), or `"stagnated"` (finalize, no new evidence). ROOT_EVAL keeps only station concerns (failed-step retry, read-only modes, verdict-complete check, Eval node insertion, round cap) and delegates the decision. |
| D2 — chain order | Deterministic short-circuits (zero model cost) → hard evidence (force Eval) → stagnation guard → TypeSafe/LLM decision over the structured evidence bundle. |
| D3 — complexity demoted | `task_complexity` becomes one field of the evidence bundle, not a branch key. COMPLEX no longer hard-forces; MINIMAL remains a deterministic skip. |
| D4 — structured evidence | `build_evidence(goal, task_complexity)` derives counts/booleans from the persisted CE goal DAG: close-report aggregates, decomposition and tool activity, PCE signal kinds, eval round count. No content heuristics. |
| D5 — heuristics removed | Delete `_extract_structured_signals` and both regexes from `eval_decision.py`; delete `root_eval_typesafe.py` and its re-audit classifier; delete their tests. TypeSafe criteria and the LLM prompt consume `coverage_evidence` (the JSON bundle) and `pce_signals` instead. |
| D6 — signal semantics | `audit_signals` returns unconsumed semantic gap signals (`coverage_gap`, `runaway_step`, `scope_drift`) that force an Eval; `stalled` (silence heuristic) and low-confidence `goal_likely_complete` are evidence only, never hard triggers. A newer high-confidence `goal_likely_complete` suppresses older `stalled`. |
| D7 — unconsumed signals | Signals are consumed (`consumed_by="root_eval"`, `ctx.ce.defer_save()`) **only when the audit is skipped**. When an Eval runs, the triggering evidence stays unconsumed so `signal_lines` injects it into the Eval envelope. |
| D8 — stagnation | `evidence_fingerprint(envelope)` (sha256) is recorded on the Eval step's `execution.outcome` in `executor.py`; `_stagnated` compares the next envelope's fingerprint to the latest completed Eval's. Identical evidence → `"stagnated"` → finalize instead of an infinite re-audit. |
| D9 — clean-agreement skip | `_clean_evidence`: no audit signals, no `structural_eval_required`, all close reports present with `goal_portion_complete=True`, no early exits, no deferred items, and an unconsumed high-confidence `goal_likely_complete` (≥ `GOAL_LIKELY_COMPLETE_AUDIT_BAR` = 0.8) → skip Eval with no model call. |
| D10 — fail-safe | The asymmetric trust gate is unchanged: TypeSafe `eval` verdict trusted at any confidence; `no_eval` must clear `suppress_min_confidence`; any classifier/LLM failure fails safe to run the Eval. |
| Guardrails | No config changes; no wire/event schema changes; no new `StepNode` fields (fingerprint rides on `execution.outcome`, same pattern as `coverage_verdict`); read-only modes, `max_eval_rounds`, and verdict-complete finalize remain in ROOT_EVAL. |

### 1.3 Constraints

- CE is the single persistence backend: evidence is read from the persisted
  `GoalNode` / `StepDAG`, and signal consumption is persisted via
  `ctx.ce.defer_save()` (not an in-memory-only mutation).
- The Eval envelope must be composed **once** per ROOT_EVAL pass and reused
  for both the decision chain (fingerprint) and the inserted `StepNode`'s
  `full_description` — no recomposition drift (IG-831 pattern).
- `StepExecution.outcome` is a dict already carrying `coverage_verdict`;
  adding `evidence_fingerprint` there avoids a schema change and keeps the
  verdict-complete reader (`_eval_verdict_complete`) untouched.
- No keyword/regex heuristics anywhere in the decision chain; all fields are
  counts or booleans from structured state.

---

## 2. Implementation Details

### 2.1 `sloop/eval/coverage_gate.py` (new, single gate)

Public surface (`__all__`): `audit_signals`, `build_evidence`,
`decide_coverage_eval`, `evidence_fingerprint`, `signal_lines`. Module docstring
states the chain order and that it owns PCE signal semantics and stagnation
detection "so triggering evidence always reaches the auditor".

Helpers:

- `_unconsumed_signals(goal)` — `[s for s in goal.coverage_signals if s.consumed_by is None]`.
- `_is_toolless_single_leaf(goal)` — one root node with zero tool calls
  (conversational turns: greetings, identity/meta questions). Moved verbatim
  from `root_eval.py`.
- `audit_signals(goal)` — moved from `_pce_audit_signals`, with the IG-810
  recency override: index of the newest unconsumed `goal_likely_complete` at
  ≥ `GOAL_LIKELY_COMPLETE_AUDIT_BAR`; older `stalled` signals are suppressed.
  **Semantic change vs IG-810**: filters on `s.kind in AUDIT_REQUIRING_SIGNAL_KINDS`
  directly instead of `s.requires_audit()`. `requires_audit()` also returns
  True for `stalled ≥ STALLED_AUDIT_MIN_CONF` (0.75) and low-confidence
  `goal_likely_complete`; those are silence/uncertainty heuristics, not
  semantic detections, so they no longer hard-force — they go to the decision
  model as evidence. The Cleanse pass removes the now-orphaned
  `CoverageSignal.requires_audit()` method, `STALLED_AUDIT_MIN_CONF`, and their
  matrix test; `AUDIT_REQUIRING_SIGNAL_KINDS` and
  `GOAL_LIKELY_COMPLETE_AUDIT_BAR` stay as the gate's only signal constants.
- `_consume_signals(goal, consumer, signals)` — sets `consumed_by`.
- `signal_lines(goal, limit=5)` — latest unconsumed signals rendered as
  `- kind=… conf=… source=… (untrusted monitor signal)` lines; used by both
  the decision prompt and `_eval_envelope_with_signals`.
- `build_evidence(goal, task_complexity=None)` — the structured bundle:

  | Field | Source |
  |---|---|
  | `task_complexity` | intake label value (evidence only) |
  | `structural_eval_required` | `goal.steps.eval_required()` |
  | `action_count`, `used_decompose`, `completed_leaf_count` | action nodes, `decomposed` status, childless completed nodes |
  | `close_report_count`, `goal_portion_complete_all`, `early_exit_count`, `deferred_item_count`, `recommendation_count` | `StepCloseReport` on completed nodes |
  | `tool_call_count_total`, `expected_output_specified_count` | `StepExecution.tool_call_count`, `StepNode.expected_output` |
  | `pce_signal_kinds`, `latest_signal_kind`, `latest_signal_confidence`, `audit_signal_count` | unconsumed `CoverageSignal`s / `audit_signals` |
  | `eval_round_count` | `kind == "eval"` nodes |

  Every field is a count or boolean derived from structured state — no text
  scraping. `_task_complexity(ctx)` reads `ctx.loop_state.routing_classification.task_complexity`
  and normalizes enum/str via `.value`.

- `_clean_evidence(goal, evidence)` — D9's conjunction (see §2.4).
- `evidence_fingerprint(envelope)` — `sha256(envelope.encode("utf-8")).hexdigest()`.
- `_stagnated(envelope, latest)` — compares the latest Eval's
  `execution.outcome["evidence_fingerprint"]` to `evidence_fingerprint(envelope)`.

`decide_coverage_eval` chain (docstring documents the `False` / `True` /
`"stagnated"` contract and that signals are consumed only on skip):

1. `complexity = _task_complexity(ctx)`, `evidence = build_evidence(goal, complexity)`,
   `signals = _unconsumed_signals(goal)`.
2. `complexity == TaskComplexity.MINIMAL.value` → `False` (zero-cost skip).
3. `_is_toolless_single_leaf(goal)` → `False` (zero-cost skip).
4. `_clean_evidence(...)` → consume signals, `ctx.ce.defer_save()`, `False`.
5. `hard_evidence = bool(audit_signals(goal)) or early_exit_count > 0 or deferred_item_count > 0`
   → `True` (force Eval, signals stay unconsumed for the envelope).
6. If `latest` is a completed Eval and `_stagnated(envelope, latest)` →
   `"stagnated"`. A completed Eval without a binding verdict is itself
   evidence coverage is unresolved; the decision chain still owns the choice
   (replacing `root_eval_typesafe.py`'s separate classifier).
7. `await decide_eval_required(fast_model=ctx.strange_loop._fast_llm, user_goal,
   step_history=list(goal.steps.nodes.values()), task_complexity=complexity,
   soothe_config, goal_trace, pce_evidence=signal_lines(goal), evidence=evidence)`.
   On `should_run_eval=False`: consume signals, `defer_save()`, `False`.
   Otherwise `True`.

### 2.2 ROOT_EVAL station simplification

`root_eval.py` loses ~193 lines net: `_is_toolless_single_leaf`,
`_pce_audit_signals`, `_consume_pce_signals`, `_pce_signal_lines`, the
complexity-keyed `if latest is None:` tree, and the
`decide_reaudit_vs_finalize_typesafe` import/call. `_eval_envelope_with_signals`
now calls `signal_lines` from `coverage_gate`.

After `_settle_pce_monitor` and the verdict-complete check, the station:

- builds `user_goal` and `envelope` once (`_eval_envelope_with_signals`),
- `await decide_coverage_eval(ctx, goal, user_goal, latest, envelope)`,
- `False` → finalize; `"stagnated"` → log + finalize; `True` → fall through to
  the existing `max_eval_rounds` cap and `StepNode(kind="eval")` insertion
  with `full_description=envelope`.

The prior "latest Eval completed without complete verdict → unconditional
re-audit" is gone; the stagnation guard + decision chain replace it.
Read-only modes (`_READONLY_MODES`), failed-step retry, auto→manual fallback,
`dag_idle` rail event, decompose-quality recording, and the round cap are
unchanged.

### 2.3 Decision chain: TypeSafe → LLM over the evidence bundle

- `eval_decision.py`: `_extract_structured_signals`, `_ARTIFACT_PATH_RE`,
  `_ASK_USER_TOOL_RE`, and `import re` deleted. `decide_eval_required` gains
  `evidence: dict[str, Any] | None`; `_classify_eval_coverage` swaps
  `structured_signals` for `evidence`. The LLM human message gains
  `STRUCTURED COVERAGE EVIDENCE:\n` + `json.dumps(evidence, sort_keys=True,
  default=str)` alongside the existing untrusted `PCE COVERAGE SIGNALS`
  section. MINIMAL short-circuit and the `_fail_safe_decision` (any failure →
  run Eval) are unchanged. The Cleanse pass also rewrites
  `eval_decision_system.xml`: its complexity-keyed rules ("complex: MUST
  return should_run_eval=true") contradicted D3, so the system prompt now
  names the bundle fields and states complexity is evidence only.
- `typesafe_eval_decision.py`: `structured_signals` param → `evidence`;
  state key becomes `coverage_evidence` (JSON, sorted keys) instead of
  spreading four guessed booleans. `_INSTRUCTIONS` and both `_CRITERIA` now
  name bundle fields: `goal_portion_complete_all`, no early exits/deferred
  items, `audit_signal_count=0`, high-confidence `goal_likely_complete` for
  `no_eval`; missing/`False` close reports, early exits, deferred items,
  `structural_eval_required=True`, `audit_signal_count>0` for `eval`. The
  asymmetric trust gate (D10) is untouched: `eval` trusted at any
  confidence, `no_eval` requires `suppress_min_confidence`, anything
  unavailable/untrusted/near-tie returns `None` → LLM path.

### 2.4 Optimized coverage-invoking signal semantics

**Which evidence actually forces a coverage Eval** (step 5, before any model
call):

| Evidence | Forces Eval? | Rationale |
|---|---|---|
| Unconsumed `coverage_gap` / `runaway_step` / `scope_drift` | **Yes** | Semantic detections from the monitor; `AUDIT_REQUIRING_SIGNAL_KINDS`. |
| Any `early_exit` in a close report | **Yes** | A step ended before finishing its portion. |
| Any `deferred_items` in a close report | **Yes** | Work explicitly left unaddressed. |
| `stalled` (any confidence) | No — evidence only | Silence/heartbeat heuristic; long vision/batch calls fire it routinely (IG-810 incident). |
| `goal_likely_complete` below 0.8 | No — evidence only | Uncertain verdict, not a gap; decision model weighs it. |
| `structural_eval_required` / `task_complexity="complex"` | No — evidence only | Structure/label are priors, not proof of a gap; they reach the bundle and prompt. |
| Missing close reports, `goal_portion_complete=False`, `recommendations` | No — evidence only | Absent/negative coverage signals; the decision chain owns the gray zone. |

**Unconsumed-signal handling**: `signal_lines` takes the latest 5 unconsumed
signals as untrusted evidence lines. The recency override suppresses older
`stalled` from `audit_signals` but leaves them unconsumed, so they remain
envelope evidence. Consumption happens in exactly two places — the clean
short-circuit and a `no_eval` decision — via `_consume_signals(goal,
"root_eval", signals)` + `ctx.ce.defer_save()`. On a forced Eval or a `run`
decision, signals stay unconsumed so `_eval_envelope_with_signals` injects
them into the Eval step's `full_description`; the auditor sees the evidence
that triggered it. This fixes the IG-810-era soft gate, which consumed the
audit signals before inserting the Eval (decision and envelope could
disagree).

**Stagnation handling**: without a guard, a completed Eval with no binding
`complete` verdict re-enters ROOT_EVAL; if the envelope is unchanged, a
`run` decision would insert an identical Eval forever (bounded only by
`max_eval_rounds` → fatal). `executor.py` records
`primary_outcome["evidence_fingerprint"] = evidence_fingerprint(envelope)` for
every `kind == "eval"` step, next to the existing `coverage_verdict` drain.
`_stagnated` compares that recorded fingerprint to the fingerprint of the
envelope ROOT_EVAL would insert next; equality means the re-audit would see
exactly the evidence the last Eval saw, so `decide_coverage_eval` returns
`"stagnated"` and ROOT_EVAL finalizes with a warning. Any changed evidence
(new step, new close report, new signal line, prior clarifications) changes
the envelope → different fingerprint → decision chain runs normally. The
fingerprint is over the composed envelope (which includes the untrusted
signal lines), so it is a hash of the full evidence set, not of a subset.

**Clean-agreement skip (D9)**: `_clean_evidence` requires all of:
`audit_signal_count == 0`, `structural_eval_required == False`, at least one
close report, `goal_portion_complete_all == True`, `early_exit_count == 0`,
`deferred_item_count == 0`, and an unconsumed `goal_likely_complete` at
confidence ≥ 0.8. In words: the monitor's high-confidence completion verdict
and clean close reports agree, and no structural gap contradicts them. This
is the deterministic version of the TypeSafe `no_eval` criterion — two
independent structured sources agreeing costs zero model calls. The
completion signal is consumed on this path. A `goal_likely_complete` below the
bar does not short-circuit (test `test_completion_below_bar_does_not_short_circuit`
asserts the model is awaited), and a `complex` label no longer bypasses the
model (`test_complex_label_is_evidence_not_a_hard_force`).

### 2.5 Net simplification

| Metric | Before | After |
|---|---|---|
| Decision entry points | complexity tree in `root_eval.py` + `root_eval_typesafe.py` re-audit classifier | one `decide_coverage_eval` chain |
| Source files | `root_eval.py`, `root_eval_typesafe.py`, `eval_decision.py`, `typesafe_eval_decision.py` | `coverage_gate.py` + the same three (root_eval_typesafe.py deleted) |
| `root_eval.py` decision code | ~110-line branch tree | ~20-line delegation |
| Heuristics | 2 regexes + 4 guessed booleans (`_extract_structured_signals`) | 0; structured bundle only |
| Diff | — | 12 tracked files: +131 / −784 lines (new `coverage_gate.py` 237 lines + new `test_coverage_gate.py` untracked) |
| Deleted tests | — | `test_extract_structured_signals.py` (121), `test_root_eval_typesafe.py` (191) |

Functionality preserved: MINIMAL/toolless skips, semantic-gap forcing,
TypeSafe/LLM decision with asymmetric trust and fail-safe, PCE evidence in
prompts and envelopes, signal consumption on skip, verdict-complete finalize,
`max_eval_rounds` cap, read-only modes. Functionality gained: gap evidence
reaches the Eval envelope on forced Evals, stagnation finalizes instead of
spinning, clean agreement skips at zero cost, complexity demoted to evidence.

---

## 3. Rationale and Alternatives Considered

### 3.1 Why one evidence-driven chain

- **Complexity is a pre-execution guess.** Intake labels cannot see close
  reports, early exits, deferred items, or monitor signals — the evidence
  that actually determines whether a coverage audit has anything to check.
  A `complex` label hard-forcing an Eval on a clean single leaf wastes ~10 s;
  a `simple` label skipping on a goal with deferred items ships unaudited
  work. One chain over post-execution structured state is both cheaper and
  more accurate.
- **Two decision systems disagreed.** `root_eval_typesafe.py`'s re-audit
  classifier saw only the eval envelope, while the first gate saw complexity;
  neither saw the structured bundle. Re-audit is the same question ("is a
  coverage Eval needed?") asked again with more evidence, so it belongs in
  the same chain, with stagnation detection replacing the separate
  classifier's "would a re-audit add new information?" judgment.
- **Structured state is authoritative.** `StepCloseReport`,
  `StepExecution.tool_call_count`, `CoverageSignal.kind/confidence` and
  `StepDAG.eval_required()` are written by the loop itself; regex-scraping
  output text for `ask_user` / artifact paths is a heuristic proxy for the
  same facts (code-style.md rule 9), brittle across tool renames and
  languages.
- **Cost asymmetry.** A wrong skip ships an unaudited goal; a wrong run costs
  seconds. Hence deterministic skips require two agreeing structured sources,
  hard evidence forces without a model call, and everything else goes through
  the asymmetric TypeSafe/LLM gate whose fail-safe is "run".

### 3.2 Alternatives considered and rejected

| Alternative | Why rejected |
|---|---|
| Keep the complexity tree, add evidence branches | More branches, more disagreement surface; does not remove the heuristics or the second classifier; the tree's `latest is None` boundary was already the source of the "re-audit is unconditional" behavior. |
| Keep `root_eval_typesafe.py` as the re-audit decider, add the bundle to it | Two classifiers with overlapping criteria and different fail-safes; stagnation is a deterministic property (identical envelope), not a categorical judgment — a hash answers it exactly with no model call. |
| Replace the regex heuristics with an LLM extraction step | Adds a model round trip to every decision, and still produces guessed booleans instead of using authoritative structured fields. |
| Hard-force on `stalled ≥ 0.75` and low-confidence completion (keep `requires_audit()` semantics) | Re-introduces the IG-810 incident class: silence/uncertainty heuristics hard-forcing ~15 s of work on goals the monitor considers complete. These belong as untrusted evidence lines for the decision model. |
| Consume signals at decision time (IG-810 soft gate behavior) | The triggering evidence would be gone from the Eval envelope; decision and audit would see different state. Consumption on skip only is the minimal rule that keeps both consistent. |
| Add a dedicated `evidence_fingerprint` field to `StepNode` | Schema change with persistence migration for one hash; `execution.outcome` already carries `coverage_verdict` as a dict and is the established pattern (IG-809/IG-832). |
| Unconditional re-audit bounded only by `max_eval_rounds` | Wastes rounds on identical evidence and ends in `fatal`; the fingerprint guard is exact and free. |
| `no_eval` trusted at any confidence (symmetric gate) | A wrong suppression ships an unaudited goal — strictly worse than a wrong run. The `suppress_min_confidence` bar stays. |

---

## 4. Testing

| Test file | Scope |
|---|---|
| `tests/unit/sloop/eval/test_coverage_gate.py` (new) | evidence bundle fields; recency override suppresses older `stalled`; semantic gap always audits; toolless single leaf; MINIMAL / toolless / high-confidence-completion skips without a model call; completion below bar consults the model; evidence + signal lines reach the model; skip consumes signals; run keeps signals for the envelope; stagnation finalizes instead of re-audit; changed envelope is not stagnant; ROOT_EVAL integration: gap signal inserts Eval with `kind=coverage_gap` in the envelope; COMPLEX label is evidence, not a hard force. |
| `tests/unit/core/loop/decompose/test_root_eval_soft_gate.py` (update) | renamed to the evidence-gate semantics: decision skip/run, COMPLEX consults the model, high-confidence completion zero-cost skip, PCE evidence reaches the decision. |
| `tests/unit/sloop/pce/test_root_eval_pce.py` (update) | PCE signal semantics against the single gate. |
| `tests/unit/core/loop/decompose/test_root_eval_dag_idle.py`, `test_dispatch_reconcile.py` (update) | envelope/route expectations after the station simplification. |
| `tests/unit/sloop/eval/test_extract_structured_signals.py` (deleted) | tested the removed regex heuristics. |
| `tests/unit/sloop/eval/test_root_eval_typesafe.py` (deleted) | tested the removed re-audit classifier. |

### Verification Checklist

- [x] `./scripts/verify_finally.sh` green (full suite; ruff format/lint,
      vulture ≥90% confidence, package dependency validation, wiki CHANGELOG
      sync, all unit tests). A cached green for an unchanged tree counts per
      development-process.md; no `--force` re-run demanded.
- [x] No keyword/regex heuristics remain in the coverage decision chain
      (`eval_decision.py` no longer imports `re`).
- [x] `root_eval_typesafe.py` and its two test files deleted; no compat shims
      or dead exports left (vulture clean).
- [x] `evidence_fingerprint` recorded on every Eval step outcome in
      `executor.py`; stagnation guard covered by tests.
- [x] CHANGELOG entry (Unreleased → Changed) added.
- [x] Cleanse → Verify → Fix: superseded helpers, the second classifier, the
      regex extractor, and stale tests removed in the same change; the follow-up
      cleanse pass additionally removes `CoverageSignal.requires_audit()` /
      `STALLED_AUDIT_MIN_CONF` and their matrix test, updates the
      complexity-keyed decision prompt, and corrects the `build_classifier`
      consumer list in `typesafe_client.py` (deleted intent/re-audit
      classifiers, six current consumers).

---

## 5. Coding Plan

**Total Tasks**: 5  **Estimated Files**: 5 modified + 1 new module + 1 new
test file, 2 test files deleted

1. Add `sloop/eval/coverage_gate.py` with the evidence bundle, signal
   semantics, fingerprint, stagnation guard, and `decide_coverage_eval` chain.
2. Simplify `root_eval.py` to station concerns + one delegation; reuse the
   composed envelope for both decision and insertion.
3. Rewire `eval_decision.py` / `typesafe_eval_decision.py` to the evidence
   bundle; delete `_extract_structured_signals` and the regexes; delete
   `root_eval_typesafe.py`.
4. Wire `evidence_fingerprint` into `executor.py`'s Eval outcome; update and
   delete tests; add the CHANGELOG entry.
5. `./scripts/verify_finally.sh`, Cleanse → Verify → Fix, then this design doc.
