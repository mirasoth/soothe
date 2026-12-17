# IG-843: Eval/clarification loop fidelity across pause-resume waves

> Implementation guide for stopping the self-reinforcing
> step-close → Eval → re-proposal cycle exposed by loop 9ed4
> (`01a28226-8944-7cb0-82e8-aa3e78349ed4`, goal `816ab844`: 12 steps, 4 Eval
> rounds, the same scope executed three times under three titles).
>
> **Crate/Module**: `packages/soothe` only —
> `context/models.py`, `context/decomposition.py`,
> `sloop/engine/execute/executor.py`, `sloop/eval/step_close_report.py`,
> `sloop/eval/coverage_gate.py`, `sloop/decompose/reconcile.py`,
> `sloop/stations/decompose/root_eval.py`,
> `sloop/stations/sidecars/await_user.py`, `sloop/stations/execute/execute.py`,
> `prompts` (coverage verdict tool description).
> **Source**: loop 9ed4 incident — HMR-01 closed 263 tools of work as
> `early_exit=True`; the Eval re-proposed the same scope three times
> (IQR-02 → ILI-01 → OVI-02, 36/135/83 tools); directive `H1` meant
> "Cleanse then commit" and later "No, just verify"; the final audit's
> complete reasoning contradicted the actual commit history.
> **Related IGs**: IG-841 (clarification answer authority — this IG fixes the
> history clobber IG-841's channel design intended to prevent),
> IG-840 (evidence-driven coverage gate), IG-812 (park hygiene),
> IG-784 (user-decision gates bypass execution steps).
> **Rules**: persistence-and-loops.md rule 15 (reentrant loop state),
> code-style.md rule 9 (no keyword/regex heuristics — all dedup here is
> structural), development-process.md rules 1/4/5/6 (design doc, test location,
> verification, cleanse).
> **Language**: Python 3.11+ (no new dependencies)
> **Status**: Implemented

---

## 1. Problem

Six defects compound into one cycle. A step pauses on `ask_user`; the resume
segment closes with only the answer echo; the close report loses the step's
accumulated work and self-produces "resume X" recommendations; the coverage
gate hard-triggers on evidence that never decays; the Eval re-emits the same
scope under a reworded title; the new step is briefed under a re-labelled,
contradictory human directive and can only re-verify what was already done.

1. **Pause loses the step's own work.** The close assessment
   (`executor.py`: skip when `captured_clarification`) sees only the resumed
   segment's `final_output` + `outcome_summary` — "User answered: Q…A…",
   `main_tools=1`, `ai_text_len=0`. HMR-01's 263 tools / 56 files and
   ILI-01's 135 tools / 29 edits are invisible to the report, which then says
   `goal_portion_complete=False, early_exit=True` and recommends redoing them.
2. **Close-report recommendations re-enter as new steps.** The Eval envelope
   renders every close report verbatim; the Eval re-emits the recommendation
   as `remaining_subtasks`; the only structural guard
   (`identical_eval_continuation`) fingerprints the *whole normalized
   description set* of an Eval's children, so rewording defeats it.
3. **Clarification history is clobbered on every resume turn.**
   `await_user` bases the new history on `ctx.loop_state` — a fresh
   `LoopState` built per `run()` — and returns the result as the channel
   patch, overwriting the checkpointed channel (IG-841's design intent).
   Directive ids `H<n>` are re-derived positionally, so `H1` meant
   "Cleanse then commit" in rounds 1-2 and "No, just verify" in rounds 3-4;
   `_eval_verdict_complete` is satisfiable by acknowledging whichever answer
   is current, and the final verdict's rationale contradicted the commits.
4. **Answered questions are re-asked.** The already-answered guard covers only
   `ORIGIN_COVERAGE_GATE`; execute-origin veritas asks have none, so ILI-01
   re-asked the cleanse question HMR-01 had already asked.
5. **Eval-authored pure chains serialize waves.** All three Eval decompositions
   were pure sequential chains; `_is_pure_chain` only logs ("no parallelism
   gained over in-thread execution") and still commits.
6. **Hard evidence never decays and audit signals are never consumed.**
   `early_exit_count` / `deferred_item_count` accumulate over the whole goal
   and force an Eval at every boundary, bypassing the stagnation guard;
   `coverage_gap` signals stay unconsumed forever (`_consume_signals` only
   runs on skip paths), re-triggering and re-feeding every later envelope.

Redundancy consequences: the Eval envelope embeds every node's full
brief/outcome (a one-tool verdict consumed 46.6k input tokens); "re-run
verification" steps re-run `verify_finally.sh` in ≥9 steps. (An initially
suspected duration-accounting defect — park time in `duration_ms` — was
re-derived as correct: see §2.6.)

## 2. Design

### 2.1 Pause segment snapshots + merged close assessment (Defect 1)

`StepNode` gains `pause_executions: list[StepExecution]` (append-per-pause,
semantics parallel to `prior_execution`). The executor snapshots the current
segment's `StepExecution` into it **before** the resume segment overwrites
`execution`. At the close assessment call site, when `pause_executions` is
non-empty the executor aggregates cross-segment work evidence (tool counts
per name, edit counts, files touched, per-segment outcome summaries) and
passes it to `assess_step_close` as a new `segment_evidence` argument;
`step_close_report.py` renders it as an "ACCUMULATED WORK ACROSS SEGMENTS"
section and its system prompt states that a clarification pause is not a
deliverable. The pause segment itself still skips assessment (unchanged).

### 2.2 Channel-authoritative history + stable directive ids (Defect 3)

`await_user` now bases the appended history on the **graph channel**
(`state.get("clarification_history")`), falling back to `ctx.loop_state` only
when the channel is absent. This closes the empty-base clobber that IG-841's
channel design already intended to prevent. Directive ids become stable:
each human-answered entry stores a `directive_id` (`H1`, `H2`, …) assigned at
write time as `max(existing)+1` by a shared helper used by both `await_user`
and the inline-gate recorder in `execute.py`. Readers
(`_human_directive_ids`, `_format_prior_clarifications`,
`_eval_verdict_complete`) use the stored ids and lazily backfill legacy
entries in place (one-time normalization, no compat layer). Same-id-different-
directive can no longer occur within a goal run.

### 2.3 Already-answered guard for execute-origin asks (Defect 4)

`_coverage_gate_already_answered` is generalized into
`ask_already_answered(questions, history)` and reused at the executor's
execute-origin clarification capture point: a question that a human already
answered in this goal run is not re-asked — the prior answer is injected as
the ask result and the loop logs loudly. Matching stays the existing
normalized-question comparison; coverage-gate keeps calling the same helper
(single implementation).

### 2.4 Eval lineage + structured backlinks + per-subtask dedup (Defect 2)

- Eval step nodes keep their `execution` (the `coverage_verdict` outcome)
  after reconcile marks them decomposed, so the lineage is readable.
- The envelope renders, for each eval node, its recorded verdict
  (complete/reasoning) and its spawned children
  (id, description, status, close `goal_portion_complete`) — "this scope was
  already attempted by ILI-01 (completed)".
- `ProposedSubtask` gains `derived_from_step_ids: list[str]` — the Eval
  declares which steps' close reports each subtask derives from (structured
  LLM declaration, not content sniffing); reconcile persists it on the
  committed `StepNode` and the envelope renders it.
- `identical_eval_continuation` drops to **per-subtask** granularity: a
  proposed subtask whose normalized description matches an existing action
  node is dropped; only when *all* subtasks are dropped does the eval reject
  with the existing reason (eval-failed → retry → stagnation guard remains
  the bound).

### 2.5 Windowed hard evidence + signal consumption (Defect 6)

`build_evidence` computes `early_exit_count`/`deferred_item_count` over the
close reports of the current Eval round, traced through `parent_step_id`
lineage rather than a numeric `plan_iteration` window. A report is current
when its step descends from the latest Eval; before that Eval spawns a round,
the wave it audited (including the first wave created before any Eval) is
current, while steps from superseded Eval rounds stay stale. A numeric window
mis-handles the boundary: an Eval is stamped one above the wave it audits, so
`>=` drops a fresh pre-Eval exit while a lineage-only view that never decays
the first wave re-triggers forever. New early exits still force an audit; old
evidence stays in the envelope for the decision chain but no longer
hard-triggers. `root_eval` consumes `audit_signals`
(`coverage_gap`/`runaway_step`/`scope_drift`) once the Eval envelope has been
built and the audit insertion decided — the signal's job (reaching the
auditor) is done. The stagnation guard becomes reachable again.

