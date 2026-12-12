# IG-836 — Cron lifecycle correctness, TaskView projection, goal-boundary telemetry

## Problem

Three defects/gaps identified by the 2026-12-12 background-task review:

1. **Recurring cron jobs fire once per daemon process.** `get_due_jobs` selects only
   `pending` rows; after dispatch the job stays `running`, and the rescheduling
   function `CronService.handle_goal_completion` has no caller (dead code). Only a
   daemon restart (`_sweep_stale_running_jobs`) re-pends the job.
2. **`cron_cancel` only flips the DB row.** The dispatched loop / worker keeps
   running; there is no `cancelling` intermediate state, and the CLI help text
   ("Only pending jobs can be cancelled") contradicts the implementation (pending
   and running both allowed).
3. **No operator-visible task surface.** Cron jobs, loops, and live runners each
   have their own ID/status namespaces; the TUI has no panel answering "what is
   running, where is it, can I stop it". The goal boundary marker also carries
   zero-valued `duration_ms`/`tokens_used` (deferred by the single-authority
   design), so history views cannot show timing.
4. **Shutdown does not drain several background-task sets** (feishu channel tasks,
   cancel-orchestrator tasks, seq-persist tasks, per-client dispatch tasks).
5. **`docs/wiki/deployment/scaling.md` describes 3-replica round-robin deployment**
   while the live event bus and stream replay buffer are process-local.

## Decisions

### D1 — Recurring reschedule hook at the turn boundary (fix 1)

- `_queue_options_from_daemon_message` forwards the existing `cron_job_id` queue
  payload key; `run_query` accepts `cron_job_id` and threads it into the stream
  closure.
- After `commit_goal_boundary` in the engine finalize, if the turn carried
  `cron_job_id`, the engine schedules (fire-and-forget, tracked) a callback into
  `CronService.handle_goal_completion(job_id, success)`.
- `success` is `boundary_status != "cancelled"`; clarification-parked and
  handed-off boundaries count as success (the dispatched turn finished; the loop
  continues under operator control).
- Only the cron-dispatched turn reschedules: follow-on exec turns and
  clarification answers do not carry `cron_job_id`, so a recurring job fires
  exactly once per scheduled occurrence.
- One-shot jobs keep their existing "completed at dispatch" semantics; the
  callback is a no-op for them (status already terminal).

### D2 — Cancel propagation with a `cancelling` state (fix 2)

- `JobStatus` gains `CANCELLING`.
- `CronJob` gains `last_loop_id` (the loop created by the most recent dispatch);
  both stores add the column with an idempotent `ALTER TABLE` migration for
  existing databases.
- `cancel_job` semantics:
  - `pending` → `cancelled` (unchanged).
  - `running`/`cancelling` → `cancelling`; then via a `loop_cancel_hook`
    (wired in `SootheDaemon`): if the dispatched loop has an active/starting
    turn, `QueryEngine.cancel_loop` runs and the job finalizes to `cancelled`
    when the boundary callback observes `cancelling`; if no turn is active the
    job finalizes to `cancelled` immediately.
  - Known limitation (documented): a queued-but-not-yet-started cron input still
    executes after cancel; its boundary callback is a no-op because the job is
    already terminal.
- `_sweep_stale_running_jobs` also sweeps stale `cancelling` rows (previous
  process died mid-cancel) straight to `cancelled`.
- CLI help text updated to match implementation.

### D3 — TaskView read-model projection + `task_snapshot` RPC + `/tasks` panel (fix 3)

- New `soothe_daemon/runtime/task_view.py`: `build_task_snapshot(daemon)`
  aggregates existing authorities only (no new SoT, no new state machine):
  cron jobs from the cron store (all statuses), loops from
  `persistence_manager.list_loops`, live marking from `_active_stream_loop_ids`,
  job→loop linkage via `last_loop_id`.
- New `task_snapshot` RPC (`PARAMS_REGISTRY` + asyncapi.yaml). The TUI polls it
  while its panel is open (2s default), mirroring the context viewer; streaming
  task events remain a follow-up.
- New TUI `/tasks` modal screen: unified job + loop rows with status, schedule,
  next/last run, live marker, goals, duration; `c` cancels the selected cron job
  (via `cron_cancel` RPC), `r` refreshes.
- Ownership stays single-user (`DEFAULT_CRON_USER_ID`); the daemon RPC surface has
  no per-session principal to derive a real owner from, so the checks remain as
  they are (noted, not changed).

### D4 — Goal-boundary telemetry (fix 3b)

- The engine records the turn start (wall + monotonic) and the max
  `total_tokens_used` seen on `strange_loop.completed`/`step.completed` custom
  events, then passes `started_at`/`duration_ms`/`tokens_used` to
  `commit_goal_boundary`.
- Consumers: `/goals` output gains a `duration · tokens` line; the `/tasks`
  panel shows loop `duration_ms`.
