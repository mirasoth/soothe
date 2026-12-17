# IG-846: Step pause/resume state fidelity across clarification waves

> Implementation guide for the unfixed step-state-management defects exposed by
> loop 7e4b
> (`01a2833a-6eaa-7930-9562-03d38b827e4b`, goal
> `5f241b70-0fbb-5511-9373-d5628c192296`, root `TCO-01` → 5 steps
> `VKV-01..05`). This IG is orthogonal to IG-845 (evidence/assessment
> fidelity); the defects below live in the pause/resume state machine, the
> relay inbox scoping, and step card presentation.
>
> **Crate/Module**: `packages/soothe` +
> `packages/soothe-daemon` —
> `sloop/engine/execute/executor.py`,
> `sloop/stations/execute/execute.py`,
> `sloop/relay/inbox.py`, `sloop/relay/ticket.py`,
> `sloop/stations/sidecars/await_user.py` (if resume entry needs adaptation),
> `context/models.py` (`StepNode` / `StepExecution`),
> `display/card_binder.py`,
> daemon display/goal-boundary call sites
> `soothe_daemon/display/loop_card_manager.py` and
> `soothe_daemon/query/engine.py`.
> **Source**: loop 7e4b live evidence (runner log + CE DAG +
> `display_card_mutations` + relay inbox logs). The loop ran on pre-IG-845
> code and is still active — staged IG-843/845 changes were not loaded by the
> daemon (pid started 16:28; loop started 16:59; staged edits after 18:16),
> and the loop's close reports are still the old fallback shape
> (`early_exit=True`, no `assessment_unavailable`).
> **Related IGs**: IG-843 (pause segment snapshots and cross-segment close
> evidence — consumes `pause_executions` defined there), IG-845 (outcome
> evidence compression / unassessed close reports — fixes the *content* of
> outcomes, not the state machine), IG-841 (clarification answer authority),
> IG-812 (park hygiene / awaiting_clarification boundaries),
> IG-825 (clarification pause termination and cross-redispatch budgets).
> **Rules**: persistence-and-loops.md rule 15 (reentrant loop state),
> code-style.md rules 9/17/18 (structural classification only — no keyword
> heuristics), development-process.md rules 1/4/5/6 (design doc, test
> location, verification, cleanse).
> **Language**: Python 3.11+ (no new dependencies)
> **Status**: Proposed (not implemented)

---

## 1. Problem

Loop 7e4b (16:59:54 → still running at 18:18) executed `TCO-01` (82.6s,
decomposed into `VKV-01..05`, `VKV-02` pending on all four), then spent the
rest of the run oscillating through clarification pauses without completing a
single action step except `VKV-03` (17:41:55). All five defects below are
visible in the same loop.

### 1.1 Shared-inbox pause classification parks completed siblings (zombie active steps)

`captured_clarification` is computed from the **shared** relay inbox head, not
from whether *this step* captured an interrupt:

```3774:3777:packages/soothe/src/soothe/sloop/engine/execute/executor.py
            captured_clarification = (
                self._clarification_capture is not None
                and self._clarification_capture.head is not None
            )
```

The same shared-head check gates the deliverable retry loop:

```3619:3622:packages/soothe/src/soothe/sloop/engine/execute/executor.py
                if (
                    self._clarification_capture is not None
                    and self._clarification_capture.head is not None
                ):
                    break
```

Whenever any sibling has a pending clarification in the wave-level inbox,
every other step that finishes naturally is marked
`paused_by_clarification=True` (`executor.py:4093`), yields
`StepClarificationPause` (`executor.py:2916-2919`) instead of
`StepExecutionRecord`, and `execute.py:645 _persist_pause_snapshot` appends its
result to `pause_executions` while leaving the CE node `active`. On the next
resume the step is re-dispatched (possibly a 1-tool zombie segment) and never
reaches `completed`. Snapshots are a bounded ring
(`execute.py:619 _MAX_PAUSE_EXECUTIONS = 4`), so zombie re-dispatches also
evict the step's real work evidence.

7e4b evidence:

