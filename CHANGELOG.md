# Changelog

All notable changes to the Soothe project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Record fine-grained goal and step status changes in the Context Engine as they happen, so step retries, tool-budget exhaustion and clarification pauses survive a restart.
- Give steps parked behind a clarification an explicit paused presentation: `StepExecution` carries `paused`/`pause_interrupt_id`, the display binder flips a step-origin pending question onto the step card as a `paused` phase, and the daemon reconciler maps parked running cards to paused while the clarification is pending.
- Support closing a clarification-parked goal boundary in place on the answer turn (`LoopCardLedger.rewrite_last_boundary` merges the two card segments with per-step id remapping), so one real goal keeps exactly one boundary.
- Assign stable stored directive ids to human clarification answers at write time, and keep the eval parent's `coverage_verdict` execution on the StepDAG across the `decomposed` transition, so audit rounds can see prior verdicts and what they spawned.
- Let the coverage verdict declare `derived_from_step_ids` backlinks; commit them on continuation steps and render them in the audit envelope.
- Run Soothe from environment variables alone: `SOOTHE_MODEL` / `SOOTHE_MODEL_*` role models, `SOOTHE_EMBEDDING_MODEL` + `SOOTHE_EMBEDDING_DIMENSIONS`, `SOOTHE_PROVIDER_<NAME>__*` providers, and an explicitly enabled `TYPESAFE_*` classifier backend are synthesized when no YAML config supplies them. YAML still wins — an env key is ignored, and logged, when the YAML defines the matching block.
- Fail config load when an explicitly configured router role names a provider that is not configured, instead of silently falling back to litellm defaults (`SOOTHE_ALLOW_IMPLICIT_PROVIDER=1` opts out); `soothed doctor` now reports unresolved role/embedding references and the classifier backend state.

### Fixed

- Classify "is this a real answer" through one owner (`directive_history.is_real_answer`): the veritas-failure long sentinels previously lived as private copies in three writer files while every prior-answer filter recognized only the legacy short spellings, so an autopilot retry answer could be replayed as a real prior answer and even skip a coverage gate on it. All writers and filters now import the same constants, and retry/bypass provenance is excluded structurally.
- Accept `source="retry"` in `ClarificationAnswer` (protocol, answered event): the autopilot honest-sentinel answer previously sat outside every Literal — `answer_from_state` would raise on a checkpointed retry answer and the runner silently renamed it `human`.
- Pass the clarification confirm-window semantics through the runner: the `clarification_requested` wire event previously coerced `auto_confirm` to `manual` and dropped the `auto_answer` / `confidence` / `confirm_timeout_s` proposal keys, so a client surface could never start its confirm window.
- Preserve a consumed inbox entry's `step_id` / `goal_id` across a consume rollback: the batch now carries full entries (`ConsumedAnswer`) so a parse-failure rollback no longer rebuilds planner-ask tickets without their entry fields — which the next goal-filtered hydration would silently drop, permanently losing the answer's dispatch target.
- Rebuild a checkpointed inbox verbatim on hydration (`append_hydrated`) instead of routing restored entries through the new-capture duplicate suppression, so a pre-guard checkpoint's queued pair survives the restore.
- Classify a step's clarification pause from its own captured interrupt or own queued ticket instead of the shared relay inbox head, so a sibling's pending question no longer parks completed steps as zombie `active` steps (loop 7e4b: `VKV-01` logged "completed" four times yet stayed active and re-dispatched).
- Scope the clarification resume payload, ask_user resume marker, interrupted-thread reuse and prior duration to the consumed ticket's owner step, and exclude steps with a still-unanswered ticket from wave dispatch (loop 7e4b: `VKV-03` completed with `VKV-04`'s ticket duration; a second ticket `a904` stacked behind the unanswered `33cb`).
- Suppress an unanswered duplicate clarification ticket for the same step and identical structural question signature (origin + normalized questions + action args) at enqueue.
- Persist pause-segment snapshots as progress, not failure: `paused=True` with `error=None`, an explicit paused log line, `had_recoverable_tool_errors=False`, and segment-local durations so a step's prior segments sum exactly once instead of inheriting a shared resume ticket's prior duration.
- Close the clarification-parked goal boundary on the answer turn with the original goal text and merged card segments, so a resumed turn no longer commits a ghost boundary whose goal text is the user's answer and step cards no longer duplicate per resume wave (loop 7e4b: goal_index 1–3 carried answer texts as goals).
- Persist finished step outcomes when a wave parks for a clarification, so the resumed wave does not re-run completed siblings from scratch.
- Base the clarification-history append on the graph channel instead of the per-run loop state, so a clarification resume turn no longer clobbers prior answers and renumbers `H1` mid-goal (loop 9ed4: `H1` meant "Cleanse then commit" and later "No, just verify").
- Retain the human directive high-water mark when clarification history is trimmed, so a retired `Hn` id is never reused for a later directive.
- Replay the prior answer for an execute-origin `ask_user` whose questions a human already answered, instead of parking the step and re-asking (loop 9ed4: the operator answered the same cleanse question twice with opposite choices).
- Dedup eval continuation proposals per subtask against existing non-failed action steps, so the same scope cannot re-enter under a reworded title (loop 9ed4: the same scope ran three times).
- Window the `early_exit`/`deferred` hard-trigger evidence to the latest Eval round and consume triggering monitor signals once the audit envelope is built, so a stale early exit or `coverage_gap` can no longer force an audit at every boundary while the stagnation guard never fires.

### Changed

- Render eval-envelope step rows with bounded outcome previews instead of full outcome dicts, keeping close reports and verdict lineage full-fidelity (loop 9ed4: a one-tool verdict consumed 46.6k input tokens).

## [v1.5.0] - 2026-12-16

### Fixed

- Keep human clarification answers authoritative across the resume boundary, coverage audit, and follow-on handoff.
- Stop execute steps whose tool calls repeat a fixed cycle, not only back-to-back duplicates.
- Spare in-flight tool calls from the execute no-progress watchdog so long-running commands are not cut at `dispatch_idle_seconds`.
- Hold the per-step tool budget across continuation hops and retries so a step cannot refill its cap by re-entering the stream.
- Enforce `max_subagent_tasks_per_wave` exactly, and track zero-argument tool calls in the repeat breaker.
- Reset tool-optimization scope at execute-step start so a re-dispatched step cannot serve stale cached lookups.

### Changed

- Trigger coverage audits from structured close-report, step and monitor evidence instead of intake complexity labels.
- Steer goal completion to synthesis when the tool-call repeat breaker trips, mirroring the subagent-cap gate.
- Speed up mouse wheel and trackpad scrolling in the TUI transcript to 5 rows per notch.
- Raise the `soothe-nano` floor to `>=2.2.0` so lookup reuse, thrash guidance and duplicate-lookup blocking fire under concurrent tool calls.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.4.14...v1.5.0

## [1.4.14] - 2026-12-12

### Added

- Add `background_process_gc` daemon config to reap stale `run_background` markers and tune the cancel-drain grace.
- Add `/context` Context Engine view with an abbreviated ledger, goal dependency edges and status labels; press `L` to focus the ledger pane.
- Add `/tasks` background-task panel for cron jobs and daemon loops with live polling, next/last run, linked loop, goal count and duration; `↑/↓` navigate, `R` refreshes, `C` cancels, `Esc` closes.
- Add `task_snapshot` RPC projecting cron jobs and loops into one read model, with each source degrading to an empty section on failure.
- Show real `duration_ms` and `tokens_used` telemetry for goal boundaries in `/goals`.

### Changed

- Cancel `run_background` process groups in one batched grace window, so cancel latency no longer scales with the number of running commands.
- Stack step-card activity panes as todo → thinking → tools → files, and keep the iTerm2 cursor guide off after TUI exit.
- Drain every background task set and outstanding Feishu channel tasks on shutdown through a tracked registry.
- Document what daemon replicas do and do not share in `docs/wiki/deployment/scaling.md`, including the cron double-dispatch hazard and single-daemon or per-loop sharded topologies.
- Read `origin_mode` and send `as_mode` for `follow_on` handoffs instead of carrying `interaction_mode` on the signal.
- Raise the `soothe-nano` floor to `>=2.1.15` and the `pillow` ceiling to `<14.0.0`, resolving `pillow` 13.0.0 for the workspace.

### Fixed

- Protect the live daemon on non-default WebSocket ports and reject forged or incomplete `run_background` ownership sidecars before signalling a process group.
- Reschedule recurring cron jobs at the goal boundary of the turn they dispatched, and propagate `cron_cancel` to the dispatched loop.
- Pass protocol validation in `daemon_info` so client restart detection works again.
- Keep a goal's own `ask`/`plan`/agent interaction mode across clarifications, resumes and crash recovery, and refuse mid-goal mode switches on read-only goals.
- Survive daemon restarts with a pending follow-on handoff, and attach confirmed handoffs to the daemon-owned continuation turn so the plan step streams live.
- Stop plan-mode approve from re-hydrating a stale plan review, and keep the plan body when a review is re-emitted after a turn or worker boundary.
- Queue plan-review and tool-approval decisions submitted while a turn runs, sending them as soon as the turn goes idle.
- Strip Python stack traces from TUI error surfaces, keeping only the prose and final exception line; the full trace stays in the daemon log.
- Mount one error banner per distinct `fatal_error` message per turn, and deduplicate goal-completion report cards structurally instead of by text prefix.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.4.13...v1.4.14

## [1.4.13] - 2026-12-08

### Added

- Persist a detailed completion report for each finished execute step in the CE ledger (`step_report`), capped by `agent.loop.step_completion_report_max_chars` (default 10000).
- Ledger compaction now archives evicted entries durably, capped by `agent.loop.ledger_max_archived_entries` (default 2000; `0` = unbounded).
- Steps cut short by a tool budget, repeat breaker or watchdog record the abandoned tool-call ids in `budget_cut_pending_tool_calls`.

### Changed

- Raise the `soothe-nano` floor to `>=2.1.14`, so workspace backend caches follow the calling event loop and multi-worker hosts stop failing edits with "bound to a different event loop".
- Per-complexity tool budgets now scale with expected work: minimal 100 / simple 300 / complex 500 (was a flat 500).
- Tool calls in subagents and compiled subgraphs now count against the per-step budget by default (`agent.loop.tool_budget_count_subgraph: false` to opt out).
- Parallel execute waves record each step's ledger pair at completion, so cancelled waves keep finished-step evidence and clarification resumes don't double-record.
- Eval steps bind step-scoped coverage sinks so concurrent evals cannot read each other's verdicts.
- Execute dispatch caches checkpoint message ids per thread, cutting steady-state checkpoint reads from two per step to one.
- Step-completion reports no longer stall live event flow in parallel waves; the report is backfilled after sibling activity drains.
- Failure severity now has one classifier: escaped raw exceptions in a parallel wave finalize as one fatal record without retry.
- Prior-progress hints use structural counts only, without keyword or glyph matching.

### Fixed

- Streamed assistant text no longer breaks words mid-token or merges hop tails without separators.
- Namespaced tool messages are no longer double-counted, which had inflated token metrics and subgraph counts.
- Budget-cut steps no longer leave raw truncated tool payload lines in the ledger's final assistant text.
- Cognition cards and step detail panels separate the title summary from the agent message with a blank line.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.4.12...v1.4.13

## [1.4.12] - 2026-12-07

### Changed

- Step-card thinking panes hard-wrap reasoning lines wider than the card instead of cutting them off with an ellipsis, and the pane window grows to the latest 15 rendered rows.

### Fixed

- Step cards show each step's own context usage in `ctx N%`, measured against the model's real context window, so parallel steps no longer share one percentage that climbs to 100%.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.4.11...v1.4.12

## [1.4.11] - 2026-12-06

### Added

- Steps cut short by the per-step tool call budget now complete with a dedicated `⚠ tool budget exhausted` badge on the step card instead of the generic truncated artifact, and the ledger records the step's last assistant narration rather than raw tool payloads.
- Step-completion cognition cards can be expanded to reveal the step's final agent message: the LLM summary line stays as the card title, and clicking it toggles a collapsed branch showing the ledger's last assistant message for that step as one flowing multi-line text block (no per-line tree or circle markers).
- Completed step-card footers now show the step's total consumed tokens as a dot-separated segment after the tool count (e.g. `7 tools · 12.3K tokens`), consistently across completion, collapse refresh, and result-preview repaints.

