# Unified Goal Follow-On — One Path, One Guard for Plan and Ask

**Status**: Draft (Slices 1-4 and 5 implemented 2026-11-30; slice 5 —
clarification orphan conversion — speced in RFC-LOOP-023 §13a / IG-LOOP-021;
see "Implementation Status")
**Date**: 2026-11-30
**Origin**: Loop `01a22a69-1ef6-7760-9aad-41e0710cb308` ("b308") diagnosis: a
goal run in ask mode produced a diagnosis whose completion text said
"implementation remains pending", the goal boundary was committed as
`completed`, the client follow-up bar ("Execute in agent mode") only flipped
the composer mode, and implementation required the user to manually type a
new input 4 minutes later — as a fresh goal with no lineage to the original.

## Requirement

Plan and ask modes must share **one path and one defensive line** for the
"answer/plan produced → execution continues" transition. Today that
transition exists only for plan-mode approve, as an ad-hoc mechanism
(`follow_on_exec`), while ask mode has none.

## Problem

### Current plan-mode path (the good precedent, but private)

1. Plan review approve sets `ctx.scratch.follow_on_exec`
   (`sloop/plans/plan_mode_review.py:341`) — `{goal_prompt, plan_path}`.
2. The terminal path `_finalize_plan_mode_approve`
   (`sloop/stations/completion/finalize.py:346-423`) attaches it to the
   `completed` wire event.
3. The daemon captures `follow_on_exec` from `STRANGE_LOOP_COMPLETED`
   (`soothe_daemon/query/engine.py:1576-1610`); guarded by
   `turn_completed`, it auto-enqueues an exec goal via
   `_loop_input_dispatcher.enqueue` with `_auto_enqueued_exec: True` and a
   consume-once semantic against re-entrant finally.