- `VKV-01` logged “completed” four times — 17:39:08 and 17:42:45
  `with recoverable tool errors`, 18:03:50 `successfully (438197ms,
  main_tools=58)`, 18:10:47 `successfully (1073778ms, main_tools=1)` — yet
  `ce_dag` (updated `10:10:42Z` = 18:10:42 CST) still shows `VKV-01 status=active`,
  `execution=None`, `pause_executions=3` (durations 683938 / 908408 / 438197;
  the 4th snapshot at 18:10:47 was logged but not yet in the CE dump).
- `VKV-04` has 3 snapshots (739777 / 1808229 / 190975), `VKV-05` 1 in CE
  (2 in log), `VKV-03` 1 snapshot (1285458) then completed (858373) — all
  `VKV-01/04/05` remain `active`, `VKV-02` stays `pending` on them.
- `executor.py:4030-4046` even documents the stale-interrupt re-dispatch
  pattern (“Fix 4: ... immediately hit a stale interrupt from the relay
  inbox”) but only resets the circuit breaker; it does not fix the
  misclassification.

### 1.2 Resume payload / ticket not scoped to the owning step; duplicate pending interrupts

`_clarification_resume_answer_payload` and `loop_state.resume_ticket` are
Executor/wave-level singletons, consumed by whichever step enters
`_run_core_agent_stream` first:

- `executor.py:422/485` stores the single payload;
- `executor.py:1368-1372` arms the ask_user marker for it and clears the
  attribute after the first stream starts (`# One-shot: do not reuse across
  later steps sharing this Executor`);
- `executor.py:3090-3093` reads `loop_state.resume_ticket.prior_duration_ms`
  whenever the shared payload is still non-None;
- `executor.py:3150` passes `is_clarification_resume=... is not None` to
  thread selection without checking `step.id == ticket.step_id`.

7e4b evidence:

- 17:59:19 resume after answering `d91e…` (ticket `step_id=VKV-01`):
  the wave re-dispatched `steps=3` (`VKV-01`, `VKV-04`, `VKV-05`). At
  17:59:42 `ask_user_gate` logged a clarification resume replay on
  **VKV-04** and `GraphInterrupt` fired on `VKV-04`, enqueuing a new interrupt
  `a904…` while `VKV-04`'s earlier unanswered interrupt `33cb…` was still in
  the inbox → `queue_len=2`.
- 17:57:45 and 18:10:19 park logs both report “2 clarification(s) queued”.
  At 18:10:42 the resume hydration re-enqueued both entries and dequeued only
  the head (`33cb`, VKV-04), leaving the stale `a904` queued; the log at
  18:10:42 still dispatches `steps=3`.
- `VKV-03`'s resumed segment completed at 17:41:55 with `duration_ms=858373`
  although its resumed wall time was only ~119s (17:39:56 → 17:41:55):
  858373 = `VKV-04`'s `resume_ticket.prior_duration_ms` (739777) + 118596.
  The sibling step consumed another step's resume ticket timing.
- `RelayInbox.enqueue` (`relay/inbox.py:41-64`) has no per-step/duplicate
  guard (docstring: “Never drops interrupts”), so a replayed step can stack a
  second ticket for the same question/step. Resume hydration re-enqueues
  unresolved entries at the start of every resume turn (`[RelayInbox]
  enqueued ... step_id=VKV-04 queue_len=1` at 17:39:56).

### 1.3 Pause segments corrupt error/timing/completion signals

- `executor.py:3886-3890` (`elif has_tool_error:`) sets
  `step_error = _first_tool_error(stream_outcomes)` and logs “completed with
  recoverable tool errors” even when `captured_clarification` is true; the
  `else` branch logs “completed successfully” for paused segments too. Result:
  pause snapshots carry stale tool errors as if they were step failures:
  - `VKV-01` pause[0] `File not found: crates/gs-app/src/http.rs (path: ...)`
  - `VKV-03` pause[0] `Error: File .../grid-safety-vision/.agents/skills/platonic-coding`
  - `VKV-04` pause[0] `Error: snippet exited with code 1 ...`
  - all with `StepExecution.success=True`.
