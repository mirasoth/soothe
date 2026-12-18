# IG-846: Sloop state, clarification, and recovery fidelity

> Implementation guide for the five sloop defects exposed by loop 7e4b
> (`01a2833a-6eaa-7930-9562-03d38b827e4b`, root step `TCO-01` → `VKV-01..05`):
> the loop oscillated through clarification pauses for ~80 minutes without
> completing any action step except `VKV-03`. Line references verified against
> HEAD `84b4b7ace`.
>
> **Crate/Module**: `packages/soothe` (`sloop/engine/execute/executor.py`,
> `sloop/stations/execute/execute.py`, `sloop/relay/{inbox,relay,channel,ticket}.py`,
> `sloop/eval/step_close_report.py`, `context/models.py`,
> `display/{card_binder,card_ledger}.py`) + `packages/soothe-daemon`
> (`display/{loop_card_manager,loop_card_ledger,step_card_reconcile}.py`,
> `server/handlers.py`, `query/engine.py`).
> **Related IGs**: IG-843 (pause snapshots / cross-segment evidence),
> IG-845 (close-report content), IG-841 (answer authority), IG-812 (park
> boundaries), IG-825 (pause termination budgets). Orthogonal to IG-845.
> **Rules**: persistence-and-loops.md rule 15; code-style.md rules 9/17/18
> (structural classification only); development-process.md rules 1/4/5/6.
> **Language**: Python 3.11+ (no new dependencies)
> **Status**: Implemented

---

## 1. Problem

All five defects come from one root confusion: **wave-level state treated as
step-level state** on the clarification pause/resume path, plus the daemon
folding each resume turn into a new goal segment.

### 1.1 Sibling pauses: shared-inbox head parks completed steps

Four gates in the executor read the **wave-level** inbox head
(`self._clarification_capture.head`, i.e. `relay.inbox`, shared by all steps)
instead of "did *this* stream capture an interrupt for *this* step":

| Gate | Site |
|---|---|
| `_pending_interrupts` discards `_captured`, tests `capture.head is not None` | `executor.py:1304-1322` |
| `_resumable_stream` `except GraphInterrupt` early return on `capture.head` | `executor.py:1467` |
| deliverable-retry loop break | `executor.py:3618-3622` |
| `captured_clarification` classification | `executor.py:3772-3775` |

So when any sibling parks, every other finishing step is marked
`paused_by_clarification=True` (`executor.py:4091`), yields
`StepClarificationPause` (`executor.py:2916-2920`) instead of a record, and
stays `active` in CE. Re-dispatched on every resume, it becomes a zombie
(7e4b: `VKV-01` "completed" 4× yet stayed `active`; 1-tool segments), and each
zombie snapshot evicts real work from the bounded ring
(`_MAX_PAUSE_EXECUTIONS = 4`, `execute.py:619`). The `Fix 4` comment
(`executor.py:4028-4053`) only resets the circuit breaker, not the
misclassification.

### 1.2 Resume payload and ticket bleed across steps

`_clarification_resume_answer_payload` and `loop_state.resume_ticket` are
Executor singletons (`executor.py:422/485`, consumed at `:3090-3093`,
`:3150`, `:3383`, `:3528`); whichever step streams first eats them. 7e4b:
`VKV-03` completed with `duration_ms = VKV-04`'s ticket prior (739777) + its
own 118596. `RelayInbox.enqueue` (`inbox.py:41-64`) has no duplicate guard, so
a re-dispatched step stacks a second ticket for the same unanswered question
(`queue_len=2`), and each fresh relay re-hydrates all unresolved entries
(`hydrate_inbox` → `enqueue`; `channel.py` / `relay.py:600-660`).

### 1.3 Pause snapshots look like failures with inflated durations

- `elif has_tool_error:` (`executor.py:3884`) lacks a `not captured_clarification`
  guard → paused records persist `error` from a stale tool failure and
  `had_recoverable_tool_errors=True` (`:4082`) while `success=True`; logs say
  "completed …". (`StepExecution` has no `success` field — it lives on the
  record; the snapshot copies `error` verbatim, `execute.py:626-642`.)