### Fixed

- Identity checks no longer fail tool calls made from an async agent loop: WebSocket token validation and external sender resolution now use loop-safe async service methods.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.4.10...v1.4.11

## [1.4.10] - 2026-12-04

### Added

- Steps now receive a prompt hint to batch read-only lookups and converge: after a configurable number of `ls`/`glob`/`grep`/`read_file` calls (`agent.loop.lookup_convergence_threshold`, default 15) and after several consecutive single-lookup responses (`agent.loop.lookup_serial_wave_streak`, default 3), instead of continuing to probe one call per turn.

### Changed

- The per-step tool budget is now tiered by task complexity: a step whose complexity is known (its own `task_complexity`, else the goal-level `routing_classification`) is capped by `agent.loop.tool_call_budget_by_complexity` (defaults: minimal 25, simple 75, complex 300) instead of the flat 500; `agent.loop.max_tool_calls_per_step` (500) now only applies to steps with unknown complexity.
- The resident thread policy now instructs steps to issue independent lookups together in one response (search → read its hits stays sequential), and the fixed "after ~5 search/read calls" evidence rule drops the hardcoded count in favor of the config-driven convergence hint.
- The nano floor rises to `soothe-nano>=2.1.13`, which redirects `rg -e p1 -e p2` searches to the native grep tool; with `soothe-deepagents>=0.8.7` the native `grep` accepts a list of up to 8 literal patterns in one call, so multi-string searches no longer need one call per pattern.

### Fixed

- A clarification park no longer drops the operator's answer when the goal-status write fails mid-park: the goal is parked atomically (context engine first, checkpoint derived from it) and a failure hard-defers instead of leaving a half-parked goal.
- A superseded "Next step" handoff no longer re-surfaces after a daemon restart: voiding the park now clears its durable queue row, not just the in-memory registry.
- Synthetic auto-resume and auto-enqueued turns no longer void a legitimately parked follow-on handoff.
- Reconciled goal-status corrections are now persisted immediately, so recovery and history readers see the same status as the running loop.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.4.9...v1.4.10

## [1.4.9] - 2026-12-04

### Fixed

- `run_command` no longer redirects `rg` searches that need a switch the native `grep` tool lacks (case-insensitive matching, context lines, word or type filters); the nano floor rises to `soothe-nano>=2.1.12`.
- Restore keyboard focus to the chat input after an operator answers a docked approval or ask card.
- Keep an operator's answer and allow re-submission when it arrives during a clarification-resume turn, instead of silently dropping it.
- Drive the follow-up bar after an answered clarification by keyboard (arrow keys, Enter, Esc) and stop persisting an "[Unknown widget: ModeFollowUpBar]" junk row into the transcript.

### Changed

- Default the highlighted action of the "Next step" bar to the producing goal's interaction mode: an agent-mode session starts with "Execute in agent mode" instead of plan mode.
- Carry a self-contained continuation prompt (original goal plus the Q&A block) on an answered-clarification follow-on instead of the bare answer.
- Supersede a parked follow-on handoff when the operator types a new goal instead of confirming it, so the stale "Next step" bar no longer re-surfaces on later resumes.
- Title the step cards of clarification-resume turns with the restored original goal instead of the answer text.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.4.8...v1.4.9

## [1.4.8] - 2026-12-04

### Fixed

- A goal that keeps executing new steps after an answered mid-goal clarification now completes normally: the stale answer no longer parks a "Draft a plan / Execute in agent mode" follow-on bar for already-performed work, and the goal boundary commits `completed` instead of `handed_off`.

### Changed

- The nano floor rises to `soothe-nano>=2.1.11`, which runs path-coupled vision tools (`analyze_image`, `extract_text_from_image`) inside the sandbox instead of falling back to the host filesystem, so guest paths no longer fail in an isolated sandbox.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.4.7...v1.4.8

## [1.4.7] - 2026-12-03

### Fixed

- Answering an execute-origin clarification that finalizes its goal no longer strands the parked follow-on: the TUI follow-up bar now mounts in any interaction mode and the goal tree shows an "answered — execution pending" line instead of leaving the goal running until the stream-end safety net marks it interrupted.
- A permanent HTTP failure (401/403/404/410/451) from the TypeSafe classifier endpoint now trips a circuit breaker — subsequent decisions fall back immediately instead of re-hitting the dead endpoint every time.
- Eval steps run on the generation model instead of the fast orchestration model, which produced prose verdicts instead of `coverage_verdict` tool calls and forced an unnecessary re-audit cycle.
- Parking a goal for a clarification persists the iteration cursor, so a resumed goal continues at the correct iteration instead of restarting at 0.

### Changed

- The nano floor rises to `soothe-nano>=2.1.10`, which pins the runtime coordination tools (`ask_user`, `request_plan_mode`) into the core tool set so they survive per-hop progressive binding, and lists all deferred tools/skills on an empty discovery query instead of returning nothing.
- `langchain-typesafe` floor rises to `>=0.1.0` (optional `usage` on `ClassifierResponse`).

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.4.6...v1.4.7

## [1.4.6] - 2026-12-02

### Fixed

- Answering a parked mid-goal clarification no longer drops the operator's directive when the goal finalizes on the same turn: the answer is now handed off as a user-confirmed follow-on goal that parks for explicit confirmation instead of being consumed as a bare step reply.
- Unify goal status tracking under a single owner so a parked clarification can no longer desynchronize between the loop checkpoint and the goal tree — fixes resumed goals re-asking an already-answered question and completion gates firing while a goal is still awaiting an answer.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.4.5...v1.4.6

## [1.4.5] - 2026-12-02

### Fixed

- soothe-cli now requires `soothe-client-python>=1.2.5`. The 1.4.4 CLI imports `soothe_client.ux.execute_namespace.STEP_ID_METADATA_KEY` (parallel-wave step attribution in the TUI), but the declared floor (`>=1.2.2`) did not guarantee a client release containing the constant — every environment installing soothe-cli 1.4.4 from PyPI hit an `ImportError` at TUI startup. Client 1.2.5 (also carried as the `client/python` submodule pointer) provides the constant plus `step_context_pct` and `request_plan_mode` twins.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.4.4...v1.4.5

## [1.4.4] - 2026-12-02

### Added

- The TUI step-card title shows the **thread context-window usage percentage** while a step runs (`ctx 42%` segment in the running meta line). CoreAgent relays `LoopState.context_percentage_consumed` on `step.started` / `step.retry` / `step.completed` events, the step-event binders carry it as `MessageData.step_context_pct` (0..1 fraction, wire-golden refreshed), and the daemon card-patch path updates the same field live.
- Veritas auto-answers are now proposed to the human instead of being applied silently (IG-816). With a human attached, a confident veritas answer to an `ask_user` question is shown on a TUI card preselected with the proposal and a **10 s countdown** (`agent.clarification.auto_confirm_timeout_s`, `0` disables the window). Any edit — moving the cursor, picking another option, changing the free text — stops the countdown and turns the request into a human gate; Enter confirms the proposal early; expiry submits it through the normal answer turn, recorded as `source=veritas` with `auto_answer_confirmed` in the audit. The ACP channel runs the same window on `elicitation/create` and applies the proposal when the client does not answer in time.
- Tool approvals take the same confirm path: with a human attached, veritas (or its decision fast path) proposes `Approve` / `Reject` / `Approve & remember`, preselected on the approval card with the same countdown. A token outside the decision vocabulary is not proposed (plain human gate), the confirm window disabled means a plain human gate, and without a human attached tool approval is never granted by veritas.
- A Helm chart at `deploy/helm/soothe/` with `values-dev.yaml` / `values-prod.yaml` overlays (IG-817): pgvector, the `soothed` daemon with PVC-backed state and workspaces, and the Langfuse v3 dev stack. Provider keys come from host env or a chart Secret/external Secret. New `make helm-lint`, `make helm-template`, `make helm-dev-*`, and `make helm-prod-*` targets.

### Changed

- Clarification gates are classified in one place (`sloop.clarification.gate_kinds`): `plan_mode_review`, `rail_pause` and — new — `coverage_gate` are **human gates** that never reach veritas; `ask_user` and tool approvals with a human attached are veritas proposals with a confirm window; without a human the veritas answer applies immediately for `ask_user`, while tool approval stays a human gate. The ask_user middleware gate, the station policy, both `clarification_requested` emitters and the TUI all read this classifier; the middleware no longer answers confident `ask_user` calls inline when a human is attached, and the duplicated veritas result classification is shared. In autopilot a coverage gate now follows the human-gate ladder (retry sentinel when opted in, otherwise the goal parks until a human connects) instead of being answered by veritas.
- `agent.clarification.auto_min_confidence` defaults to **0.65** (was 0.4).
- `clarification_answered` events carry `questions`, `answers`, `origin_node`, `step_id` and `gate` so a surface holding an open card can close it; the TUI marks such a card answered instead of leaving it at "Awaiting your answer".
- The skill-loading message card is simplified: the `User request: …` row is removed (the card now shows only the title row and the skill description), and body expansion toggles only from a click on the title row — clicks on the description or rendered body no longer expand the card, matching the step card's title-row click behavior. The Ctrl+O toggle is unchanged.
- **Sandbox configuration is relocated under `security:` (RFC-CORE-013 / IG-815)**: `config/develop/nano.yml`, `config/production/nano.yml` and the daemon setup template now place the sandbox block at `security.sandbox`; the network policy surface is the object-only `security.sandbox.network` with classes `loopback` / `lan` / `public` / `metadata` / `multicast`. Specs: RFC-CORE-013 added (RFC-CORE-012 archived) plus the coreagent index/history/namings and IG-815 implementation guide. This is a **hard cut** — the top-level `sandbox:` block, backend-level `network` / `egress` keys, boolean shortcuts, and `local_network` (renamed `lan`) are load-time migration errors on the next soothe-nano floor bump; there is no compatibility window or `schema` field.

### Fixed

- The TUI no longer keeps showing "Offloading" when a context-summarization stream stalls: stream heartbeat and dispatch-retry notices replace the stale spinner with the current phase ("Thinking" or "Retrying with attempt").
- A clarification answer (ask_user, coverage gate, plan-mode review) now resumes the parked goal record in place instead of minting a new goal record. Previously the new record's id (`…_goal_1`) mismatched the ids the relay inbox entry and scratch projection were tagged with (`…_goal_0`), so the relay's stale-goal filters dropped the parked clarification and scratch on hydration — leaving the loop without a decision and cascading three fatal errors ("Execute without decision" → "Record iteration without plan/decision" → "Goal completion reached without plan result") while the human answer was discarded.

### Removed

- Both Docker Compose stacks (root `docker-compose.yml` and `config/production/docker-compose.yml`), the Compose-only `config/production/example.env` and `config/develop/init-langfuse-db.sql`, and all `make docker-*` / `reset-the-world` targets. Deployment is Helm-only; there is no Compose compatibility path. Existing Compose state must be copied into the new PVCs before cutover.
- Resume replays of veritas-arbitrated clarifications (e.g. coverage gates) no longer re-run the veritas LLM on the answer turn; the recorded human answer is consumed directly through the interactive relay, saving a wasted LLM round trip.
- A terminal execute fatal (no decision on scratch) routes straight to FINALIZE instead of cascading through record/reconcile, which fatal on the same empty scratch. Step-level fatals keep the record → reconcile → root_eval recovery flow.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.4.3...v1.4.4

## [1.4.3] - 2026-12-01

### Changed

- The nano floor rises to `soothe-nano>=2.1.8`, which fixes the dead-key validation error raised when `sandbox.enabled: false` is combined with a present `sandbox.backend.os_sandbox.network` block. Operators can now keep a fully-configured backend in place and toggle only `enabled` — the backend (including `network`) is silently ignored when the sandbox is off.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.4.2...v1.4.3

## [1.4.2] - 2026-12-01

### Changed

