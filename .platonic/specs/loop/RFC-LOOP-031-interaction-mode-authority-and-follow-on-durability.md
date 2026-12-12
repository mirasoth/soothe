# RFC-LOOP-031: Interaction-Mode Authority and Follow-On Durability

**Status**: Implemented
**Date**: 2026-12-12
**Kind**: Implementation Interface Design
**Owner**: sloop / daemon / cli
**Related**: RFC-LOOP-023 (clarification relay), RFC-LOOP-027 (plan artifact + human review), RFC-SLP-001 (graph topology), RFC-DAEM-005 (loop IPC)
**Implementation guide**: [IG-839](../../impl/IG-839-interaction-mode-authority-and-follow-on-durability.md)
**Origin**: loop `c5a4` post-mortem and the mode state-machine analysis in
`.platonic/drafts/2026-12-12-interaction-mode-state-machine-analysis.md` (r2).

---

## 1. Problem

`agent` / `plan` / `ask` are one concept with five copies (§2). The copies disagree
on the paths that matter most:

1. **Resume turns** (`Command(resume=…)`, orphan `goto`, static-breakpoint resume)
   never pass `enter_loop`, the only writer of the graph channel
   `interaction_mode`. The runtime context keeps the **wire** mode while the
   channel keeps the **persisted goal** mode. `root_eval` reads the context, the
   routing edges and `finalize` read the channel.
2. **Clarification-answer turns** carry the client composer's sticky mode. An
   `ask` goal parked on a question can therefore resume in `agent`/`bypass` mode
   and reach `DISPATCH` — read-only protection is a property of the composer
   badge, not of the goal.
3. **`ask` has no routing guard**: only `root_eval`'s context check stands between
   an ask goal and mutating execution.
4. **Wired-subagent goals skip plan review**: `route_after_enter` has no
   read-only gate, so a plan-mode goal with `intent_route == "wired_subagent"`
   never reaches `PLAN_REVIEW`.
5. **Hot-swap rewrites the context only**, so a read-only goal can run its
   `root_eval` under an agent sub-mode while the channel still says `plan`/`ask`.
6. **Follow-on parks are not durable past pickup**: the park is a dispatcher row
   deleted at worker pickup, after which only the in-memory registry holds it. A
   restart between park and confirm silently drops a user-confirmed handoff.
7. **`FollowOn.interaction_mode` is dead**: every producer hard-codes `"agent"`;
   the continuation turn's mode is decided by the client's `as_mode` at confirm.
8. **Parked CE goal still emits `follow_on`** on plan approve, so the daemon
   enqueues an exec goal while the original goal's ask is still pending.
9. **Single-slot registry** silently overwrites an unconfirmed handoff.
10. **Attach-only turns** label themselves with the sticky composer mode, which
    is not the mode of the daemon-owned turn being attached.

## 2. The five copies (normative inventory)

| Copy | Owner | Lifetime |
|------|-------|----------|
| M1 client sticky composer mode | `soothe_cli.tui.composer_mode` | session |
| M2 durable queue row `interaction_mode` | daemon router (normalized at enqueue) | per row |
| M3 graph channel `interaction_mode` | `enter_loop` (sole writer) | per goal |
| M4 `LoopRuntimeContext.interaction_mode` | per-turn construction + hot-swap | per turn |
| M5 per-step `soothe_interaction_mode` configurable | executor live provider | per step thread |

## 3. Decisions

### D1 — The goal's channel mode is the authority; resume turns inherit it

A turn that **resumes an existing checkpoint** (clarification resume, orphan
answer, static-breakpoint resume, crash auto-resume) runs in the mode the goal
was started in. Concretely:

- `invoke_strange_loop_graph` copies the persisted channel value onto
  `ctx.interaction_mode` before invoking the graph.
- `SootheRunner._run_strange_loop` resolves the persisted channel value **before**
  materializing the CoreAgent graph, so graph selection, the per-step configurable
  and the guards all agree.

A **fresh** goal invocation keeps the wire mode (M2 → M4 → M3 via `enter_loop`).
There is no path where a resumed goal silently changes mode.

### D2 — Answer turns do not carry the composer mode