- `duration_ms = active + prior_duration_ms` (`executor.py:3672/4097/4109`)
  adds the consumed ticket's prior duration — normally the owner's previous
  pause segment (`step_start_perf = start` at `executor.py:3386/3531`, so each
  active segment appears both as a snapshot's own active time and as the next
  snapshot's prior), or another step's entirely (defect 1.2: a 5s segment
  reported 1,073,778 ms). Summing snapshots therefore double-counts segment
  actives.

### 1.4 Step cards duplicate per resume wave; no paused card

7e4b `display_card_mutations`: 14 `step_progress` creates for 6 step ids
(`VKV-01 running ×4`, `VKV-04 ×4`, `VKV-05 ×2` …), fresh `msg-*` ids, no
paused/interrupted card, no completion for `VKV-01/04/05`. Root cause:
- `started_step_ids` dedup is per station run (`execute.py:1146,1163-1165`),
  so every resume turn re-emits `step_started`, and the binder creates a fresh
  running card (`card_binder.py:447-458`).
- Card-id reuse (`align_cards_preserving_ids`, key `step:{step_id}`) only sees
  the **live segment** (`loop_card_manager.py:478-490`), and each
  `goal_boundary` resets the ledger fold (`card_ledger.py:255-263`) — so
  resume-turn cards always land as fresh creates, defeating the executor's own
  assumption at `executor.py:2908-2919` ("resume re-attaches to the existing
  card").
- The paused signal never reaches the display: CE `clarification_paused`
  (`execute.py:1574`) is CE-only; `step_card_reconcile` has no paused phase
  (`_TERMINAL_PHASE_BY_STATUS`, `step_card_reconcile.py:24-30`) and keeps
  running cards while `runner_active or clarification_pending` (`:55-58`).

### 1.5 Each answered clarification becomes a ghost goal segment

Every owned turn terminal commits a `goal_boundary` with
`goal_text=effective_text` (`engine.py:1927-1972`, guarded by
`effective_loop_id and owns_turn`; the answer text is built at
`:1274-1283`). 7e4b boundaries:
`goal_index 0` = original goal, then ghost goals `"Build isolated overlay
(Recommended)"`, `"Finish both (Recommended)"`, `"Tool approval: …"` — all
`awaiting_clarification`/`cancelled`, none the real goal. The ledger is
append-only per boundary (`loop_card_ledger.py:169-197`;
`goal_index = len(ledger.boundaries)`), so the ghost text and duplicated
segments cannot be corrected with existing APIs.

---

## 2. Design

### 2.1 Per-step capture (fixes 1.1)

Thread the real `_capture_interrupts` result through all four gates:
`_PendingInterruptFetch` carries `captured_for_step` (this stream captured,
for this `step_id`) instead of `capture.head is not None`; `_resumable_stream`,
the deliverable break, and `captured_clarification` use it. A step finishing
while a sibling parks yields a normal `StepExecutionRecord` — the existing
park hook `_persist_wave_outcomes_on_park` (`execute.py:513`) already
persists it; no new path needed, and no pause snapshot for it.

### 2.2 Step-scoped resume + dispatch filter + inbox dedup (fixes 1.2)

1. Bind the resume payload to the ticket owner. `ResumeTicket` carries **no
   payload** (`ticket.py:15-29`); the payload is built in `execute.py:848-855`
   from `consume_answer_batch` (`relay.py:520-573`). Pass a per-step input
   (e.g. `StepResumeInput(step_id, payload)`) into the executor: only the
   owner gets `Command(resume=payload)`, the ask_user marker, the
   interrupted-thread reuse, and `prior_duration_ms`.
2. Exclude steps with a still-unanswered ticket from dispatch: filter
   `ready_steps` in `Executor.execute` (`executor.py:1918`, applied via a
   `blocked_step_ids` set) — there is no "resume wave" to rebuild in
   `execute.py`; keep `decision.steps` intact. The existing head check at
   `execute.py:1559` still routes the wave to `await_clarification`.
3. One pending ticket per step/question: `RelayInbox.enqueue` drops an
   unanswered duplicate with the same structural question signature
   (kind + normalized text + options; no heuristics).
4. Validate the dequeued head against `ticket.step_id` on resume (planner-ask
   tickets keep their existing path).

### 2.3 Clean pause snapshots (fixes 1.3)

- Add `paused: bool = False` (+ optional `pause_interrupt_id`) to
  `StepExecution`; set only for `paused_by_clarification=True` segments.
- Guard `elif has_tool_error:` with `not captured_clarification`; log a paused
  line instead of "completed …"; persist `error=None/error_type=None` in the
  pause snapshot; force `had_recoverable_tool_errors=False` for pauses.
  `failure_mode_signature` (`executor.py:4024-4053`) keeps the tool error so
  guided-retry classification is unchanged.
- Duration per segment: store **segment-local** active time on snapshots and
  derive the step total once (`sum(segment durations) + current segment`) —
  never sum the cumulative values; park wait never counts;
  `ResumeTicket.prior_duration_ms` stays owner-only metadata.

### 2.4 One step card, with a paused phase (fixes 1.4)

- Within one segment, duplicate `step_started` already merges
  (`merge_step_progress`); the duplicates come from the per-turn re-emit **plus**
  the boundary reset (1.5). Fixing 2.5 (cards stay in the original goal
  segment) lets the stable `step:{step_id}` key reuse/update the running card;
  also persist started-step ids (or rely on the binder) so resume does not
  re-emit `step_started`. Cross-segment `update` is impossible today
  (`card_ledger.py:267-269` raises on unknown ids after a reset).
- Add a display-facing paused signal — CE progress never reaches the binder.
  Either emit `step.paused` alongside `StepClarificationPause`, or handle
  `ClarificationRequestedEvent.step_id` in the binder. Paused → running on
  resume → one success/error card on completion.
- `step_card_reconcile`: map parked cards to a paused phase — expose paused
  state from CE (`active` + non-empty `pause_executions`, or
  `clarification_pending`), extend `_TERMINAL_PHASE_BY_STATUS`, keep
  `step_may_run = runner_active or clarification_pending` semantics.

### 2.5 One boundary per real goal (fixes 1.5)

- On a clarification-resume terminal — detect via the `clarification_answer`
  flag already in `run_query` scope (`engine.py:1142-1143`), **not**
  `follow_on_id` (orphan-converted answers at `handlers.py:483-485` are
  legitimate new goals) — commit the boundary with the **original** goal text
  (last boundary's `goal_text`, the same lookup as `handlers.py:308`, or the
  CE goal; the runner's `goal_restored` event is not forwarded to the daemon).
- Close/replace the trailing `awaiting_clarification` boundary in place
  instead of appending a new one: add ledger support to rewrite the trailing
  boundary (consistently folded by `_recompute_segments`,
  `history_segments`, `fetch_loop_history`), keeping one boundary per goal
  with the resumed turn's completion/duration/tokens. Do **not** skip the park
  boundary at park time — IG-812 orphan detection reads it
  (`handlers.py:306`).

---

## 3. Test Plan

- `packages/soothe/tests/unit/core/loop/engine/execute/`: sibling parks while
  step A finishes → A yields a record, no snapshot, close report assessed;
  all four gates per-step; resume payload/marker/prior-duration reach only the
  owner; `blocked_step_ids` excludes unanswered-ticket steps while
  `decision.steps` stays intact; duplicate enqueue suppressed, distinct
  questions FIFO; paused snapshot has `paused=True`, `error=None`,
  `had_recoverable_tool_errors=False`; segment durations sum without
  double-counting.
- Display: no second create for an already-started step across resume waves;
  paused phase appears then transitions; one card per step id.
- `packages/soothe-daemon/tests/unit/`: clarification-resume terminal closes
  the parked boundary (no ghost `goal_index`/answer text, one boundary per
  goal); orphan detection still sees `awaiting_clarification` at park;
  reconcile maps parked cards to paused.
- `./scripts/verify_finally.sh` green.

## 4. Implementation Tasks

- [x] T1: per-step capture flag through all four executor gates
      (`executor.py:1304-1322`, `:1467`, `:3618`, `:3772`).
- [x] T2: step-scoped resume input (payload + owner step id) and
      `blocked_step_ids` dispatch filter in `Executor.execute`.
- [x] T3: `RelayInbox` per-step/question duplicate guard + head validation.
- [x] T4: pause snapshot metadata, error/log/duration semantics
      (`executor.py:3884+`, `:3672/:4097/:4109`, `execute.py:626-642`).
- [x] T5: step-card idempotence + paused phase (display-facing signal) +
      reconcile paused cards.
- [x] T6: daemon boundary close/replace for clarification-resume turns
      (ledger support + original goal text).
- [x] T7: targeted tests + `verify_finally` green.

## 5. Implementation notes (deviations from the design)

- **Own-ticket fallback (T1).** Classification is `capture_state.captured_for_step
  or _step_has_pending_ticket(step.id)` — this step's *own* capture flag or
  this step's *own* queued entry, never the shared head. The fallback is
  defense-in-depth behind the `blocked_step_ids` filter (a re-dispatched step
  whose own ticket is still queued parks on it instead of completing), and it
  keeps the existing direct-enqueue test seams faithful.
- **Duration source (T4).** Prior segments come from the station-collected
  `pause_executions_by_step` snapshots (now segment-local), not from
  `loop_state.resume_ticket`; the ticket's `prior_duration_ms` stays owner
  metadata. Paused records carry active-only durations so snapshot sums never
  double-count.
- **Card idempotence via merge (T5).** No persisted started-id set: the T6
  segment merge rewrites a resumed turn's duplicate step-card `create` into an
  `update` of the pre-park card (stable `step:{step_id}` key), so the
  re-emitted `step_started` and the paused transition fold onto one card.
- **Paused display signal (T5).** The binder consumes the existing
  `soothe.loop.clarification.requested` wire event (newly allowed into card
  ingest) instead of a new `step.paused` event type — no protocol/client
  changes. `step_card_reconcile` maps parked cards to `paused` while a
  clarification is pending and the runner is idle.
- **Boundary close (T6).** `commit_goal_boundary(clarification_resume=True)`
  closes the trailing `awaiting_clarification` boundary via the new
  `LoopCardLedger.rewrite_last_boundary` (original goal text kept, durations
  and tokens summed, segments merged with per-step card id remapping); it
  falls back to the append path when the loop is not parked. A resume turn
  that parks again rewrites the same boundary — `goal_index` no longer grows
  per answer cycle. IG-812 park durability is untouched.
- **Found and fixed during implementation:** the GraphInterrupt captured-path
  log crashed on a threadless ticket (`capture.head_ticket.thread_id[:24]`);
  it now logs the stream's own ticket.
- **Post-implementation consolidation pass (behavior unchanged).** The
  resume contract is now one `StepResumeRouting` object (owner step + payload
  + blocked ids) instead of three parallel Executor params;
  `RelayInbox.pending_step_ids()/has_pending_ticket()` is the single source
  for "which steps have an unanswered ticket" (executor fallback and station
  both call it); the station's paused set comes from the wave's
  `StepClarificationPause` events rather than an inbox scan; the display
  paused phase is a shared contract (`soothe.display.paused_step`:
  event type + phase + summary + step-id predicate) consumed by the binder,
  the ingest whitelist, and `step_card_reconcile` (plus a `park_pending`
  context property); the boundary rewrite's card merge is a pure function
  (`card_ledger.rewrite_boundary_tail`) with `LoopCardLedger._resequenced`
  shared with `replace_with`; and the manager splits
  `close_parked_boundary()` (returns False when not parked) from
  `commit_goal_boundary()` — the query engine tries the close first on an
  in-place answer and falls back to the append. The dependency-mode dispatch
  re-derivation also had a latent bug that dropped the blocked filter after
  the breaker pass; both modes now share the one filter.

## 6. Out of Scope / Already Covered

- Close-report content, fast-model fallback, eval lineage, already-answered
  guard, one-shot ask_user marker: IG-843/IG-845.
- `StepNode.retry_count` is the Eval-retry counter; executor dispatch retries
  are intentionally not stored there (`VKV-01 retry_count=0` is not a defect).
- Orphan-answer conversion to continuation goals (`handlers.py:261-340`) is
  intentional and untouched.