### 2.6 Redundancy envelope (Defects 5 + cost)

- Envelope rows render a compact outcome summary (tool name, tools
  completed, truncated output preview) instead of the full outcome dict;
  close reports and lineage stay full-fidelity.
- The coverage verdict tool description requires: declare
  `derived_from_step_ids`; do not re-propose scopes already attempted under
  a completed step; declare `depends_on_local` only for hard ordering (a
  later step literally consuming the earlier one's output); a cached-green
  `verify_finally.sh` on an unchanged tree satisfies verification — do not
  spawn verification-only subtasks for it. The AGENTS.md pre-commit gate is
  untouched. `_is_pure_chain` stays signal-only.
- **Correction (post-analysis)**: the original analysis claimed
  clarification park time was counted into `duration_ms`. Re-derivation
  from the 9ed4 runner log shows the resume ticket's `prior_duration_ms`
  mechanism already excludes the park: HMR-01's reported 1,954,229 ms is the
  32.5-minute pre-pause working segment (261 tools), not the 30-minute
  wait for the operator. The `parked_ms` split in the initial plan draft is
  therefore dropped — `duration_ms` already measures working time.

## 3. Verification

Unit tests per defect (pause snapshot + merged assessment; channel history
survives a resume turn with stable directive ids; execute-origin re-ask
guard; per-subtask dedup + backlink persistence; windowed evidence + signal
consumption; envelope compaction; parked_ms). Full
`./scripts/verify_finally.sh` green; no new dependencies.