4. The client only aligns the composer badge ("Plan approved — the execution
   goal follows in agent mode.", `soothe_cli/tui/app/_execution.py:345-355`)
   — the flip "is not the execution mechanism".

Design decisions worth inheriting: the continuation prompt is built
runner/daemon-side (which owns goal context); the client expresses intent,
never content; `turn_completed` guards against crash/timeout auto-continue.

### The gaps

- **Ask mode has no continuation channel.** Ask is a read-only interaction
  mode (`orchestrator/routing.py` routes plan to `plan_review`; ask
  short-circuits root_eval to finalize). `node_goal_completion`
  (`finalize.py:574`) runs the normal synthesis and the goal boundary is
  committed `status=completed` at turn terminal
  (`Committed goal boundary ... status=completed`,
  `soothe/display/loop_card_manager.py:649`) — even when the completion
  report itself declares implementation pending. After that, there is no
  "continue this goal" path; the next input starts a new goal.
- **The client follow-up bar is a mode flip, not an execution surface.**
  `ModeFollowUpBar` ("Draft a plan" / "Execute in agent mode") is mounted
  after an ask answer (`soothe_cli/tui/textual_adapter.py:4973-4981`) but
  its apply only calls `apply_composer_mode`
  (`soothe_cli/tui/widgets/messages/mode_followup_bar.py:245-254`). The user
  must type the next turn themselves — the b308 expectation mismatch.
- **Two divergent terminal shapes.** Plan approve finalizes through
  `_finalize_plan_mode_approve` (skip synthesis, carry follow_on_exec); ask
  finalizes through `node_goal_completion` (full synthesis, no follow_on).
  Any future mode (or a plan-review "revise" flow) would grow a third shape.

## Design Decisions

| Decision | Choice |
|---|---|
| Wire contract | **One field**: `completed.follow_on` (generalizes `follow_on_exec`), a validated structure `{follow_on_id, kind, goal_prompt, plan_path?, interaction_mode, confirmation}` |
| Producers | **Per-mode, behind one seam**: plan approve and ask finalize each build a `follow_on`; both attach it in the same place the completed event is emitted |
| Continuation prompt | **Always runner/daemon-built** (goal context lives there); the client never concatenates continuation text |
| Daemon consumer | **One enqueue branch** (generalizes engine.py:1576) consuming any `follow_on` regardless of producing mode |
| Confirmation | `confirmation: "auto"` (plan approve — enqueue immediately) vs `"user"` (ask — park as goal-level pending handoff; enqueue on explicit user confirm) |
| Pending handoff persistence | The pending follow-on is persisted **on the goal record / boundary mutation** before the stream ends — not held in client state |
| Goal semantics | Goal boundary gains an additive state `handed_off` (answered, execution pending) alongside `completed`; a confirmed follow-on turn is a **continuation of the same goal lineage**, not an unrelated new goal |
| Client | `ModeFollowUpBar` becomes the **pure UI face of a pending follow-on**: confirm → send a follow-on-confirm signal; dismiss → mark the handoff dismissed. Mode flip is retained only as a badge side effect |
| Composer modes | Stay sticky input preferences only — never the execution mechanism (unchanged from the Bug #3 conclusion) |
| Migration | Additive: `follow_on_exec` → `follow_on` rename with a read alias on the daemon side for one release; old loops replay as today (no pending handoffs) |

## Architecture

```
                PRODUCERS (per-mode, one seam: attach to `completed`)
plan:  plan_mode_review approve ──► follow_on{kind:exec, mode:agent,
                                      confirmation:auto, plan_path}
ask:   node_goal_completion ──► follow_on{kind:exec, mode:agent,
        (verdict ≠ implemented)    confirmation:user, goal_prompt}
clarification: daemon orphan-  ──► follow_on{kind:exec, mode:agent,
        answer conversion            confirmation:auto, goal_prompt=
        (answer for an already-      origin goal text + Q&A,
        terminal goal; slice 5)      follow_on_id=fol_clar_*}
                │
                ▼  single completed wire event carries `follow_on`
        ┌─────────────── DAEMON (one consumer, one guard line) ───────────────┐
        │ engine stream loop:                                                  │
        │   capture follow_on from STRANGE_LOOP_COMPLETED (before coalescer)   │
        │   GUARD: turn_completed ∧ follow_on ∧ not already consumed           │
        │   confirmation=auto  → enqueue exec goal now                         │
        │   confirmation=user  → persist pending handoff on goal record        │
        │                         (goal boundary mutation: handed_off)         │
        │ clarification orphan (input-time): answer + goal not parked →        │
        │                         same enqueue branch with fol_clar_* id       │
        │ follow-on-confirm signal from client → enqueue (same branch)         │
        │ enqueue payload: text=goal_prompt, interaction_mode=follow_on.mode,  │
        │                  _follow_on_id=<id> (idempotency), _continues_goal=  │
        │                  <goal boundary ref>                                 │
        └──────────────────────────────────────────────────────────────────────┘
                │
                ▼
        client: ModeFollowUpBar = read-only intent surface on pending handoff
        (confirm / dismiss); composer mode flip stays badge-only
```

### The single defensive line (invariants)

All guards live in **one place** — the daemon stream loop's follow-on branch.
Every producer and the client are structurally unable to bypass it:

1. **Terminal-only**: enqueue requires `turn_completed` (crash/timeout never
   auto-continues) — inherited from the Bug #3 guard.
2. **Consume-once idempotency**: `follow_on_id` is stamped on the enqueued
   input; the pending-handoff record stores it and the branch refuses a
   second enqueue for the same id (replay, re-entrant finally, and
   double-click confirm all collapse to one goal).
3. **Persist-before-surface**: the pending handoff (and the `handed_off`
   boundary state) is written before `stream.end`/idle, so a client that
   reconnects or resumes sees the same pending handoff — the same
   persist-before-apply contract introduced for goal boundaries.
4. **No client-side content authority**: the bar sends only
   `{confirm, follow_on_id}` / `{dismiss, follow_on_id}`; the daemon refuses
   a confirm for an id it did not issue.
5. **Lineage**: the continuation turn carries `_continues_goal` (reference to
   the origin goal boundary) so display folding groups it under the same
   goal instead of starting a new segment.

## Wire Contract Changes

### Runner → daemon (`completed` event)

```python
# before (plan only)
result.follow_on_exec = {"goal_prompt": ..., "plan_path": ...}

# after (all modes)
result.follow_on = {
    "follow_on_id": "fol_<uuid>",        # minted by the runner
    "kind": "exec",                      # extensible: "plan" later
    "goal_prompt": str,                  # runner-built continuation prompt
    "plan_path": str | None,             # plan producer only
    "interaction_mode": "agent",         # mode of the continuation turn
    "confirmation": "auto" | "user",     # plan=auto, ask=user
}
```

`follow_on_exec` is removed from the runner; the daemon reads `follow_on`
with a one-release alias for `follow_on_exec` (mapped to
`confirmation="auto"`).

### Ask verdict (implementation note)

The original design had the agent self-declare an ask verdict
(`outcome: diagnosis | implemented | mixed` + `follow_on_prompt`). During
implementation this was simplified: an agent self-assessment via structured
synthesis output is an unreliable dependency, and the *operator* is already
the decision authority for `confirmation="user"` handoffs. So the ask
producer attaches `follow_on` (`confirmation="user"`,
`goal_prompt=<original request>`) on **every** ask-mode completion; no prose
is sniffed and no verdict field exists. Execution only starts on the
operator's explicit confirm.

### Client → daemon (new signal, reuses the input channel)

```python
{"type": "follow_on_confirm", "follow_on_id": str}   # enqueue per guard line
{"type": "follow_on_dismiss", "follow_on_id": str}   # mark handoff dismissed
```

Both are routed through the daemon's follow-on branch; neither carries text.

## Goal Semantics

- Boundary mutation `data_json` gains `status: "handed_off"` and optional
  `pending_follow_on` (the parked follow-on minus its prompt? no — the full
  structure, so resume can re-surface the bar after a client restart).
- `fetch_loop_history` segment folding and `repair_goal_segment_cards` treat
  `handed_off` exactly like `completed` for segment termination; the TUI goal
  tree renders it as "answered — execution pending".
- The confirmed continuation turn's boundary commits with
  `continues_goal: <origin boundary ref>`; folding keeps one lineage.

## Client Changes (`ModeFollowUpBar`)

- Mount condition: an ask/plan goal ended with a **pending follow-on**
  (delivered via the boundary mutation), not merely "ask turn completed".
- Options collapse to the two transitions of the pending handoff:
  - "Execute in agent mode" → `follow_on_confirm` (daemon enqueues with the
    follow_on's `interaction_mode`);
  - "Draft a plan" → daemon re-issues the same follow_on with
    `interaction_mode="plan"` (plan producer path; its approve then walks the
    existing exec continuation). The client asks for this by confirm with
    `as_mode="plan"` — still no client-side text.
- Composer mode flip remains as a badge side effect of the confirm, matching
  the plan-approve behavior today.
- Plan mode keeps its review card as the confirm surface (`auto` handoffs
  never mount the bar).

## Phased Implementation

| Slice | Scope | Notes |
|---|---|---|
| 1 | Runner contract: `follow_on` structure + plan producer migrates + daemon reads with alias; plan behavior byte-identical | Small; soothe + soothe-daemon |
| 2 | Ask producer: structured verdict in ask template + `node_goal_completion` attaches `confirmation="user"` follow_on; daemon parks pending handoff + `handed_off` boundary state; confirm/dismiss signals; ModeFollowUpBar rewire | Medium; spans runner, daemon, CLI |
| 3 | Lineage folding: `continues_goal` in boundary + segment folding/goal-tree grouping for continuation turns | Medium; display layer |
| 4 (optional) | `kind: "plan"` follow_on so "Draft a plan" is a first-class handoff instead of a re-issued exec | Can defer |
| 5 | Clarification orphan conversion (park-integrity companion): an answer arriving for an already-terminal goal converts to a `confirmation="auto"` follow_on enqueue with `fol_clar_*` id and a seeded `goal_prompt` (origin goal text + Q&A); pairs with the completion park gate so an parked goal is never completed underneath a pending ask | Speced in RFC-LOOP-023 §13a / IG-LOOP-021; incident bf99 |

Each slice is independently shippable; slice 1 alone changes no user-visible
behavior (existing tests pin plan approve e2e).

## Testing Strategy

- Runner unit tests: follow_on schema validation; plan producer output
  unchanged; ask verdict mapping (`diagnosis/mixed/implemented` × prompt
  present/absent) — table-driven, no prose sniffing.
- Daemon tests: the single branch is exercised **parametrized over
  producer mode** (plan-auto and ask-user fixtures drive the same code path —
  this is the contract that modes share one path); guards asserted
  individually: turn not completed → no enqueue; duplicate follow_on_id →
  single goal; confirm for unknown id → refused; dismiss persists.
- Boundary/display tests: `handed_off` folding, resume re-surfacing the bar
  from the persisted handoff, lineage grouping under `continues_goal`.
- CLI tests: bar renders only on pending handoff; confirm/dismiss wire
  payloads; badge-only mode flip preserved.

## Non-Goals

- No change to composer mode semantics, Shift+Tab cycling, or slash-mode
  prefixes — they remain sticky input preferences.
- No auto-continue without user consent for ask mode; `confirmation="user"`
  is a hard invariant of the ask producer.
- No new daemon RPC surface beyond the two confirm/dismiss signals on the
  existing loop input channel.

## Implementation Status

### Slice 1 (implemented 2026-11-30)

- **Runner contract**: `FollowOn` model added to
  `sloop/state/schemas.py` (`follow_on_id`/`kind`/`goal_prompt`/`plan_path`/
  `interaction_mode`/`confirmation`); `PlanResult.follow_on_exec` replaced by
  `PlanResult.follow_on`. Scratch field renamed (`runtime_context.py`);
  `StrangeLoopCompletedEvent` wire field renamed (`events/catalog.py`);
  the runner serializes the handoff via `_follow_on_wire`
  (`runner/_runner_strange_loop.py`).
- **Plan producer**: `plan_mode_review.py` mints
  `FollowOn(follow_on_id="fol_<hex>", kind="exec", interaction_mode="agent",
  confirmation="auto", ...)`.
- **Finalize**: all three carry points (`_finalize_plan_mode_approve`,
  the `node_goal_completion` short-circuit, and the normal-completion attach)
  renamed to `follow_on`.
- **Relay channel**: projection serializes via `_serialize_model`; hydrate
  rebuilds through `_deserialize_follow_on`, which wraps the one-release
  legacy relay-state shape (`follow_on_exec` → `confirmation="auto"`, minted
  `fol_legacy_*` id) without a broad except (graph-interrupt guard test).
- **Daemon**: `_extract_follow_on` helper reads `follow_on` with the
  `follow_on_exec` alias; the single enqueue branch consumes any producer,
  stamps `_follow_on_id` on the enqueued input, and the router passes
  `follow_on_id` through to the runner input.
- **CLI**: the completed-event consumer reads `follow_on` with the legacy
  alias; `_plan_approve_follow_on_pending` spinner behavior unchanged.
- **Not yet implemented** (slices 2–4): ask producer + structured verdict,
  `confirmation="user"` parking + confirm/dismiss signals + `handed_off`
  boundary state, client bar rewire, lineage folding (`continues_goal`).

### Slices 2–4 (implemented 2026-11-30)

- **Ask producer** (`finalize.py`): every ask-mode completion mints
  `FollowOn(confirmation="user", goal_prompt=<original request>)` on the
  `completed` event (verdict self-assessment dropped — see the note above).
  Agent-mode and plan-mode completions carry none.
- **Daemon parking**: the engine's follow-on branch parks `confirmation="user"`
  handoffs (`follow_on_park`, consumed once) instead of enqueueing; the park
  is a **durable dispatcher row** (`follow_on_park` entry) so
  `recover_pending_inputs` restores the registry after a restart. The goal
  boundary commits with `status="handed_off"` and `pending_follow_on` (new
  boundary data keys; snapshot `status` flows to the CLI unchanged).
- **Confirm/dismiss**: new `loop_follow_on` RPC (`action: confirm|dismiss`,
  `as_mode: agent|plan`) → durable dispatcher entries → control-plane branch
  in `_process_loop_input_message` (no checkpoint bind, no running
  broadcast, no turn). Confirm validates the id against the parked registry
  (`d._pending_follow_ons`), consumes it, and enqueues the continuation
  goal turn (`interaction_mode="plan"` for `as_mode="plan"` — plan review
  approve then walks the existing exec continuation).
- **Lineage**: the continuation turn's input carries `_follow_on_id` →
  `LoopRunRequest.follow_on_id` → its goal boundary records `follow_on_id`,
  linking it to the origin handoff (additive boundary key; deep goal-tree
  grouping deferred).
- **Client**: `ModeFollowUpBar` is now the pending-handoff surface — options
  confirm with `as_mode` (agent / plan), Esc dismisses daemon-side; composer
  mode flip stays a badge side effect. New `WebSocketClient` /
  `DaemonSession` methods (`send_follow_on_confirm` / `..._dismiss`); app
  hooks `confirm_pending_follow_on` / `dismiss_pending_follow_on`; the bar
  re-mounts on resume from the `loop_history_fetch` response's
  `pending_follow_on` field.

### Slice 5 (implemented 2026-11-30, IG-LOOP-021)

- **Clarification orphan conversion** — a clarification answer arriving for a
  goal that already reached a terminal state (the bf99 incident: a
  human-deferred ask was orphaned when the coverage path completed the goal
  underneath it). The daemon's input-time branch converts the answer into a
  `confirmation="auto"` follow_on enqueue (`follow_on_id=fol_clar_<hash>`,
  `goal_prompt` = origin goal text + embedded Q&A block) through the same
  consumer line. Companion park gate (goal completion forbidden while a
  human-deferred clarification is unanswered; boundary may commit
  `awaiting_clarification`) and the CE goal-creation seed invariant are
  specified normatively in RFC-LOOP-023 §13a; implementation plan is
  [IG-LOOP-021](../impl/loop/IG-LOOP-021-clarification-park-integrity.md).

### IG-LOOP-022 (implemented 2026-12-04)

- **Mode-faithful surface + supersession** — `FollowOn.origin_mode` (the
  producing goal's mode) flows on the wire; the client bar seeds its
  highlighted default from it (agent-origin → "Execute in agent mode" first,
  ask-origin → plan-first ladder, legacy parks unchanged).
  `_answered_follow_on` now seeds `goal_prompt` with the origin goal text +
  Q&A block (same contract as the fol_clar orphan conversion) instead of the
  bare answer. An organic user input starting a new goal turn voids the
  loop's parked follow-on daemon-side (enqueue-originated and
  clarification-answer inputs are exempt), and the client removes any mounted
  bar on organic submit. Clarification-resume turns retitle step cards with
  the restored original goal (`goal_restored` display event).
  Spec: [IG-LOOP-022](../impl/loop/IG-LOOP-022-follow-on-surface-and-supersession.md).

### Verification (slices 2–4)

- soothe: loop/runner/wire units 1627 passed (incl. new ask-producer tests:
  ask mints user-confirmed handoff, agent mints none); ruff clean on changed
  files.
- soothe-daemon: 1485 passed (incl. new follow-on signal tests: park/confirm/
  dismiss/mismatch/malformed, router `loop_follow_on` validation); ruff clean.
- soothe-cli: 1615 passed (incl. rewritten follow-up-bar tests pinning the
  confirm/dismiss contract); soothe-client: 371 passed.

### Verification

- soothe: relay/plans/state/orchestrator/stations/runner/engine/wire units
  green (582 + 322 + 55 + 34 targeted runs); ruff check/format clean on
  changed files; mypy clean on the changed lines (remaining file-level
  errors are the known baseline classes: soothe_nano import-untyped stubs,
  mixin attr-defined).
- soothe-daemon: follow-on extraction unit tests (new) + router loop-input
  + query suites green; ruff clean.
- soothe-cli: thinking-row spinner + HITL handoff suites green.