- TUI error displays condense embedded tracebacks into a short crash summary — the friendly reason line, the final exception, and its deepest `at file:line` frame — instead of flooding the view with the full stack. This applies to step-failure card bodies, footer reason suffixes, retry status lines, goal-tree quick-view step tails, and one-line tool-row error summaries (a `run_python` traceback now shows `ZeroDivisionError: …` instead of the `Traceback (most recent call last):` header). The full traceback remains in the step event payload for logs.
- The nano floor rises to `soothe-nano>=2.1.6`, which ships the RFC-CORE-012 os_sandbox tiered network egress policy (`network` key: `loopback` / `local_network` / `public` switches, `loopback_ports` narrowing, `unix_sockets` allowlist, boolean shortcuts; omitted key = public-only default on the Seatbelt tier). The host config examples (`config/develop/nano.yml`, `config/production/nano.yml`, the daemon setup template) and the daemon network-tier docs are updated to the new surface, with the RFC/IG landing under `.platonic/specs` and `.platonic/impl`.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.4.1...v1.4.2

## [v1.4.1] - 2026-12-01

### Changed

- TUI thinking-row slimes animate only while a goal is executing: idle-row spinners (the daemon-connect wait before any goal is submitted) advance the spinner but render no slimes at all, and a row whose duet never ran hands nothing to the tip row, so a freshly started TUI no longer shows a sleeping pair it never played (`LoadingWidget` gains an `animate_slime` gate driven by the app's agent-running state).

### Fixed

- A deterministic stream abort is no longer mislabeled as a user cancel or retried pointlessly. When a `SystemExit`/`KeyboardInterrupt` escapes into the event loop (e.g. model code calling `sys.exit` inside `run_python`), asyncio converts it to a bare `CancelledError`; the goal interrupt record was hardcoded `user_cancelled` and the daemon burned its unexpected-cancel retry on a stream that fails identically (~30s wasted, then "Agent stream hit an unexpected cancellation"). `soothe.runner.cancel_cause.classify_cancellation` now walks the exception context chain: the goal is marked `stream_aborted`, and the daemon skips the retry and surfaces the root cause in the stream error.
- The plan-review card folds the `Plan saved to: …` footer into the decision header — `Plan review: (saved to <path>)` — so the card carries one decision line instead of a separate full-width footer row (which painted an unwanted background block under tmux). The plan preview doubles its display height (24-row floor, 40-row cap; the answered card's expand view doubles again), and the redundant "Action for this plan…" prompt line above the option labels is gone.


- Approving or rejecting a plan no longer leaves review flags or plan drafts in the checkpoint for the next goal.
- Dismissing a plan-review card no longer sends the next message as an answer to the abandoned review.
- Queued approval cards now wait for the previous answer's resume turn before becoming interactive.
- Restored plan-review cards keep their plan body and decision controls instead of degrading to plain text.
- Plan approval actions no longer appear in place of the plan body in completion reports.
- Legacy checkpoint formats for pending approvals are no longer accepted; finish in-flight approvals before upgrading.
- Escape now reaches focused approval cards and handoff bars instead of being swallowed by the app-level binding.
- Parked plan reviews now survive a worker restart and are dropped when a new goal replaces them.
- Approval docks shrink instead of pushing the chat input off the screen on short terminals, and label plan reviews correctly.
- Comment input Enter no longer submits a multi-tool approval before every tool has a decision.
- Locally queued goals no longer stay parked in the queue bar after a goal completes: a clarification/tool-approval card left unsubmitted by an earlier suspended goal (answered as a new goal, cancelled, or consumed server-side) kept the queue-drain gate latched forever, so queued goals never drained even though the loop was idle. When the loop reaches its terminal boundary the TUI now releases the orphaned card (collapsed as "Superseded — goal already completed", without routing an empty answer) and clears the pending-answer flag; the same release runs when a goal completion is recovered from the ledger after a stream abort.
- Approving the plan review on the first cycle no longer loses the plan draft: the relay learns its goal id at construction (hydration alone cannot provide it before the first park writes `relay_state`), so the parked scratch is goal-tagged and survives the answer turn's goal filter — the follow-on exec goal keeps the approved plan path and the plan body stays in the completion report.
- Option rows borrowed from a later question are hidden until that question is shown, so a first question with fewer options no longer renders phantom blank numbered rows.
- Restored pending multi-tool approvals stay non-interactive (plain text) instead of degrading to a single-question card that would answer only the first tool and fail-safe-reject the rest.
- The approval dock's viewport clamp only shrinks the dock: on tall terminals the cap no longer rises above the static 56-row limit.

## [v1.4.0] - 2026-12-01

### Added

- TUI thinking-row slime duet: a pink slime girl joins the hopping green slime — the pair wanders their own halves of the blank space, walks to the row's center to meet around a floating heart (encounters trigger on phase-label step boundaries and every ~8s of wandering), celebrates with a synchronized stretch hop, and both doze off side by side on the tip row where the hero stopped, waking there when the next loop starts. The story varies: ~30% of encounters end in a shy near-miss — the pair brushes past each other at the center and keeps going, each ending up on the other's side of the row until the next encounter swaps them back — and after a celebration the girl may walk off the right edge for anywhere from 4s up to 3 minutes; while she is away the hero has the whole row to himself and she walks back in from the edge later. The tip row now repaints when it becomes visible and long decorative tips truncate with an ellipsis so the sleeping pair always has room (transient notices keep their full text and the pair waits off-row). This also fixes the sleeping pair never appearing after loop end: the handoff rendered while the tip row was hidden, where `content_size.width` is 0, and nothing re-rendered when the row came back.

### Changed

- TUI widget animations (thinking-row spinner and slimes, cognition step cards, assistant streaming dot, plan quick-view panel) now share a single app-level animation clock instead of one `set_interval` timer each — an idle TUI no longer wakes the UI thread once per animated widget every tick — and the thinking-row line render is memoized against a signature so no-op ticks skip the repaint entirely.
- Checkpoint persistence hot paths stop re-serializing state: index-only flushes (the coalesced 5s default) no longer pay a full checkpoint `model_dump` (the dump is now lazy, taken only on the recovery insert / full-write paths), goal-boundary durable writes dump the checkpoint once instead of two-three times (the cold-blob split reuses the payload), and the daemon-metadata merge inside that transaction reads the seven preserved keys via JSONB extraction instead of deserializing the whole checkpoint blob.
- Goal history fetches are incremental: the daemon card ledger maintains archived goal segments as mutations arrive (boundaries freeze their pre-boundary card fold) instead of re-folding the full persisted mutation log on every `fetch_loop_history`, so each request costs O(live segment) rather than O(full log); `replace_with` recompute semantics and load-time dropping of inconsistent mutations are unchanged.
- ContextEngine ledger persistence snapshots memoize the per-entry `model_dump` on the ledger entry, so repeated `save()` calls (per execute step) only serialize newly recorded messages instead of re-dumping the whole capped ledger each time.
- Persistence-writer resource hygiene: the flush loop reuses one PostgreSQL write backend across flushes (rebuilt only when a pool reset hands out a different pool instance) instead of constructing a new backend per flush, the released-loops filter set is actually bounded as its docstring claimed (cleared past 10k entries), and the CE PostgreSQL read path resolves the shared pool wrapper once instead of per read.
- Raise the soothe-nano floor to 2.1.4 (skill-index scan window and event-loop offloads, per-session tool-result storage with retention, MemU mappings cache, bounded daemon bookkeeping).

### Fixed

- Fix parallel execute waves piling every step's thinking section onto the last-started step's card: each wave step is a direct top-level CoreAgent stream whose LLM chunks all carry the root namespace `()`, and the TUI's root-namespace binding points at whichever step started last, so reasoning and step-text routing had no per-step attribution (tool events escaped via their unified `{step_id}:s:` call ids). The executor now stamps the owning step id onto `messages` chunk metadata (`STEP_ID_METADATA_KEY` in `soothe.ux.execute_namespace`, mirrored in the client twin), and TUI reasoning, scoped step-text, and execute-step prose routing resolve through the stamp first; stamped resolutions never bind the shared root namespace key, so unstamped chunks keep their existing fallback behavior.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.3.14...v1.4.0

## [v1.3.14] - 2026-11-30

### Fixed

- Fix a clarification answer to an already-resolved (or raced) ask degrading to a goal with an empty original request — the bf99 re-ask incident: goal completion is now gated while a clarification is parked (sloop goal finalize, CE goal completion, and the turn's goal boundary all hold `awaiting_clarification` instead of completing underneath a pending ask), an answered request clears the goal park so the status stays live, and an orphaned answer arriving when the loop is not parked is converted daemon-side into a seeded continuation goal carrying the origin request plus the operator's answers (deterministic `fol_clar_*` id, duplicate submission dropped) instead of a bare answer-text goal. The fallback CE goal creation seeds its description from the loop's prior goal and logs loudly rather than creating an empty goal.
- Fix the accumulated status-bar token total resetting to 0 at every turn boundary (and reading 0 during long first steps): when provider stream chunks carry no `usage_metadata` (endpoints that ignore `stream_options.include_usage`), the turn-end fold now commits the authoritative per-goal total learned from StrangeLoop lifecycle events into the loop baseline instead of dropping it — including on the interrupt path — so the accumulated display is monotonic across turns.
- Fix TUIs attached to an already-running loop never updating their token display: the passive background event consumer now merges `total_tokens_used` from `step.completed` / `strange_loop.completed` / `plan.phase` frames (active turns already did this in their own stream loop).
- Fix the plan quick-view panel (Orchestrating) placement: it now mounts inside the bottom chrome directly above the thinking row (below the approval dock and queued-goals bar), so it always sits between the thinking row and the other containers instead of above the ask-user container.
- Register the `stream_resume` RPC in the protocol params registry: the handler, replay buffer, asyncapi entry, and client integration shipped in v1.3.9 but the (type, method) schema entry was never added, so every client `resume_stream` call was rejected with `-32602` before dispatch and silently fell back to the card-ledger reattach replay. Wire-level dispatch tests now cover the registered path.

### Removed

- Remove the five production-dead `SootheApp` binder delegates (`_convert_messages_to_data`, `_convert_event_to_message_data`, `_collect_cognition_card_replay`, `_convert_loop_events_to_data`, `_merge_history_sources`) — thin re-exports of `soothe_cli.display.card_binder` kept only so tests could call them via the app; tests now target the binder functions directly.
- Remove the redundant `_seed_loop_token_baseline(loop_id, …)` token helper: its only production caller was the `_lc_loop_id`-threading wrapper `_seed_loop_token_from_checkpoint`, which now owns the logic.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.3.13...v1.3.14

## [v1.3.13] - 2026-11-30

### Fixed

- Fix the plan-review preview collapsing to a few unreadable lines inside the approval dock: the `saq-body-box` now pins a 12-row min/max height (absolute rows resolve during the dock's auto-height measurement) and scrolls once the plan body exceeds it.
- Fix duplicated "Cancelled by user" line when expanding an interrupted step card: the expanded detail body no longer re-renders the interrupt label, so the status footer stays the single cancel line.

### Changed

- Auto-focus every docked clarification card: plan review, ask_user, and tool approval head cards take keyboard focus the moment they land (or are promoted), in any composer mode, and hold a protected focus region until answered.
- Unify goal follow-on handoff on a single `FollowOn` contract (`completed.follow_on`, design slices 1–4): plan approve hands off with `confirmation="auto"` (unchanged behavior, one-release `follow_on_exec` alias), ask-mode answers park a user-confirmed handoff (`confirmation="user"`) as a durable daemon entry with the goal boundary committing as `handed_off`, and the TUI follow-up bar becomes the handoff surface — "Execute in agent mode" / "Draft a plan" send a `loop_follow_on` confirm signal while Esc dismisses daemon-side. Handoffs persist through resume and continuation boundaries record the handoff id for lineage; the composer mode flip remains badge-only, never the execution mechanism.
- Plan execution fidelity and cost (IG-811): plan refinement projects the execute_step ledger as evidence (dropping plan-shaped rows); grounded approved-plan paths are retained as path-only APPROVED PLAN references; a `TypeError` anywhere in an LLM exception chain classifies a step failure as fatal; step retries seed their decompose verdict from persisted per-step JEV verdicts; plan/ask strip logs dedupe per (mode, step); `plan_decision.total_steps` counts every actionable DAG node; and an interrupted goal surfaces its in-flight todo snapshot as execute evidence. The plan-mode addendum hard-requires a `## Plan: <title>` final message.
- Raise the soothe-nano floor to 2.1.3 and bump soothe-client-python to 1.2.4 (follow-on handoff client methods).

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.3.12...v1.3.13

## [v1.3.12] - 2026-11-28

### Fixed

- Fix loop crash on worker resume: decompose proposals that survived a checkpoint now hydrate back into model objects instead of plain dicts, resolving `'dict' object has no attribute 'parent_step_id'` in RECONCILE.
- Fix token count overflow in the status bar: large counts now render with semantic suffixes (`3.8M` instead of `3814.9K`).

### Changed

- Switch live TUI timers to compact clock format: running elapsed now shows `11:10` (mm:ss) instead of `11m 10s`, and `01:11:01` (hh:mm:ss) for durations over an hour.
- Split token display: the thinking row shows per-goal consumption while the status bar (bottom-right) always shows the accumulated loop total, visible even at zero.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.3.11...v1.3.12

## [v1.3.11] - 2026-11-27

### Changed

- Replace goal display snapshot freezing with goal boundary markers: the turn-terminal commit now appends a `goal_boundary` mutation (carrying goal text, status, and the full goal completion report body) to the durable per-loop mutation log, and `fetch_loop_history` folds segments from that log with read-repair — a completed goal's segment is guaranteed to end on the full report card. No more frozen-snapshot table, live-tail reset, or best-effort freeze that could silently drop the report (resumed transcripts ending on the coverage-eval card).
- Make loop resume read the single authoritative transcript (the persisted card mutation log) instead of frozen snapshots plus a live tail; card ingest lag can no longer erase history because the log is never reset.

### Removed

- Remove the `goal_display_snapshots` store table and API (SQLite and PostgreSQL backends) and the write-time snapshot collapser repair (`build_goal_snapshot`, `_ensure_assistant_card`, `split_cards_by_user_segments`); display cards and goal segments are now projections of the mutation log.

### Fixed

- TUI image paste: document and use `Ctrl+V` as the paste-image shortcut. `Cmd+V` can never reach the TUI on macOS — terminals intercept it as their own paste action, and an image-only clipboard produces no paste payload, so the unmatchable `cmd+v` binding key was removed from the composer (no user-visible behavior change for `cmd+v`, which previously did nothing) and the composer placeholder, help screens, and attachment hints now say `Ctrl+V`.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.3.10...v1.3.11

## [v1.3.10] - 2026-11-27

### Changed

- Eval steps skip the step-completion cognition summary: their structured coverage verdict already is that line, cutting a 3–5 s summarization call from the critical path between steps.
- Soften the coverage-eval gate: stalled progress signals no longer unconditionally force an evaluation — they force one only at high confidence, a newer confident completion signal supersedes stale stall noise, and remaining signals become evidence for the model-side evaluation decision (the fail-safe still runs the evaluation; complex goals keep the hard force).
- Make `StepCloseReport.goal_portion_complete` / `early_exit` required so structured-output hallucinations are rejected immediately instead of yielding default-filled reports.
- Bound `assess_step_close` with a 120 s deadline (requires soothe-nano ≥ 2.1.1): the assessment stays advisory with a fail-closed fallback and can no longer hold the loop hostage behind a slow thinking model.
- Raise the `soothe-nano` floor to 2.1.2 so `analyze_image` / `extract_text_from_image` get a 180 s per-tool timeout instead of the 60 s default (both wrap a full multimodal model call that routinely exceeds 60 s on large images).

### Fixed

- Stop `root_eval` from logging "complex goal ran as single leaf; force Eval" when the evaluation was actually forced by pending progress signals on a non-complex goal.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.3.9...v1.3.10

## [v1.3.9] - 2026-11-27

### Added

- Add `analyze_image` and `extract_text_from_image` tools for workspace-anchored image understanding and OCR, enabled when the `image` / `ocr` model roles are configured.
- Add `/ask` slash command (CLI and TUI) for read-only, answer-only turns.
- Add TUI `/attachments` command to list or clear media attached to the composer.
- Add `stream_resume` RPC so the TUI replays missed stream frames after reconnect and reports evicted gaps.
- Add structured per-thread audit store selected by `persistence.default_backend`, replacing `conversation.jsonl`.
- Persist queued user turns across daemon restarts and show a reconnect banner when the daemon changes.

### Changed

- Replace daemon vision preflight with on-demand vision tools; remove the preflight service and its prompt chain.
- Default `agent.loop.checkpoint.auto_resume_on_start` to `true` so restarts re-enter incomplete loops.
- Land daemon image attachments in the turn workspace with age-based pruning.
- Show attachment sources and support multi-image paste, image re-encoding, and overflow toasts in the TUI composer.
- Landed image attachments from `input/attachments/` to `.soothe/cache/attachments/`: attachments are now engine-local cache (excluded from workspace sync, hidden from agent listings, TTL-pruned locally) instead of synced content-tree files.
- TUI automatic focus moves route through a single focus coordinator (`soothe_cli.tui.focus`): prioritized requests (manual tool-approval head card > clarification/plan-review inputs > lone primary input > chat prompt) with confirm-and-retry convergence replace the scattered fixed-delay autofocus attempts, so a manual-mode tool approval reliably takes focus and turn-teardown chat refocus can no longer race it back.

### Removed

- Remove daemon setting `max_concurrent_vision_preflight` (and its `daemon.yml` template key).

### Fixed

- Stop workspace sync from deleting `.soothe/**` engine state during reconcile.
- Keep stream event sequence numbers from rewinding across daemon restarts.
- Strip phantom media placeholders from history-recalled TUI submissions.
- Paste clipboard text with Cmd/Ctrl+V when the clipboard has no image.
- Keep plan-review approval controls reachable in bounded-height cards.
- Prevent plan-mode goals from reaching mutating dispatch via root evaluation.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.3.8...v1.3.9

## [v1.3.8] - 2026-11-26

### Added

- Turn-scoped workspace sync facade (`soothe.workspace.sync.TurnScopedWorkspaces`): hosts that bracket agent turns with open/close hooks get the full per-turn sequence (manifest load, content-tree materialization, reconcile, dirty tracking, checkpoint commit) from one entry point instead of reimplementing it over `WorkspaceManager`.
- Workspace-sync streaming for large files: content-tree uploads and restores transfer in bounded-size chunks (s3 multipart with explicit chunk size and concurrency; ranged GETs for reads), so MB–GB files never sit whole in memory; content hashes are verified end to end.
- `TurnCommit` result object (IG-804): `TurnScopedWorkspaces.close_turn` reports the turn's persistence outcome (`persisted`/`version`/`error`) instead of returning `None` — commit failures are visible to the host, not just logged.

### Changed

- **Workspace sync is single-root and single-writer (IG-804, breaking).** One per-run backend root (host base URI + `<run_id>`) holds both key spaces: the plain content tree (authoritative file store) and the engine-private manifest (`<run_id>/.workspace/manifest.json`). `WorkspaceManager`/`TurnScopedWorkspaces` take a single `backend_factory` (the `backend` + `content_backend_factory` pair and the `{workspace}` URI-template mechanism are gone), and `Workspace` takes a single `backend`. Concurrent-turn bookkeeping (shared-open refcounting, sole-active-turn reconcile gating, last-turn-out close) is deleted — hosts must serialize turns per workspace (single-writer contract, enforced by the host at its own gate). A failed commit keeps the workspace open so its dirty set survives to the next turn's commit; a clean commit closes the workspace and releases its per-run backend. Migration is a clean cutover: old `system/engine/runs/<wsId>/manifest.json` objects become inert orphans and manifests restart at version 1.
- **Workspace sync is content-authoritative (IG-803, breaking).** The plain content tree is the single authoritative file store and the manifest is the atomic commit point: `Workspace.checkpoint()` streams dirty files to the content tree (per-file atomic), mirrors deletions, then writes the manifest (version+1, `if_match` optimistic concurrency) before acknowledging the dirty set; a crash mid-close leaves per-file atomic state that the next open re-materializes. Mid-turn durability policy is "turn completion = persisted" — no debounced auto-checkpoints, no staging rows. S3 write volume roughly halves (one representation instead of CAS + content mirror).
- **soothe-daemon no longer wires workspace sync.** `loop_new` requests carrying a `workspace_sync_source` or a URI-shaped workspace are rejected fail-loud with `WORKSPACE_RESOLUTION_FAILED` — sync is a host-side capability (driven through the turn-scoped facade). The daemon-side `workspace_sync` config block, sync manager singleton, the dead `workspace_sync_source` loop-metadata persistence field, and the dev-stack `soothe-minio`/`soothe-minio-init` services are removed.

### Removed

- Workspace-sync CAS subsystem (breaking): the `workspace.state` SQLite staging store, CAS blob key space and materializer, SNAPSHOT/DELTA checkpoint payloads, the background uploader, the checkpoint debouncer, and the publish/artifact channel. Existing deployments keep their old `blobs/`, `runs/<wsId>/checkpoints/`, and `artifacts/` objects as inert orphans (bucket GC is manual).
- `WorkspaceSyncConfig` from the shared config surface.
- `is_remote_workspace_uri` from `soothe.workspace` / `soothe.workspace.resolution` — its last consumer (the daemon sync wiring) is gone; the sync factory's own scheme allowlist is the single SSRF gate (`soothe.workspace.sync.factory`).

### Fixed

- Content-tree restore could escape the workspace root through a broken symlink at the destination, and unvalidated remote listing keys reached path joining; both are now rejected/replaced.
- s3fs streaming against chunked-intolerant S3-compatible stores (e.g. Tencent COS): transfers use known-length multipart parts and ranged reads, and the integration config disables botocore's default request checksums (aws-chunked framing COS rejects).
- Trivial single-step goals finish with their verified step recap instead of waiting for a separate report generation call (`agent.loop.rules.completion.ledger_direct_passthrough_max_tool_calls`, default 4).
- Goal token totals now include completion-report synthesis tokens and report real provider usage (`soothe-nano>=2.0.14`); estimated totals stay marked as approximate.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.3.7...v1.3.8

## [v1.3.7] - 2026-11-25

### Added

- Approval dock (`Ctrl+R`): pending clarification/approval cards pin in a docked bar above the queued-goals bar instead of mounting inline in the transcript; multiple simultaneous approvals queue FIFO, only the head card is interactive, and the dock never steals focus from the chat input.
- Manual clarification mode (Shift+Tab cycle: Auto → Bypass → Manual → Plan → Ask): every clarification the veritas leg would answer inline is routed to the human relay instead; seeded by `agent.clarification.default_mode: manual`. In manual mode a tool approval landing in the dock takes keyboard focus automatically (clicking the chat input or Tab moves focus back; auto/bypass/plan/ask and ask_user cards never steal focus), and the status badge uses a theme-independent magenta so it never blends into bypass's amber.- Approve & remember on tool-approval cards: mints a loop-scoped generalized grant (command prefix or parent directory) so the same class of action never re-asks within the loop. Approval cards render compact: options are label-only (no verbose descriptions), and the question line no longer repeats the tool/argument preview already shown in the card header.

### Changed

- Goal-completion reports stream with the fast model role by default (`agent.loop.goal_synthesis_model_role: fast`), bounded by `goal_synthesis_idle_seconds` (default 60s, `0` disables).
- Step-card todo panes render every item with no overflow cap — live progress is always visible instead of hiding the running item behind a `+N more` row (the tools and files panes keep their preview caps).
- Step-card activity panes stack in a new reading order — todo first (the step's progress readout), then tools, files, thinking — and each pane's `──── title ────` header rule now renders in that pane's own color (label and counter bold), so sections are visually distinct at a glance. The tools pane uses the calm success green (matching its ✓ row icons) instead of the loud accent color.
- Step-card thinking pane is a plain text window (default 10 lines, up from 8): reasoning lines render verbatim with no bullet prefix and no per-line character cap, showing only the latest lines; the pane-width layout bound still clips lines wider than the terminal.
- The thinking pane no longer styles reasoning as italic: tmux terminals without `sitm` render italic as reverse video, painting a solid background block behind the whole pane. The muted foreground alone distinguishes the pane.
- Multi-tool approval gates collect one explicit decision per pending tool call, with a per-tool recap before submitting; hydrated transcripts keep the per-tool decisions.

### Fixed

- `Ctrl+R` (focus approvals) never actually focused the head card: `Widget.focus(visible=False)` raises a `TypeError` on this Textual version (`scroll_visible` is the parameter) and the error was silently suppressed — fixed to `focus(scroll_visible=False)`, and the new manual-mode dock autofocus uses the same call.
- Manual-mode dock autofocus lost the race against turn teardown: when the loop paused for a HITL answer, cursor reactivation at turn end refocused the chat input after the approval card had already taken focus. Cursor reactivation now skips the steal while a manual-mode tool approval is pending; the input regains focus once the card is answered, clicked, or Tab moves focus over.
- Step card files pane: the `+N more edits` overflow line now leads the pane like the tools and todo panes, instead of trailing below the visible rows.
- Execution token statistics no longer collapse to content-based estimates: wire events carry `token_usage_source`, goal token snapshots include the completion synthesis, and the TUI marks estimated totals.
- Every `ask_user` now terminates in an answer, an honest unanswered sentinel, or a park — the fake `"(retry)"` answer and silently-swallowed dismissals are gone; `agent.clarification.autopilot_retry_on_fail` now defaults to `false`.
- Manual clarification mode never decides on the operator's behalf when no human is attached: safety escalations and rule-unresolved gated calls park the goal for a later-attached human instead of auto-deciding.
- Manual mode escalates user deny-rule hits to the human instead of rejecting inline (the operator may override their own rule). Deny results carry a synthesized `deny_rule:<tool>:<pattern>` rule id routed through the existing `escalated_rule_id` plumbing; a human approval stamps an exact `{"rule": "deny_rule:…"}` allowlist record the pipeline honors at stage 1, so an approved override auto-clears retries of the same deny-matched action for the rest of the loop. Signature/prefix/dir grants never override deny rules, and `active_in_bypass` keeps deny absolute even in manual.
- Approving the first tool of a batched approval gate no longer silently rejects the remaining tools; every tool gets an explicit decision.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.3.6...v1.3.7

## [v1.3.6] - 2026-11-24

### Added

- Automatic in-execution step retry: failed steps retry inside the Execute phase on the same checkpoint thread, preserving prior tool calls and session history (config: `agent.loop.step_retry_max_attempts`, `step_retry_backoff_base_seconds`, `step_retry_backoff_max_seconds`).
- Step-retry visibility end to end: `step_retry` wire events, TUI retry/recovery badges on step cards, and daemon reconcile across restarts.
- Failed steps are re-planned and re-dispatched at the eval boundary in all interaction modes after the retry budget is exhausted.
- New `observability` extra (`soothe[observability]`) declaring the runtime Langfuse dependency; tracing warns instead of silently dropping exports when absent.

### Changed

- `agent.loop.max_step_retries` now covers eval-boundary re-dispatch in all modes; in-execution retry is bounded separately by `step_retry_max_attempts`.
- Tool-approval answers use an exact-match decision vocabulary; empty or unrecognized answers fail safe to reject (previously they defaulted to approve).

### Fixed

- Daemon RPC surface enforces authorization when identity is enabled: admin/destructive RPCs, WebSocket command dispatch, and the ACP upgrade require an authenticated session; `config_get` masks secret-bearing values.
- Feishu inbound works again (per-group/topic loop routing); AKSK creation returns the real one-time secret instead of a fabricated string.
- Runner correctness: pre-warmed worker startup, process-pool truncation notices, per-turn Ray actor cleanup, vLLM/Ollama launcher deadlock, and bounded worker-ready waits in both pools.
- Operator honesty: the stale-worker reaper requires positive evidence before killing, clarification-parked loops are never auto-cancelled by age, cron re-pends stale RUNNING jobs, and stub commands return `not_implemented` instead of fake success.
- Channel hardening: permission-gated media downloads (DingTalk), bounded webhook bodies (Teams), byte-capped media streams (Matrix), SSRF guards (WeChat), trusted authserv-ids only (email), and instance-scoped per-channel config allowlists.
- Persistence lifecycle: the loop persistence writer no longer deadlocks on same-loop init races or closed event loops and drains coalesced checkpoints at shutdown; shared PostgreSQL pool operations are marshalled onto one owner loop.
- A parallel execute wave terminates when a step exits via interrupt or cancellation instead of blocking forever.
- The loop-status heartbeat retries persistence initialization inside its tick loop, so live loops are no longer demoted by a stale `updated_at`.
- Workspace checkpoint recovery reports partial state as partial instead of claiming the newest checkpoint ID.
- `drain_goal_runtime` refuses forged or recycled-PID workspace markers via a spawn-time ownership sidecar (requires `soothe-nano>=2.0.13`).
- Corrupt CE ledger JSON raises instead of silently returning an empty ledger, suppressing partial-work markers.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.3.5...v1.3.6

## [v1.3.5] - 2026-11-24

### Changed

- Require `soothe-nano>=2.0.12` so the Landlock degraded tier keeps shell tools working with the `/dev/null` write carve-out and interpreter-prefix read allowance.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.3.4...v1.3.5

## [v1.3.4] - 2026-11-23

### Removed

- Remove the `firecracker` and `boxlite` loop runner substrates (`loop_runner.runner_mode` now accepts `thread_pool` / `process_pool` / `ray` only) and drop the `boxlite`-based `sandbox` extra.

### Fixed

- Queued goals survive tool-approval pauses: the queue is kept intact while an answer is pending and drained only after the resumed goal completes; queue goals always issue a real turn.
- Queued-goal UI unified on a single labelled, fully bordered `QueuedGoalsBar`.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.3.3...v1.3.4

## [v1.3.3] - 2026-11-17

### Fixed

- Veritas approve/deny answers in prose form resolve inline instead of surfacing spurious human-relay popups: both the auto-mode gate and the relay resume translator classify verdict tokens by word boundary (deny wins on a tie).

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.3.2...v1.3.3

## [v1.3.2] - 2026-11-16

### Added

- Intelligent decompose decisions: a trusted finish-vs-split verdict injects the parallel nudge, re-runs at tool-call milestones and context pressure, and refuses single-subtask proposals on action parents; new `agent.loop.decompose` keys (`root_split_nudge`, `recheck_tool_calls`, `max_rechecks_per_step`, `split_hint_threshold_pct`, `quality_ring_size`).

### Changed

- Bump `soothe-nano` floor to `2.0.9`, `soothe-client-python` floor to `1.2.1`, and `pillow` upper bound to `<13.0.0`.

### Fixed

- Finish-vs-split state is shared across LangGraph hops (previously one classifier call per hop); step-completion cognition quotes the step output instead of continuing it; an invalid `LEDGER_DIRECT` report falls back through synthesis instead of degrading to a stub.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.3.1...v1.3.2

## [v1.3.1] - 2026-11-11

### Added

- Proactive Coverage Evaluation (PCE): a per-loop, signal-only monitor that observes the goal DAG during execution and forces a coverage Eval for single-leaf goals, so goals no longer finalize fully unverified; new `agent.loop.pce` config block.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.3.0...v1.3.1

## [v1.3.0] - 2026-11-10

### Fixed

- Step-completion reports and final answers show real results instead of the `Step completed successfully` placeholder.
- Running steps are verified against the daemon's step DAG and runner state on loop resume, so stale steps show their real outcome instead of ticking forever.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.2.10...v1.3.0

## [v1.2.10] - 2026-11-09

### Added

- TypeSafe report validation gate: the final step output is validated as a goal report before `LEDGER_DIRECT` passthrough, with synthesis as the fail-safe fallback.

### Changed

- `LEDGER_DIRECT` is always the first completion candidate; eligibility uses DAG topology (short linear chains qualify) and the final step's execution output, surfacing the actual deliverable as the goal report.

### Removed

- Remove `agent.loop.final_response` and `AgenticFinalResponseMode` — completion strategy is determined automatically.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.2.9...v1.2.10

## [v1.2.9] - 2026-11-09

### Changed

- Bump the `soothe-nano` floor to `>=2.0.8`, pulling in workspace-scoped `rm` relaxation (in-workspace targets downgrade to an audited risk hint) and the `sudo_rm_rf` pattern-ordering fix.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.2.8...v1.2.9

## [v1.2.8] - 2026-11-06

### Changed

- Bump the `soothe-nano` floor to `>=2.0.7`.

### Fixed

- Goal-completion synthesis streams are guarded by the dispatch idle watchdog — a stalled provider stream re-dispatches once and then falls back to the step summary instead of hanging.
- TUI token usage renders live while streaming, with a full input/output/cache-token breakdown.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.2.7...v1.2.8

## [v1.2.7] - 2026-11-05

### Changed

- Route every `ask_user` through one veritas-arbitrated path, closing the coverage→`search_tools` spiral where the loop repeatedly asked for tools instead of the user.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.2.6...v1.2.7

## [v1.2.6] - 2026-10-30

### Added

- In-flight partial tool-arg wire updates: `soothe.stream.tool_call.update` frames with `partial: true` stream while tool args are still generating, so clients can render progress mid-call (complete-arg repeats opt-in via `agent.loop.output_streaming.emit_complete_stream_tool_updates`).
- `SOOTHE_TUI_DEBUG` is actually wired and no longer capped below INFO.

### Changed

- Step-card activity renders as flat, always-stacked panes (tools → todo → files → thinking) instead of a nested tree, at every terminal width.
- Bump the `soothe-nano` floor to `>=2.0.6`.
- Daemon stream delivery flushes buffered tool-update batches on idle ticks, so the last partial update no longer waits for the tool to finish.

### Fixed

- Step cards surface the CoreAgent reply emitted after a tool call (previously dropped by the phase gate).

## [v1.2.4] - 2026-10-30

### Changed

- Risk-tiered security: built-in `tool_approval.deny_rules` migrate into nano's severity-tiered registry — `critical` matches hard-deny, sub-critical matches surface as risk hints; `deny_rules` is now the user-defined extension point only (default empty).
- Veritas decision fast path: the calibrated risk classifier resolves approval-shaped requests inline with zero LLM calls; untrusted or unavailable verdicts fall through to the LLM leg.
- Loop-scoped grants: approving a call mints prefix/signature/rule-family grants so repeated shapes clear the gate with zero model calls (`tool_approval.dynamic_rules`, cap 256 per loop).
- Bump the `soothe-nano` floor to `>=2.0.4`.

### Fixed

- The clarification relay no longer re-issues the same question on resume, and inbox hydration is idempotent (no more duplicate cards or triple-enqueued interrupts).
- `TypeSafeRiskClassifier` circuit-breaks on permanent HTTP failures instead of retrying the endpoint on every tool call.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.2.3...v1.2.4

## [v1.2.3] - 2026-10-24

### Changed

- Bump `soothe-nano` floor to `>=2.0.3`, pulling in the operation-guard fix that anchors relative tool paths to the workspace root (previously denied as outside-workspace whenever the process CWD differed from the workspace root).

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.2.2...v1.2.3

## [v1.2.2] - 2026-10-24

### Changed

- Bump `soothe-nano` floor to `>=2.0.2`.
- Spec/docs layout migration: RFC specs, implementation guides, and drafts move from `docs/` to `.platonic/` skill-default paths; no IDs, statuses, or content changed.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.2.1...v1.2.2

## [v1.2.1] - 2026-10-21

### Fixed

- `Workspace.materialize_content()` deletes local files absent from the content backend after restoring the tree, so backend-side deletions no longer linger in the workspace.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.2.0...v1.2.1

## [v1.2.0] - 2026-10-18

First stable release on the nano 2.0 train.

### Changed

- Align to nano 2.0: module surface (runner resolver, `soothe_nano.wire` imports) and config scaffold (`tools.execution` → `tools.shell`; `tools.data` / `tools.file_ops` / `subagents.academic_research` blocks removed); pin `soothe-nano>=2.0.0,<3.0.0`.

### Fixed

- Break the unbounded `DISPATCH → ROOT_EVAL → DISPATCH` cycle that exhausted the LangGraph recursion limit and aborted long-running loops on a single goal.
- `GraphRecursionError` is scoped to the current goal (resumable via `retry`/`resume`) instead of aborting the loop thread.
- Checkpoint serde covers every host routing enum, so branch-routing state survives restarts and thread resumes.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.1.0...v1.2.0

## [v1.1.0] - 2026-10-13

### Changed

- **Dissolve `soothe-sdk`**: every `soothe_sdk.*` import resolves to its new home (agent-axis contracts → `soothe_nano.*`, wire/display/ux → host copies); importing it is now a boundary violation.
- Floors: `soothe-nano>=1.4.2` and `soothe-client-python>=1.2.0`.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.0.22...v1.1.0

## [v1.0.22] - 2026-10-12

### Added

- Dual-source workspace sync (content mirror): a second file-tree backend restores the content tree at open and mirrors dirty-file writes and deletions at checkpoint time, so non-engine readers can read the latest workspace state directly.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.0.21...v1.0.22

## [v1.0.21] - 2026-10-12

### Fixed

- MCP tools load again: `SootheConfig.secret_resolver` no longer raises, and tool discovery awaits the async `get_tools` of `langchain-mcp-adapters` 0.3.x instead of failing silently.

### Changed

- Upgrade the langchain ecosystem to the 1.x line (`langchain` 1.4.4, `langchain-core` 1.6.9, `langchain-mcp-adapters` 0.3.2, `langchain-openai` 1.7.0, `langgraph` 1.2.14) and adapt the TypeSafe decision modules to `langchain-typesafe` 0.0.1a3.
- Bump `soothe-nano` floor to 1.3.3.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.0.20...v1.0.21

## [v1.0.20] - 2026-10-12

### Fixed

- `Workspace.checkpoint()` no longer raises on every call — checkpoints actually persist; workspace-root files are tracked; local-filesystem sync backends create parent directories on write.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.0.19...v1.0.20

## [v1.0.19] - 2026-10-11

### Fixed

- The ROOT_EVAL coverage gate finalizes only on a structured `complete=true` verdict, so an incomplete Eval forces a re-audit instead of silently closing the goal.
- Consumed relay-inbox entries roll back when a malformed answer raises, so the user's answer is re-enqueued instead of lost.

### Changed

- Eval steps emit a binding structured `coverage_verdict` tool call instead of a free-prose verdict; `decompose_task` is no longer injected on Eval threads. Bump `soothe-nano` floor to 1.3.2.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.0.18...v1.0.19

## [v1.0.18] - 2026-10-09

### Fixed

- Render a fresh tool-approval prompt for each new step instead of reusing a lingering already-answered card, which silently parked loops in awaiting-clarification with no visible prompt.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.0.17...v1.0.18

## [v1.0.17] - 2026-10-07

### Changed

- Bypass mode permits all gated tool calls by default (`InlineGateConfig.active_in_bypass` defaults to `False`; set `True` to keep deny rules absolute even in bypass).
- Banned safety-rule tool approvals escalate to the human via a new `escalate` outcome instead of silently auto-rejecting (instructive reject in autopilot).
- Scale the graph `recursion_limit` with `agent.loop.max_iterations` so clarification rounds don't abort the loop mid-goal.

### Fixed

- Stale interrupts from a cancelled prior goal no longer leak into the next goal's approvals (interrupts tagged with `goal_id`).
- Bypass-mode `ask_user` defers route to the retry sentinel instead of stalling on an unanswered interrupt.
- Classifier `escalate` verdicts degrade to instructive rejects in autopilot when no human is attached.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.0.16...v1.0.17

## [v1.0.16] - 2026-09-27

### Changed

- Live-read `interaction_mode` in the executor so a mid-wave mode hot-swap reaches steps queued in the current wave.
- Bump `soothe-client-python` floor to 1.0.24 for `interaction_mode` `plan|bypass` support.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.0.15...v1.0.16

## [v1.0.15] - 2026-09-23

### Added

- Auto-compact circuit breaker (`agent.loop.max_consecutive_compact_failures`, default 3) preventing compaction death-spirals that waste API calls.
- Token-budget auto-continuation: `max_tokens` hits inject a "continue" nudge and re-dispatch (`agent.loop.token_continuation_*`, default on).
- Daemon loop stall scanner health check (`daemon.loop_status_reconciliation.stall_timeout_minutes`, default 30).

### Changed

- Dispatch stall recovery favors auto-recovery over fast failure: backoff now extends (1.25^n, cap 600s) instead of shortening; `dispatch_idle_seconds` 180s→240s and `dispatch_retry_max` 3→5 (~2400s total budget vs ~440s), configurable via `agent.loop.dispatch_idle_backoff_factor` / `dispatch_idle_backoff_cap_seconds`.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.0.14...v1.0.15

## [v1.0.14] - 2026-09-21

### Added

- Inline tool-approval gate (`AutoModeMiddleware`): deny-rule and safety rejects resolve inline as instructive errors, auto-mode approvals execute silently, and only genuinely human decisions emit the approval interrupt (`agent.clarification.tool_approval.inline_gate`).
- `ask_user` inline fast path (`AskUserGateMiddleware`, `agent.clarification.ask_user_gate.enabled`): confident questions resolve inline with zero interrupts; the rest route to the human relay.
- TypeSafe-backed decisions with LLM fallback: intent classification (intake label + response language, own confidence gates) and goal-coverage eval decisions (skipping an audit requires high confidence).
- Swappable calibrated-probability classifier for the tool-approval gate, configured via nano's `classifier_providers` / `classifier` blocks; shipped shadow-only and disabled by default.

### Changed

- Only rule-unresolved tool calls reach the classifier; deny rules, allowlist hits, and safety checks resolve deterministically. Deny rules now also reject calls the old heuristics let execute silently, and stay absolute in bypass mode.

### Removed

- Remove `interrupt_rules.py` (absorbed into the gate's decision table), the veritas tool-approval prompt variants, `tool_approval.allow_rules`, and the dual-model `tool_approval.veritas_fallback` block.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.0.13...v1.0.14

## [v1.0.13] - 2026-09-19

### Added

- Config-gated static breakpoints on the loop graph (`agent.loop.debug.interrupt_before` / `interrupt_after`).
- Single-call scratchpad synthesis: the synthesis prompt self-classifies its scenario and generates in one streaming call instead of a blocking classify round trip plus a stream.

### Changed

- All pending same-thread clarification interrupts resume with one `Command(resume=...)` instead of one park→answer→resume round trip each.
- The clarification inbox is reconciled against CoreAgent checkpoint state each execute turn (stale entries dropped, missing interrupts alerted).
- Trim the DashScope provider pool in develop/production configs to the endpoints with valid credentials (blocked keys previously stalled failover ~3s each).

### Fixed

- Goal-completion synthesis streams are wrapped in `asyncio.timeout(dispatch_idle_seconds)` — a stalled provider falls back to a summary instead of blocking finalization forever.
- Client `cwd` persists as the loop workspace in ACP `session/load` / `session/resume` / `session/fork`.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.0.12...v1.0.13

## [v1.0.12] - 2026-09-15

### Fixed

- Bump `soothe-nano` floor to `1.2.28`: thinking-only streams trigger failover instead of surfacing empty content; empty plan responses retry with a visible-output nudge.

### Added

- Workspace sync wired into the daemon: remote object-store URIs (`s3://`, `gs://`, `az://`) in `loop_new` provision an fsspec sync backend; non-allowlisted schemes are rejected (SSRF prevention).
- GPU-bound Ray actors (`RayConfig.num_gpus`) with in-actor vLLM/Ollama launchers, plus production-grade Ray runner lifecycle (per-actor resource constraints, timeout enforcement, dead-actor detection, cooperative cancellation).

### Changed

- Dispatch stall detection: `dispatch_idle_seconds` defaults to 180s with progressive backoff; the idle timer only fires during the LLM-response gap.
- ACP channel enabled by default — the daemon serves the ACP WebSocket endpoint at `/acp` out of the box.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.0.11...v1.0.12

## [v1.0.11] - 2026-09-13

### Fixed

- Bump `soothe-client-python` floor to 1.0.23: the published 1.0.22 lacked the `autopilot_rail_id` kwarg every TUI turn passed, raising `TypeError`.

### Changed

- All four clients (python/go/rust/typescript) support `autopilot_rail_id` end to end.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.0.10...v1.0.11

## [v1.0.10] - 2026-09-12

### Fixed

- Bump `soothe-nano` floor to 1.2.26: `git rm` is no longer blocked as destructive `rm`; the `run_command` security gate honors loop-scoped human approvals instead of re-denying the same command.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.0.9...v1.0.10

## [v1.0.9] - 2026-09-12

### Added

- Loop-native rail-governed autopilot: `job_create` with `rail_id` routes through the loop graph, and the autopilot `top` dashboard is ported into the TUI `/context` modal with a global loop→goal→step forest view.
- File-edit branch in TUI step cards (action, file path, line-change deltas).

### Removed

- Remove the `soothe-autopilot` package and all legacy standalone autopilot mode; `/autopilot` runs entirely through the loop-native rail path (config `agent.autopilot` → `agent.rail`).
- Remove the `manual` composer mode (Shift+Tab cycle: Auto → Bypass → Plan → Ask).

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.0.8...v1.0.9

## [v1.0.8] - 2026-09-09

### Fixed

- Fix plan-mode approve resume misrouting to `END` — the follow-on exec goal is now enqueued and the plan result set instead of fataling on the next continue.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.0.7...v1.0.8

## [v1.0.7] - 2026-09-08

### Changed

- Hot-swap the agent mode mid-goal on Shift+Tab for all sub-modes — bypass takes effect on the running goal instead of waiting for the next turn dispatch.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.0.6...v1.0.7

## [v1.0.6] - 2026-09-07

### Changed

- Route banned safety-rule tool approvals to a human via a new `escalate` pipeline outcome instead of silently auto-rejecting.
- Make the step circuit breaker progress-aware: a deterministic stall triggers a guided retry before tripping fatally.

### Fixed

- Interrupt-resumed dispatches no longer count as failures in the step circuit breaker — steps needing several approvals no longer trip "re-dispatched N times without progress".
- Loops parked for clarification survive worker restarts (parked goals recognized as intentionally paused and resumable instead of demoted to idle/cancelled).

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.0.5...v1.0.6

## [v1.0.5] - 2026-09-03

### Added

- `QueuedGoalsBar` TUI widget: all queued goals as selectable rows above the chat input (keyboard navigation, edit, cancel, `Ctrl+q`).
- `FirecrackerLoopRunner` and `BoxLiteLoopRunner` isolation substrates (`loop_runner.runner_mode: firecracker|boxlite`).
- MinIO object storage in the dev docker-compose stack plus a `workspace_sync` config block for local S3-backend testing.
- PostgreSQL-backed `WorkspaceStateStore` for workspace sync (unified persistence backend).

### Changed

- All runner configuration nests under a single `loop_runner` block (`runner_mode: thread_pool|process_pool|ray`); the flat fields are removed — env override `SOOTHE_DAEMON_LOOP_RUNNER__RUNNER_MODE`.
- Runner classes/keys renamed for clarity (`PoolLoopRunner`→`ProcessLoopRunner`, `worker_pool`→`process_pool`, `distributed`→`ray`); rails move into `soothe` as `soothe.rails`.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.0.4...v1.0.5

## [v1.0.4] - 2026-09-01

### Added

- Bypass permissions mode: the StrangeLoop proceeds without human-in-the-loop interrupts for tool calls.

### Changed

- Bump `soothe-nano` floor to 1.2.21 and `soothe-client-python` floor to 1.0.21.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.0.3...v1.0.4

## [v1.0.3] - 2026-08-31

### Added

- `root_eval` retries failed steps in read-only modes (`plan`, `ask`) before finalizing, gated by `agent.loop.max_step_retries` (default 2).

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.0.2...v1.0.3

## [v1.0.2] - 2026-08-30

### Changed

- Dispatch watchdog simplified to a single idle timer (`dispatch_idle_seconds`); new `dispatch_retry_max` (default 3) retries on the same LangGraph checkpoint.
- `global_max_llm_calls` lowered to 3 and enforced as a concurrent-stream semaphore (≤ `max_parallel_steps`).

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.0.1...v1.0.2

## [v1.0.1] - 2026-08-30

### Added

- Conditional `interrupt_on`: only dangerous tool calls trigger human-in-the-loop.
- FIFO `ClarificationQueue` replaces first-wins capture, so clarifications process in arrival order.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v1.0.0...v1.0.1

## [v1.0.0] - 2026-08-29

### Changed

- **1.0.0 stable release** — all monorepo-owned packages mark `Development Status :: 5 - Production/Stable`; first-party upper bounds raised to `<2.0.0`.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.11.0...v1.0.0

## [v0.11.0] - 2026-08-29

### Changed

- Version bump release; no user-facing changes.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.10.40...v0.11.0

## [v0.10.40] - 2026-08-29

### Fixed

- `ask_user` coerces invalid LLM output instead of crashing the loop (over-long headers, wrong option counts, whitespace-only questions); decomposition proposals drop out-of-range or self-referential deps instead of rejecting the whole proposal.
- Eval coverage-audit prompts constrain the thread to assessment only, stopping Eval rounds from burning a full loop on exploratory tool calls.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.10.39...v0.10.40

## [v0.10.39] - 2026-08-28

### Changed

- Default `agent.clarification.default_mode` to `manual` (interactive runs route clarifications through the TUI relay; autopilot still forces auto); bump `soothe-nano` floor to 1.2.14.

### Removed

- Remove dead config keys with no runtime reader across the agent/autopilot/loop/clarification/daemon blocks.

### Fixed

- Veritas defers preference-soliciting questions to the human instead of fabricating answers; tool output and raw tool-error text no longer leak into the user-visible assistant message.
- SLA template keys now match `SlaConfig` field names (previously silently ignored).

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.10.38...v0.10.39

## [v0.10.38] - 2026-08-26

### Changed

- Auto clarification auto-approves safe tool actions via veritas (re-add `tool_approval` to `agent.clarification.force_manual_origins` to force a human on every action).

### Fixed

- Clarification focus fixes: the comments input no longer steals cursor focus, and tool-approval popups focus the Approve action.
- Clarification answers resume the interrupted agent in-thread via `Command(resume=...)`, so the approved tool executes and the agent continues with full context; the silent dead-end after submitting an answer (empty step DAG on resume) is fixed.

## [v0.10.37] - 2026-08-26

### Added

- `ask_user` LLM-callable tool emitting a structured LangGraph interrupt, wired into the relay; `deepagents` `action_requests` interrupts route through the clarification relay instead of being silently auto-approved; `AskUserPromptMiddleware` directs the model to `ask_user` at every clarification/approval gate.

### Changed

- Thread ids decouple from step ids (random ids, linear reuse); interrupt resume reuses the original step thread with `Command(resume=...)` — no re-dispatch, no synthesis workaround.

### Fixed

- `resume_thread_id` persists through the graph checkpoint so the resume path survives the pause/resume round-trip (previously a fatal error after the user answered); `GraphInterrupt` during stream routes into the relay instead of crashing the step.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.10.36...v0.10.37

## [v0.10.36] - 2026-08-25

### Changed

- Default `agent.clarification.default_mode` to `manual`.

### Fixed

- Pasted-text edits preserve the full paste payload around `[Pasted text #N]` tokens; plan-review char limits raised (24000/3000 → 200000/200000) so large plan artifacts are not truncated before review.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.10.35...v0.10.36

## [v0.10.35] - 2026-08-24

### Fixed

- Drop the stale 50ms focus-race timer in clarification cards (the race no longer exists); focus relies on `call_after_refresh` alone.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.10.34...v0.10.35

## [v0.10.34] - 2026-08-24

### Added

- Plan-mode review splits into three actions: Approve (enqueue the follow-on exec goal), Reject (end the goal), and Refine (iterate on the plan); untagged free-text answers default to Refine.

### Fixed

- Rejecting a plan ends the goal outright with no synthesis and no user-facing output.

### Changed

- Align the `soothe-sdk` floor to `>=1.0.12` across all packages.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.10.33...v0.10.34

## [v0.10.33] - 2026-08-24

### Added

- Veritas retries transient infrastructure failures with exponential backoff; resolved Q&A appends to `clarification_history` so subsequent answers see prior Q&A (new `VeritasConfig` retry fields).

### Fixed

- Replace the rigid path-existence grounding guard with an async LLM critic that judges whether proposal claims are supported by gathered evidence (the old guard spuriously rejected valid proposals).
- Break read-only evidence-gathering loops: a convergence-escalation addendum forces a decompose-or-execute decision, and a read-only-streak circuit breaker stops unbounded gather phases.

### Changed

- Restructure `soothe-cli` into one-way-dependency subpackages (slim `tui/`, new `settings/`/`display/`/`commands/`).

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.10.31...v0.10.33

## [v0.10.32] - 2026-08-23

### Fixed

- Make the decompose evidence-gathering counter survive LangGraph `copy_context()` snapshots (previously the gate always saw 0 and rejected every `decompose_task`).

## [v0.10.31] - 2026-08-23

### Changed

- `SIMPLE` tasks use an LLM decision at ROOT_EVAL to determine whether a coverage Eval is warranted, replacing the deterministic skip; fail-safe requires Eval when the model is unavailable.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.10.30...v0.10.31

## [v0.10.30] - 2026-08-22

### Added

- First-class plan-mode review station in the StrangeLoop graph (`ask`/`plan` prompt addenda); approving a plan enqueues the follow-on exec goal.

### Fixed

- Plan cards never show empty placeholder sections; blank revision-comments accepted; `awaiting_clarification` re-parks idempotently; chitchat goal finalization persists to disk.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.10.29...v0.10.30

## [v0.10.29] - 2026-08-21

### Fixed

- Fresh chitchat goals finalize via the fast-path instead of staying stuck in `running`; clipboard over SSH/tmux reports a useful error instead of a traceback.

### Changed

- Centralize the chitchat fast-path bypass decision in `enter_loop`; routing trusts it and ENDs unconditionally.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.10.28...v0.10.29

## [v0.10.28] - 2026-08-21

### Changed

- Require `soothe-nano>=1.2.7`: a leaked callback manager in structured-output invokes no longer crashes intake classification.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.10.27...v0.10.28

## [v0.10.27] - 2026-08-21

### Fixed

- Simple tasks skip the coverage Eval gate and finalize directly, matching the trivial-task path.

### Changed

- Drop the `medium` task-complexity tier (routing collapses to minimal/simple/complex); rename the `trivial` intake label to `minimal`; require `soothe-sdk>=1.0.10`.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.10.26...v0.10.27

## [v0.10.26] - 2026-08-21

### Changed

- The in-graph `intent_classify` node is the sole intake classification call site (pre-graph social gate removed) and projects the full ledger, so follow-up goals see prior-goal context.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.10.25...v0.10.26

## [v0.10.25] - 2026-08-21

### Fixed

- Trivial intake tasks skip the coverage Eval phase and finalize directly; prior goal-completion projection is bounded with head+tail truncation so conclusions survive.

### Changed

- Only `CHITCHAT`/`None` intake labels upgrade to `COMPLEX` on interrupt-resume keywords; `prior_goal_tail`/`cross_goal_completion_tail` default to unlimited.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.10.24...v0.10.25

## [v0.10.24] - 2026-08-20

### Added

- TUI plain-text command aliases (`exit`/`quit`/`clear`).

### Fixed

- Intake social replies kept for `continue`/`retry` when there is no checkpoint work to resume; goal-completion reports render reliably.

### Changed

- Require `soothe-sdk>=1.0.9`; split the StrangeLoop engine into `execute` and `completion` sub-packages.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.10.23...v0.10.24

## [v0.10.23] - 2026-08-20

### Fixed

- LangGraph node-level callback handlers no longer leak into nano structured-output invokes.

### Changed

- Require `soothe-nano>=1.2.5` (unified traced invocation); unify the StrangeLoop intake classifier into a single pass; consolidate host prompts into `soothe.prompts`; scope the `/resume` picker to the current workspace.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.10.22...v0.10.23

## [v0.10.22] - 2026-08-19

### Changed

- Recursive step decomposition is always-on for step THREADS; the legacy plan-generation spine (planner, `PromptBuilder`, ledger projectors) is removed.
- Autopilot gains goal GC and stale-runtime reconciliation: a watchdog cancels orphaned goals, releases stranded workspace reservations and worker slots, and re-queues stranded goals.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.10.21...v0.10.22

## [v0.10.21] - 2026-08-19

### Fixed

- Clarification relay hardening: hard-defers park via the Context Engine and are resumable; orphaned interrupt-resumes fail closed instead of spinning; empty questions capture as failures.

### Changed

- Migrate `soothe-sdk` from an independent PyPI repository into the monorepo as `packages/soothe-sdk` (independent 1.x version line).

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.10.20...v0.10.21

## [v0.10.20] - 2026-08-18

### Changed

- StrangeLoop v2 graph topology overhaul: `LoopNode` lifecycle, typed `RouteDecision`, 14→12 nodes and 11→8 routers.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.10.19...v0.10.20

## [v0.10.19] - 2026-08-18

### Fixed

- Force-kill stuck workers on goal cancel: `force_kill` added to the runner protocol and mirrored across pool, thread, and ray runners.

### Changed

- Prod daemon state moves to a single `~/.soothe-prod` bind mount as the full `SOOTHE_HOME` workdir, isolating prod from dev.

### Removed

- Remove the AsyncAPI drift-detection pipeline and the obsolete manual-branch `docker.yml` workflow.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.10.18...v0.10.19

## [v0.10.18] - 2026-08-17

### Fixed

- First versioned migration adds the `checkpoint_index` column to deployed `agentloop_checkpoints` tables.

### Changed

- Bump `soothe-nano` floor to 1.2.3; ship `fd-find` and `git` alongside `ripgrep` in the runtime Docker image.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.10.17...v0.10.18

## [v0.10.17] - 2026-08-17

### Fixed

- Add a `deploy-autopilot` job to the release workflow so `soothe-autopilot` publishes to PyPI alongside the other packages.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.10.16...v0.10.17

## [v0.10.16] - 2026-08-17

### Fixed

- Stop the host `cron` check from erroring when `soothe-daemon` is absent in an isolated core venv.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.10.15...v0.10.16

## [v0.10.15] - 2026-08-17

### Fixed

- Stop the host `autopilot` check from erroring when `soothe-autopilot` is absent and autopilot is disabled.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.10.14...v0.10.15

## [v0.10.14] - 2026-08-17

### Added

- Autopilot orchestration extracted into the standalone `soothe-autopilot` package; project goal-DAG pairs seeded into the Context Engine ledger as a real multi-turn transcript.

### Changed

- Migrate to `soothe-nano` 1.2.x unified `soothe_nano.llm` (fixes dropped `tools=` on OpenAI-compatible endpoints like DashScope); daemon startup requires a live PID file and an accepting WS port.

### Removed

- Remove the dead dreaming-distillation stub and the obsolete `.platonic.yml`.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.10.13...v0.10.14

## [v0.10.13] - 2026-08-15

### Fixed

- Shared PostgreSQL pool reopen race: `reset_pool` no longer deadlocks re-entering the non-reentrant lock.

### Changed

- Notify severity drift-awareness, TTL-based dedup, and configurable rate limits; builtin job registry seeded idempotently on daemon startup (`enable_builtin_jobs`).

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.10.12...v0.10.13

## [v0.10.9] - 2026-08-13

### Fixed

- Retry transient SQLite checkpointer errors (WAL contention, file-lock races) with exponential backoff, mirroring the PostgreSQL path.

### Changed

- Default `final_response` to `always_synthesize` so a final CoreAgent report is always produced on goal completion; upgrade `soothe-nano` to 1.1.16 (adds a vLLM provider).

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.10.8...v0.10.9

## [v0.10.8] - 2026-08-12

### Fixed

- Stop goal cancel from orphaning in-flight `run_command` shells — both foreground and background process groups are reaped (SIGTERM → grace → SIGKILL).

### Changed

- GitHub Pages CHANGELOG generated from the repository root via `scripts/sync_wiki_changelog.sh` (no more hand-maintained wiki copy).

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.10.7...v0.10.8

## [v0.10.7] - 2026-08-12

### Fixed

- TUI dynamic themes no longer crash the synthesis card; the Autopilot job-maturity assessor gets full contract context instead of truncated fragments; clipboard starts with the native OS backend.

### Changed

- Centralize truncation budgets into a single Character-Cap Registry in `soothe/config/constants.py`.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.10.6...v0.10.7

## [v0.10.6] - 2026-08-12

### Changed

- Upgrade `soothe-nano` 1.1.11 → 1.1.12; add `hide_thinking_tokens` config for thinking-token stripping.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.10.5...v0.10.6

## [v0.10.5] - 2026-08-11

### Fixed

- Runner shutdown unwinds dying `astream()` runs cooperatively instead of leaking "unexpected cancellation" errors; workspace-local skills resolve before the first `loop_input`; queued goals show no running timer.

### Added

- Resumable interrupted-goal cursor for cancel-then-retry: a mid-Execute cancel marks the goal `interrupted` and persists the iteration cursor, so retry resumes in place.
- Autoresearch loop rail with native exec and 15 prompt fragments.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.10.4...v0.10.5

## [v0.10.4] - 2026-08-10

### Fixed

- WebSocket 1009 crashes on large autopilot RPC replies (10 MiB frames both sides); the TUI no longer hangs on a stale "live" loop probe after a turn completes.

### Added

- Autopilot streaming slice DAG spawn and host worktree lifecycle; Veritas auto-clarify for rail `pause_for_user`; LLM-based rail auto-pick; report-commit judgment with bounded DAG ops.

### Changed

- Consume `soothe-sdk` from PyPI; develop-safe default rate-limit and concurrency caps.

### Removed

- Drop `max_parallel_goals` loop-concurrency keys (dead after single-goal StrangeLoop workers).

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.10.2...v0.10.4

## [v0.10.2] - 2026-08-07

### Changed

- Release fix versions for all clients: Python 1.0.12, TypeScript 0.5.8, Go 0.4.14, Rust 0.3.7; raise the `soothe-client-python` floor to `>=1.0.12`.

## [v0.10.1] - 2026-08-07

### Added

- Rail Exec system with YAML verb bodies; multi-channel job lifecycle notify push (email, WebSocket, webhook); job descriptions persisted as `data/jobs/{id}/GOAL.md`.

### Fixed

- Freeze elapsed time for terminal jobs/goals/loops to avoid live drift.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.10.0...v0.10.1

## [v0.10.0] - 2026-08-06

### Added

- Autopilot live `top` dashboard with htop-style stats and interactive keymaps.
- Greenfield rails with LLM-determined fanout width, consensus pass, and thrash detection; Autopilot job maturity assessment and deadlocked failed-goal recovery.
- Migrate the web search/crawl backend from wizsearch to tarzi (`soothe-nano>=1.1.4`).

### Changed

- Share `max_iterations` between StrangeLoop and Autopilot instead of a duplicate budget; remove the soothe-desktop submodule.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.9.16...v0.10.0

## [v0.9.16] - 2026-08-05

### Added

- `soothe autopilot top` interactive keymaps; consensus evidence grounding and DAG health guardrails; tool-aware dispatch timeout and resume from successful checkpoint; TUI sticky Plan composer mode (Shift+Tab).

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.9.15...v0.9.16

## [v0.9.15] - 2026-08-03

### Changed

- Route simple fresh-loop tasks through the trivial pseudo-plan path, bypassing the plan_assess/plan_generate cycle; unify continuation intake at `route_after_preprocess`.

### Added

- TUI highlights the leading slash-command token in the live chat input and submitted cards.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.9.14...v0.9.15

## [v0.9.14] - 2026-08-03

### Added

- Vision context in StrangeLoop execute-step prompts, so image-bearing turns keep their attachments through to execution.
- TUI paste: clipboard images paste as `[image N]` attachments.

### Changed

- Bump `soothe-nano` floor to `>=1.1.1`; unify plan gap analysis and assess into a single `evaluate` subgraph; adaptive plan-phase cost budgets.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.9.13...v0.9.14

## [v0.9.12] - 2026-07-31

### Fixed

- Plan approve / clarification resume no longer silently no-ops when the shared checkpointer advanced past a parked interrupt; card broadcasts stamp `turn_id` so the CLI no longer drops mid-turn frames.

### Added

- CLI `--plan-panel` / `--no-plan-panel` flag for the in-flow plan panel on TUI launch.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.9.11...v0.9.12

## [v0.9.11] - 2026-07-31

### Fixed

- Intake Pass 2 structured output resolves in one shot (`soothe-nano>=1.0.13`), eliminating flaky classification and extra latency; goal-completion reports stay scoped to the goal that actually finished.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.9.10...v0.9.11

## [v0.9.10] - 2026-07-30

### Fixed

- CLI reconnect retry no longer resends an empty `loop_input` for slash-skill turns after a mid-turn WebSocket drop; require `tarzi>=0.1.11` so blocking web search releases the GIL (previously froze the daemon event loop during research fan-out).

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.9.9...v0.9.10

## [v0.9.9] - 2026-07-30

### Fixed

- SQLite loop flush coordinator no longer binds its `asyncio.Event` to the first worker loop — "bound to a different event loop" hangs are fixed; caller work is marshalled onto the bound main loop.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.9.8...v0.9.9

## [v0.9.8] - 2026-07-30

### Fixed

- Internal `asyncio.CancelledError` no longer interrupts a running loop (workers retry once and emit an error terminal); interrupted loops set metadata `status=idle` so resume is not stuck on `running`.

### Changed

- Require `soothe-client-python>=1.0.8` (shared stream-end cancel-reason helpers).

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.9.7...v0.9.8

## [v0.9.7] - 2026-07-29

### Added

- Planner plan artifact with human review gate (draft preview, action buttons); server-owned display card ledger; loop resume gate; Mermaid diagram rendering in goal-completion reports.

### Changed

- Planner reframed as a solution report instead of an investigation roadmap; StrangeLoop prefers single CoreAgent execute over trivial plan steps.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.9.6...v0.9.7

## [v0.9.6] - 2026-07-25

### Added

- Progressive `soothed doctor` (tool deps, gated persistence/providers/observability, `--deep` / `--live-llm`); `soothed setup` config scaffolding.

### Changed

- Unify SQLite under a process-scoped runtime; rename CodingCoreAgent → SootheNanoAgent.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.9.5...v0.9.6

## [v0.9.5] - 2026-07-23

### Added

- `soothe_daemon.admin_rpc` for one-shot `soothed` admin RPCs without the Python client package.

### Changed

- Simplify `soothe-daemon` first-party deps (declare `soothe` + `soothe-sdk` only); package-boundary docs and gates enforced.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.9.4...v0.9.5

## [v0.9.4] - 2026-07-23

### Added

- CI gates for nano duplicate symbols and first-party pin alignment.

### Changed

- Package-boundary excision: remove host/daemon-only concepts that leaked into `soothe-nano`; align `soothe-daemon` pins with `soothe`.

### Fixed

- Docker image install of `soothe` + `soothe-daemon` no longer fails on disjoint dependency ranges.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.9.2...v0.9.4

## [v0.9.2] - 2026-07-22

### Changed

- Bump `soothe-nano` pin to `>=1.0.0,<2.0.0` and `soothe-sdk` pin to `>=1.0.5,<2.0.0`.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.9.0...v0.9.2

## [v0.9.0] - 2026-07-20

### Added

- Coding CoreAgent lives in standalone `soothe-nano` (batteries-included deepagents stack); the host composes StrangeLoop, Autopilot, and daemon around it. Config splits into `nano.yml` (nano-owned) and `soothe.yml` (host-owned).

### Changed

- Shared protocols, identity errors, and Langfuse helpers move to `soothe-sdk`; default `save_reports` to `false` for research subagents.

### Removed

- In-tree Coding CoreAgent / nano module ownership from the host package.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.8.5...v0.9.0

## [v0.8.5] - 2026-07-19

### Added

- Unified PostgreSQL backend for the display card ledger, cron, and identity when `persistence.default_backend: postgresql`.

### Changed

- Mixed durability overrides raise; SQLite WAL housekeeping skipped in Postgres mode; default recursion limit 99 → 200.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.8.4...v0.8.5

## [v0.8.4] - 2026-07-19

### Changed

- Rename the daemon intent-hint service (`direct_llm_turn` → `intent_hint_turn`) and reject legacy `intent_hint` values.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.8.3...v0.8.4

## [soothe-sdk 1.0.1] - 2026-07-19

### Removed

- Legacy loop assistant phase `direct_model` from `LOOP_ASSISTANT_OUTPUT_PHASES`.

## [v0.8.3] - 2026-07-18

### Fixed

- Daemon port isolation so integration tests never bind the production WebSocket port; agent shell kill guards that refuse daemon, self, and production-port PIDs.

### Changed

- Require `soothe-sdk>=1.0.0,<2.0.0` across core packages.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.8.2...v0.8.3

## [soothe-sdk 1.0.0] - 2026-07-17

### Removed

- `soothe_sdk.client.*` and `soothe_sdk.langchain_wire` compatibility shims; root-package re-exports; short plugin type aliases.

### Changed

- First stable major: import from subpackages only; dependent packages require `soothe-sdk>=1.0.0,<2.0.0`.

## [v0.8.2] - 2026-07-17

### Added

- Protocol-1 `autopilot_*` request RPCs for envelope-only daemons; autopilot cascade goal cancel and `cancel --all`; loop stream `turn_id` / monotonic `seq` boundaries.

### Changed

- Thin CLI daemon I/O onto `soothe_client` (`DaemonSession`); require `soothe-client-python>=0.10.0`.

[Compare with previous version]: https://github.com/mirasoth/soothe/compare/v0.8.1...v0.8.2

## [v0.7.16] - 2026-07-13

### Added

- Skillify embedding resilience with automatic retry and fallback; cancelled goal persistence for audit and resumption.

### Fixed

- Token tracking in daemon/TUI streams; streaming log capture.

## [v0.7.15] - 2026-07-12

### Added

- Configurable model roles for planner, monitor, and consensus paths; log retention and streaming stdout caps for execution tools.

### Changed

- Subagent models resolve from explicit `provider:model` config, taking precedence over `model_role`; removed deepagents execute tool in favor of host execution tools.

### Fixed

- Goal completion display showing planning text instead of deliverables.

## [v0.7.14] - 2026-07-12

### Added

- Cancel/queued-goal guards; token usage tracking in daemon stream and TUI.

### Changed

- Dropped Claude core agent + fastembed.

### Fixed

- Release-docker validation failures on push to main; CLI version resolution on editable installs.

## [v0.7.13] - 2026-07-11

### Added

- Declarative tool-call/step-count limits replacing content heuristics; opt-in MCP builtins with progressive tool loading.

### Changed

- Tool-heavy goals synthesize instead of replaying a truncated execute monologue; response language detected in Pass 1 with explicit prose directives.

## [v0.7.12] - 2026-07-11

### Added

- MCP progressive tool loading with a search-promote-bind runtime.

### Fixed

- TUI chat input focus issues.

## [v0.7.11] - 2026-07-10

### Changed

- Centralized daemon metadata merge for checkpoint writes; consolidated workspace mount resolution.

### Fixed

- Force-kill admission release; loop workspace mount metadata preserved after `/clear` and checkpoint save.

## [v0.7.10] - 2026-07-09

### Fixed

- Subagent wire progress forwarded to TUI with a unified builtin activity protocol; `LoopPersistenceWriter` cross-event-loop failures; filesystem tools resolving against the daemon temp workspace.

## [v0.7.8] - 2026-07-08

### Added

- Ctrl+T plan tree view; execute AI ledger cap (64K) for long-running operations.

## [v0.7.7] - 2026-07-07

### Added

- Plan Gap Analysis framework; assess-only projection mode; built-in `deep_research` and `academic_research` subagents.

### Changed

- Enhanced goal completion synthesis with GFM, bullets, and Mermaid diagrams; file-change previews before apply phase.

## [v0.7.6] - 2026-07-06

### Added

- Goal completion synthesis with GFM format, bullet points, and Mermaid diagrams; file-change previews in the execute workflow.

## [v0.7.5] - 2026-07-06

### Added

- Idempotent database bootstrap; high-performance persistence layer with batch writes; multi-goal ledger scaling for parallel operations.

## [v0.7.4] - 2026-07-06

### Added

- Edit coalescing for batched file modifications; log retention configuration; hot-reload config support.

### Fixed

- File change tracking and preview generation.

## [v0.7.3] - 2026-07-05

### Added

- Skill auto-invoke improvements for seamless tool discovery; `invoke_tools` method for explicit tool execution.

## [v0.7.2] - 2026-07-03

### Added

- Skill runtime discovery with dynamic loading at runtime.

## [v0.7.1] - 2026-07-01

### Added

- Performance isolation and memory optimization for concurrent goals.

## [v0.7.0] - 2026-06-30

### Added

- Post-paint initialization gating for smoother startup; enhanced agent lifecycle management.

## [v0.6.17] - 2026-06-28

### Added

- Same-file edit concurrency handling; `EditCoalescingMiddleware` for batched modifications; 24-hour subagent timeout for long-running tasks.

### Changed

- Improved concurrent edit safety.