`clarification_answer` / `clarification_answers` / `resume_interrupted` turns
ignore the wire `interaction_mode`; D1 decides. Clients may keep sending the
field (the daemon still normalizes it), but it has no effect on a resume.

### D3 — `ask` gets a routing guard

`route_after_root_eval` routes an `ask` goal to `FINALIZE` before the
`dispatch` branch. Combined with the existing context short-circuit in
`root_eval`, an ask goal has two independent guards.

### D4 — Read-only goals never take the wired-subagent edge

`route_after_enter` sends `plan` / `ask` goals to `DISPATCH` even when
`intent_route == "wired_subagent"`, so plan goals always pass through
`root_eval` → `PLAN_REVIEW` and ask goals through the D3 guard.

### D5 — Hot-swap is refused on read-only goals

`SootheRunner.set_clarification_mode` and `StrangeLoop.set_clarification_mode`
return `False` while the live goal's mode is `plan` or `ask`; no CoreAgent graph
swap and no context rewrite happen. The router reports `applied: false`.

### D6 — Follow-on park rows are sticky durable rows

`follow_on_park` rows are **not** deleted at worker pickup. They are deleted
only when the handoff is consumed or superseded:

| Event | Durable effect |
|-------|----------------|
| `follow_on_confirm` | delete park rows for that `follow_on_id` |
| `follow_on_dismiss` | delete park rows for that `follow_on_id` |
| `_void_parked_follow_on` (organic input) | delete **all** park rows for the loop, even when the in-memory registry is empty |
| new park replacing an unconfirmed one | delete park rows with a different `follow_on_id`, then register the new one |

A daemon restart replays the surviving rows through `recover_pending_inputs`, so
the registry is rebuilt without reading the ledger. This removes both the
pickup-window loss and the "registry empty / durable row alive" crash window.

### D7 — `FollowOn.interaction_mode` is removed

The continuation turn's mode is `as_mode` from the confirming client (router
validates `agent` / `plan`). `origin_mode` stays as the producing goal's mode and
seeds the client bar's default. No producer declares a continuation mode, so the
field carried no information.

### D8 — Parked CE goal suppresses `follow_on`

`_finalize_plan_mode_approve` checks the CE park invariant first; while the goal
is `awaiting_clarification` it emits `completed` **without** `follow_on` and
logs the hold. The daemon therefore never enqueues an exec goal for a goal whose
ask is still pending.

### D9 — Park replacement is explicit

Registering a park while a different unconfirmed park exists voids the older
handoff (registry + durable rows) with a warning instead of overwriting it
silently.

### D10 — Attach-only turns label the mode they attach to

The follow-up bar passes the confirmed `as_mode` into the attach path, which
labels the attached reader with that mode instead of the sticky composer mode.

## 4. Invariants after this RFC

- I1: For every turn, M4 equals M3 at graph entry (fresh: written by
  `enter_loop`; resume: copied from the checkpoint).
- I2: An `ask` goal can reach `DISPATCH` only if both `root_eval`'s context check
  and the D3 routing guard fail — neither reads the composer.
- I3: A `plan` goal reaches mutating execution only through `PLAN_REVIEW` →
  `follow_on`.
- I4: A user-confirmed handoff survives daemon restart until it is confirmed,
  dismissed, or superseded.
- I5: A goal with an unanswered clarification never enqueues a follow-on goal.

## 5. Error handling

- Persisted-mode reads fail **open to the wire mode** with a warning: a
  checkpointer read failure must not wedge a turn.
- Durable park deletion failures log and continue (best effort); the in-memory
  registry is still updated so the current process behaves correctly.
- Hot-swap refusal is a normal `False` return, not an error.

## 6. Testing

- Unit: routing guards (ask/plan edges), resume-mode inheritance (context and
  graph selection), hot-swap refusal, sticky park rows (store + dispatcher +
  handlers), park replacement, `FollowOn` schema, parked-CE approve.
- Client: follow-up bar attach passes `as_mode`; dead `STANDALONE_WORKING_MODES`
  removed.

## 7. Migration

No compatibility shims. `FollowOn.interaction_mode` is deleted from the model;
producers stop passing it; the wire event simply no longer carries the key
(clients read `origin_mode` + send `as_mode`).