- Duration accrual mixes segments and sibling tickets (see 1.2): `VKV-01`
  18:10:47 segment ran 1 tool in ~5s but reported `1,073,778ms`; `VKV-04`
  17:57:45 reported `1,808,229ms`. `duration_ms = (now - start) +
  prior_duration_ms` (`executor.py:3672/4099`) where `prior_duration_ms`
  comes from `loop_state.resume_ticket` regardless of step identity and is
  captured from `step_start_perf` (interrupt time minus baseline).

### 1.4 Step progress cards duplicate across resume waves

`display_card_mutations` for loop 7e4b contains 17 rows: 13
`step_progress` creates for only 5 step ids —
`VKV-01 running ×4`, `VKV-04 running ×4`, `VKV-05 running ×2`,
`VKV-03 running ×1 + success ×1`, `TCO-01 success ×1` — and **no** paused /
interrupted card, no completion card for `VKV-01/04/05`.

- `execute.py:1160-1166`: `started_step_ids` dedup set is per execute-station
  run, so every clarification-resume turn emits `step_started` again for all
  active steps.
- `card_binder.py:447-457` turns every `soothe.cognition.strange_loop.step.started`
  event into a new `STEP_PROGRESS` card (`phase=running`); `card_ledger.py:381`
  assigns identity `step:{step_id}`, but the mutation stream records another
  `create` with a fresh card id instead of updating/reusing the existing card.
- `execute.py:1574` already records CE step progress `clarification_paused`,
  and the daemon's `step_card_reconcile.py` only fixes stale running cards when
  the runner is inactive (`runner_active` + pending clarification keeps them
  running), so there is no paused/active reconciliation for cards.

### 1.5 Clarification answers leak as new goal boundary segments

`display_card_mutations` `goal_boundary` rows for loop 7e4b:

- `goal_index=0`: original goal text, status `awaiting_clarification`
- `goal_index=1`: `goal_text="Build isolated overlay (Recommended)"`, status
  `awaiting_clarification`
- `goal_index=2`: `goal_text="Finish both (Recommended)"`, status
  `awaiting_clarification`

`soothe_daemon/query/engine.py:1923-1970` commits a boundary on every turn
terminal with `goal_text=effective_text`. On clarification-resume turns
`effective_text` is the user's answer, so each resume creates a new ghost
goal segment whose goal text is the answer, and the previous segment stays
`awaiting_clarification` in the ledger.

---

## 2. Design

### 2.1 Per-step clarification capture (fixes 1.1)

Track capture **per step per stream** instead of reading the shared inbox head.

- In `Executor._run_core_agent_stream` / `_pending_interrupts`, keep the
  existing `captured` result of `_capture_interrupts` for this stream and
  return it as a field on the stream result (`captured_for_step: bool`), set
  only when (a) this stream itself raised/captured a clarification interrupt
  for `step.id`, or (b) this stream is resuming an interrupt owned by
  `step.id` and hits a new clarification. It must **not** become true merely
  because `self._clarification_capture.head` holds another step's ticket.
- `_execute_step` uses `captured_clarification = captured_for_step` for:
  - `step_success` / pause classification;
  - the deliverable-gate break at `executor.py:3619-3622`;
  - `_ExecuteStepResult.paused_by_clarification` and `StepClarificationPause`
    emission.
- When the step finishes normally while a sibling is parked: emit
  `StepExecutionRecord` as usual — the station's existing park hook
  `_persist_wave_outcomes_on_park` (`execute.py:513`, added for loop 3c5c)
  already persists non-paused records to CE as `completed`/`failed` when
  `record_iteration` is skipped, so no new persistence path is needed; the
  misclassified siblings in 7e4b simply never produced records. Do not append
  a pause snapshot for the completed sibling.
- A step genuinely cancelled because the wave parks must keep its existing
  behavior (ticket owned by its step); document whether cancellation is a
  pause snapshot or an interruption-only outcome in the code comments.

### 2.2 Step-scoped resume routing, dispatch filter, and inbox dedup (fixes 1.2)

1. **Bind the resume payload to its ticket owner.**
   Replace the Executor-level `_clarification_resume_answer_payload` value
   with a per-step argument: the execute station passes the consumed ticket
   (`ResumeTicket`, carrying `step_id` and payload) into the Executor, and
   only the step with `step.id == ticket.step_id` receives
   `current_input = Command(resume=payload)` and the interrupted-thread reuse
   path (`_select_thread_for_step(..., is_clarification_resume=True)`).
   Sibling steps must not inherit the payload, the marker, or
   `loop_state.resume_ticket.prior_duration_ms`. `loop_state.resume_ticket`
   must be consumed only by the owner (scope it per-step, or store it on the
   rebuilt step action while reconstructing the resume decision in
   `execute.py`).
