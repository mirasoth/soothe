# IG-852: Continue a step's todo list after a clarification answer

> Implementation guide for keeping a step thread alive when an `ask_user`
> gate interrupts a `write_todos` plan.
>
> **Crate/Module**: `packages/soothe` only —
> `sloop/engine/execute/executor.py`, new
> `sloop/engine/execute/todo_continuation.py`, `config/models.py`,
> `prompts/fragments/decompose/todo_continuation_user_hint.xml`
> **Source**: loop edee incident — root step `FFU-01` wrote a 7-item
> BRAINSTORM todo list, the first gate called `ask_user`, the human answered,
> and the resumed segment closed with only the answer echo. The remaining six
> gates were never executed; the goal-level coverage Eval had to spawn a new
> step with a fresh thread and a fresh todo list.
> **Related IGs**: IG-843 (resume-segment evidence accumulation),
> IG-846 (step-scoped clarification recovery), IG-841 (answer authority)
> **Rules**: persistence-and-loops.md rule 15 (reentrant loop state),
> code-style.md rule 9 (structured controls over keyword heuristics),
> development-process.md rules 4/5/6 (test location, verification, cleanse)
> **Language**: Python 3.11+ (no new dependencies)
> **Status**: Implemented

---

## 1. Problem

`write_todos` is thread-local bookkeeping, not a scheduler: the overridden
tool description states "for THIS thread's in-progress work only. Does not
schedule later tasks". `TodoListMiddleware` only injects a system prompt and
caps `write_todos` to one call per model turn. `step_todo_snapshots` is
consumed solely by the interrupted-goal digest. Nothing enforces unfinished
items.

The clarification path makes this visible:

1. An `ask_user` gate inside a todo plan raises `GraphInterrupt`; the executor
   parks the whole wave and the goal, persisting the paused segment on the CE
   node.
2. On the human's answer, `_resumable_stream` sets
   `current_input = Command(resume=payload)` and re-enters the interrupted
   thread. No new step envelope is delivered: the model sees only the
   `ask_user` ToolMessage and its own prior context.
3. When the model ends that hop without tool calls, the graph ends.
   `_run_step` computes `step_success` from tool outcomes / messages, not from
   todos, so the step is marked completed with the answer echo as its only
   outcome.

Goal-level recovery (close report `early_exit=True` → coverage gate → Eval →
continuation step) does produce the missing work, but on a **new step thread**.
That loses the todo plan and its accumulated context, which is what the
operator observes as "只执行了第一个 gate 就退出".

Turning todos into `decompose_task` children is explicitly out of scope: a
step is a heavyweight re-dispatch unit with projected cross-goal context, and
a child step does not inherit the parent thread's per-todo context.

## 2. Design

### 2.1 Same-thread continuation hop

When a dispatch is an `ask_user` clarification resume for its owner step,
build a `TodoContinuation` that:

- reads the step thread's `todos` channel from its checkpoint (the durable,
  authoritative todo state on that thread);
- filters items whose `status != "completed"`;
- injects one `LoopHumanMessage` built from a static instruction fragment plus
  the formatted unfinished items, via `_execute_graph_input`, on the **same**
  `configurable.thread_id`;
- repeats only when a hop ends without a captured clarification and unfinished
  items remain, bounded by `agent.loop.todo_continuation_max` (default 8,
  0 disables).

The continuation is a structural control: status-field membership and a hop
counter, no text heuristics. Each hop is one full agent turn, so tool-heavy
todos complete without extra orchestration.

### 2.2 Where the hop is injected

`_resumable_stream` owns `current_input` across stream hops. After a stream
ends and `_pending_interrupts` reports no interrupt, it asks
`TodoContinuation.next_input()`; on a non-None result it clears the one-shot
ask_user resume marker (a later gate is genuinely new), sets `current_input`
to the continuation graph input, and loops. All existing branches keep their
precedence: a captured clarification returns immediately (the step parks
again), auto-resume payloads and pending interrupts continue first.

`_collect_stream` wraps the whole generator once, so continuation hops
accumulate into the same tool counts, outcomes, messages, latest todo
snapshot, close-report evidence and ledger pair — no new step or wave.

### 2.3 Multi-gate plans

A later todo gate that calls `ask_user` during a continuation hop is captured
normally; the step parks and the goal waits. The next answer re-enters the same
thread, a fresh `TodoContinuation` reads the now-current `todos` channel, and
the remaining items continue. The step only closes when all items are
completed or the hop cap is reached; the coverage gate remains the goal-level
safety net.

### 2.4 Prompt fragment

`TODO_CONTINUATION_USER_HINT` tells the agent the answer has been applied to
this thread, to resume the listed items, to mark progress with `write_todos`,
not to end while items remain, and to call `ask_user` when a later item needs
a decision. The unfinished-item lines are rendered by
`format_unfinished_todos`, not by the model.

## 3. Verification

- Unit tests: resume with pending todos injects one continuation on the same
  thread (and no second `Command(resume=...)`); completed todos, non-ask_user
  resume payloads and the hop cap stop continuation; a captured clarification
  during a continuation hop parks immediately; checkpoint `todos` read helper.
- `./scripts/verify_finally.sh` green; no new dependencies.