- Plan-review/assistant text dedup: `_assistant_card_already_visible` decides
  goal-completion report cards by the structured `loop_output_phase` + turn flag
  instead of text-prefix comparison (partial slice-4; plan-review suppression
  stays content-based until a structured card↔widget link exists).

### D5 — Tracked background tasks (fix 4)

- New `runtime/tracked_tasks.py` `TrackedTaskRegistry` (`spawn(name, coro,
  group=...)` with done-callback discard + exception logging, `drain()` cancels
  and awaits every group member).
- `SootheDaemon.start` spawns its periodic tasks through the registry;
  `_stop_internal` drains the registry (replacing the per-name cancel ladder)
  and additionally drains per-client dispatch tasks, the cancel orchestrator's
  active cancels, and pending seq-persist tasks. The feishu channel `stop()`
  cancels its `_background_tasks` set (matching dingtalk).

### D6 — Scaling doc reality check (fix 5)

- `docs/wiki/deployment/scaling.md` multi-node section is rewritten to state the
  actual constraint: live event bus and stream replay buffer are process-local;
  a loop's live frames and resume only exist on the daemon that owns the turn.
  Multi-replica deployments need loop-to-daemon affinity (sticky routing keyed by
  loop_id) or must accept replay-only reattach on non-owning replicas (shared
  Postgres metadata backend required for that path).

## Verification

- `packages/soothe-daemon/tests/unit/cron/`: reschedule-at-boundary, cancel
  propagation (pending / running-active / running-idle), stale-cancelling sweep,
  `last_loop_id` migration on an existing store.
- `packages/soothe-daemon/tests/unit/runtime/test_task_view.py`: snapshot shape,
  job→loop linkage, live marking.
- Engine boundary telemetry covered in the daemon query-engine unit tests.
- TUI: `/tasks` panel rendering + structured report-card dedup unit tests.
- `./scripts/verify_finally.sh` green.

## Implementation status (2026-12-12)

All six decisions are implemented; no commit has been made.

- **D1** — `cron_job_id` threaded from `_queue_options_from_daemon_message` →
  `handlers.py` → `QueryEngine.run_query`; `_notify_cron_goal_boundary` awaits
  `CronService.handle_goal_completion(job_id, success=not turn_cancelled)` right
  after the boundary commit. The callback is awaited inline (same ordering
  guarantee as the synchronous boundary commit) and never raises into the turn.
- **D2** — `CANCELLING` + `last_loop_id` in both stores (SQLite `PRAGMA`
  migration, Postgres `information_schema` migration); `cancel_job` →
  `loop_cancel_hook` (`SootheDaemon._cancel_cron_dispatched_loop`);
  `_sweep_stale_running_jobs` finalizes stale `cancelling` rows; CLI help text
  corrected.
- **D3** — `runtime/task_view.py` (`build_task_snapshot`), `task_snapshot`
  handler + `TaskSnapshotParams` registry entry + asyncapi messages;
  `TuiDaemonSession.fetch_task_snapshot / list_cron_jobs / cancel_cron_job`;
  `tui/widgets/tasks_panel.py` (`TasksScreen` / `TaskRow`) wired through
  `_model._show_tasks_screen`, `/tasks` in the command registry, and the
  `_execution.py` dispatch.
- **D4** — engine records `started_at` / `duration_ms` / max `total_tokens_used`
  and passes them to `commit_goal_boundary`; `/goals` renders
  `duration · tokens`; `_assistant_card_already_visible` decides
  `loop_output_phase == "goal_completion"` cards from the turn flag only.
- **D5** — `runtime/tracked_tasks.py`; `SootheDaemon.start` spawns periodic
  tasks and the auto-resume release task through the registry;
  `_stop_internal` drains the registry, per-client dispatch tasks,
  `QueryEngine.drain_cancel_tasks()`, `drain_seq_persist_tasks()`, and the
  feishu channel cancels its `_background_tasks` on `stop()`.
- **D6** — scaling doc rewritten (shared-vs-process-local table, cron
  double-dispatch caveat, single-daemon / sharded topologies, hash-based LB
  example, HPA warning).

New tests: `tests/unit/cron/test_cron_lifecycle.py`,
`tests/unit/runtime/test_task_view.py`,
`tests/unit/runtime/test_tracked_tasks.py`,
`tests/unit/query/test_engine_goal_boundary.py` (daemon);
`tests/unit/tui/test_tasks_panel.py`,
`tests/unit/tui/test_goal_completion_card_dedup.py`,
`tests/unit/tui/test_goal_history_telemetry.py` (cli);
`tests/unit/protocol/test_router_loop_input.py` extended for `cron_job_id`.

Known gaps (unchanged from the decisions): a queued-but-not-yet-started cron
input still runs after cancel; the `/tasks` loop rows show aggregate loop
duration, not per-goal timing; streaming task events remain out of scope.

## Out of scope

- Streaming `soothe.task.*` events / global-topic subscription.
- Full slice-4 stable card ids for stream-mounted report widgets.
- Per-session cron ownership (needs an authenticated principal concept).
- Dequeuing pending cron inputs on cancel.