2. **Do not re-dispatch steps that still have an unanswered ticket.**
   In `execute.py`'s resume wave construction, compute the pending ticket step
   set from `clarification_capture` (or `RelayInbox`) and exclude every step
   that has a pending entry, except the consumed head owner. Steps with no
   pending entry dispatch normally. A parked sibling waits until its own
   ticket reaches head and is answered. This prevents the 17:59:42 duplicate
   `a904` for VKV-04 while `33cb` was unanswered.
3. **Single pending ticket per step/question.**
   In `RelayInbox.enqueue` (or the `_capture_interrupts` call site), if the
   inbox already has an unanswered entry for the same `step_id` with the same
   question signature (kind + normalized question text + options — structural
   fields, no heuristics), do not append a second entry; log the duplicate
   suppression and keep the existing head/ticket. Re-asking the identical
   question after a human answer remains allowed (IG-841 already answered
   guard applies before capture).
4. **Hydration invariant.**
   Resume hydration re-enqueuing unresolved entries is fine, but the
   dequeued head answer must be validated against the owning ticket
   (`ticket.step_id == step.id`); if the ticket has no owner step (planner
   ask), keep the existing planner path. Add an assertion/log when the
   dequeued ticket's owner step is absent from the resume wave.

### 2.3 Pause snapshot semantics and timing (fixes 1.3)

- Add explicit pause metadata on `StepExecution` (e.g. `paused: bool = False`
  and `pause_interrupt_id: str | None = None`, or an equivalent outcome key)
  and set it only for `paused_by_clarification=True` segments.
- For a paused segment: do **not** set `step_error` from
  `_first_tool_error(stream_outcomes)`; keep tool errors in the outcome's
  recoverable-error list if needed, log
  `"Step %s paused awaiting clarification (...)"` instead of
  “completed successfully / with recoverable tool errors”. Consumers that
  need failure state must check `paused` rather than `error`. The
  guided-retry signature input stays unchanged —
  `failure_mode_signature(..., step_error=pause_error, ...)`
  (`executor.py:4046-4055`) keeps receiving tool errors so unproductive
  pauses still classify; only the persisted `StepExecution.error` field is
  cleared for paused segments.
- `success` for a pause snapshot stays a progress signal (IG-843 uses
  `pause_executions` for merged assessment) — classify it explicitly as
  `success=True, paused=True` and update `accumulate_segment_evidence`
  /close-report consumers to ignore `paused` errors. (No keyword heuristics.)
- Duration: compute `duration_ms` per segment as active streaming time
  (`time.perf_counter() - segment_start`), and accumulate prior segments
  explicitly on the step (sum of prior `pause_executions` active durations)
  instead of adding `resume_ticket.prior_duration_ms` from the shared
  `loop_state.resume_ticket`. Park waiting time must never enter
  `duration_ms`. `ResumeTicket.prior_duration_ms` remains only as owner
  metadata populated for that step at capture time.

### 2.4 Step card lifecycle across resume waves (fixes 1.4)

- Make `step_started` emission idempotent per loop/step across resume turns:
  persist started step ids (e.g. in loop state/display projection) so a
  resumed step does not re-emit a fresh `step_started`, or have the binder
  treat repeated `step_started` for an existing step card as an update of the
  same card (reuse card id / stable key) rather than a new create.
- Introduce a paused phase (or `interrupted` / `awaiting_clarification` card
  state) driven by the existing CE `clarification_paused` step progress event
  and/or the park event: when a step pauses, update its card to paused with
  the pending question id; when the answer resumes it, update back to
  running; when it completes, emit one success/error card.
- The misleading “completed successfully / with recoverable tool errors”
  surface for paused segments is the executor log (§2.3) — paused segments
  do not emit a `step.completed` display event today, so the card fix is
  purely additive (paused phase + idempotent started).
- `step_card_reconcile` must also recognize `awaiting_clarification` park
  cards as paused (not stale running) while the clarification is pending.

### 2.5 Clarification-resume goal boundary (fixes 1.5)

- When a turn is a clarification-resume turn (origin=execute, answer payload,
  `clarification_answered`), the goal boundary committed at
  `query/engine.py:1923-1970` must not open a new goal segment with
  `effective_text` (the answer) as `goal_text`. Use the original goal text
  (resolved from CE/loop state) and update the original boundary or extend the
  existing segment; if the parked boundary is already committed
  (`awaiting_clarification`), close/replace it rather than appending another
  `goal_boundary`. Note the ledger semantics: applying a `goal_boundary`
  mutation starts a new card fold (`card_ledger.py:212-215`), so the fix must
  also decide where the resumed turn's cards fold — they belong to the
  original goal's segment, not a phantom one.
- Verify the ledger has one boundary per real goal, with resume answers kept
  in clarification history/messages, not goal text.

---

## 3. Test Plan

- `tests/unit/core/loop/engine/execute/`:
  - shared inbox has sibling clarification while step A finishes normally →
    step A yields `StepExecutionRecord` (not `StepClarificationPause`),
    `paused_by_clarification is False`, `pause_executions` unchanged,
    close report assessed; sibling B yields pause snapshot.
  - deliverable gate does not `break` for step A when only a sibling inbox
    entry exists.
- Resume scoping tests:
  - two-step wave with head ticket owned by `s0`; `s0` receives
    `Command(resume=...)`, `s1` does not receive the payload/marker and does
    not consume `prior_duration_ms` (assert `s1.duration_ms` excludes the
    ticket's prior duration); `s1` with its own unanswered ticket is not
    re-dispatched.
  - duplicate interrupt capture for same step/question does not increase
    `RelayInbox` length; distinct questions still enqueue FIFO.
- Pause metadata tests:
  - paused segment with a recoverable tool error records `paused=True`,
    `error is None` (or separate recoverable field), logs pause text not
    completion; resumed segment duration excludes park wait and other
    tickets' prior durations; `success` semantics documented and asserted.
- Display tests:
  - resume wave emits no second `STEP_PROGRESS` create for an already-started
    step; paused phase appears and later transitions to success; ledger has
    one card per step id across two resume waves.
  - clarification-resume terminal commits no new `goal_boundary` with answer
    text; original goal segment remains authoritative.
- Daemon tests (`packages/soothe-daemon/tests/`): goal-boundary commit for a
  clarification-resume turn reuses the original goal segment (no ghost
  `goal_index` with answer text); `step_card_reconcile` treats
  `awaiting_clarification` cards as parked, not stale running.
- Regression run: `pytest` on the targeted files plus
  `./scripts/verify_finally.sh`.

## 4. Implementation Tasks

- [ ] T1: per-step capture flag in executor; replace shared-head checks at
      `executor.py:3619` and `:3774`; classify/snapshot only paused steps.
- [ ] T2: step-scoped resume payload/ticket in execute→executor path; remove
      cross-step `_clarification_resume_answer_payload` / `loop_state.resume_ticket`
      bleed; filter resume wave to exclude steps with pending tickets.
- [ ] T3: `RelayInbox` per-step/question duplicate guard and hydration
      validation.
- [ ] T4: pause metadata on `StepExecution` + `step_error`/log/duration
      semantics (`executor.py:3886+`, `:3672/:4099`).
- [ ] T5: display step card idempotence + paused phase; reconcile paused
      cards while awaiting clarification.
- [ ] T6: clarification-resume goal boundary fix in daemon query engine.
- [ ] T7: targeted tests + `verify_finally` green.

## 5. Out of Scope / Already Covered

- Outcome evidence (`final_answer`, `last_action_tool`, `landed_evidence`),
  unassessed close reports, fast-model fallback, eval lineage window,
  already-answered guard and one-shot ask_user resume marker live in
  IG-843/IG-845 and are not repeated here.
- `StepNode.retry_count` is the Eval-retry counter (root_eval); executor
  dispatch retries are intentionally not stored there (loop 7e4b's
  `VKV-01` overloaded retries showing `retry_count=0` is not a defect).
