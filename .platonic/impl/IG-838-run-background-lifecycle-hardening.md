# IG-838 — `run_background` lifecycle hardening (no TUI changes)

## Problem

The 2026-12-12 review of the `run_background` long-running tool lifecycle found
seven gaps (P1–P7) in the workspace-scoped drain that kills spawned shell
process groups at goal cancel:

1. The ownership sidecar contract is soft: a sidecar with omitted `pgid` or
   `start_time` passes, and an OS start-time token that cannot be resolved
   (`process_start_token(pid) is None`) is treated as a match. An
   `ImportError` compat shim for nano versions predating sidecars is dead
   legacy under the `>=2.1.14` nano floor.
2. `_reap_tracked_shell_pids` sends SIGTERM, waits a blocking grace window,
   then SIGKILL for each marker in turn; N processes cost up to
   `N × grace_seconds` on the cancel path. `_protected_process_ids()` (up to
   64 `ps` calls) is computed twice per drain.
3. No cleanup path exists for markers left by finished processes: every
   `drain_goal_runtime` call site is a cancel path, although its docstring
   claims goal-completion safety. Marker GC is missing.
4. The orphan reaper (`process_cleanup.py`) signals a process group with
   `os.killpg` using only a PID/PGID protected set and no sidecar check; the
   daemon kill guard hardcodes the default WebSocket port and its `_installed`
   flag is never read.
5. Reaped counts are discarded at both drain call sites; no aggregate log for
   refused markers or signal failures.
6. Config/docs/tests/changelog do not describe the new GC interval or the
   turn-scoped lifetime contract.
7. Cross-package helpers are private (`_`-prefixed), so the daemon reaper
   cannot reuse the drain's single trust boundary.

## Decisions

### D1 — Turn-scoped lifetime is retained

Background process lifetime stays **turn-scoped**: `drain_goal_runtime` kills
all workspace markers on cancel, and normal completion relies on unlink-only
marker GC. Detach/loop-scoped lifetimes require a nano-side sidecar ownership
field (which goal/turn owns a spawn) and therefore a separate soothe-nano
release. This change does not edit `soothe-nano`, `client/*`, or any TUI file.
The daemon GC is runner-mode-independent (the stale-worker reap gate at
`core.py` is process-pool-specific and does not apply).

### D2 — Single trust boundary, strict sidecar contract

Marker filenames and sidecars are untrusted workspace input. Every kill path
(drain, orphan reaper, daemon kill guard) validates the spawn-time identity
before signaling:

- `marker_owner_valid(marker, pid, pgid)` requires the sidecar schema, a
  matching `pid`, an `int` `pgid` equal to the live pgid, a non-empty `str`
  `start_time`, and `process_start_token(pid)` returning that exact token.
  A `None` token refuses the reap and keeps the marker for inspection.
- `protected_process_ids()` (this process, its group, and the full ancestor
  chain with each group) is computed once per drain and passed to both marker
  passes; the orphan reaper also skips candidates whose pgid is protected.
- Both helpers are public and exported in `__all__`; `process_cleanup.py`
  imports them from `soothe.runner.shell_drain` (allowed by the DAG).
- The `ImportError` shim and the `process_start_token is None` early return
  are removed as dead legacy.

### D3 — Batched drain, bounded cancel latency

`_reap_tracked_shell_pids` runs three phases: validate all markers and send
SIGTERM to each collected `(marker, pid, pgid)`; one shared grace window that
polls only collected PIDs; SIGKILL stragglers and unlink all markers. Worst
case is one grace window per marker pass, not N. "Not delivered → not counted"
semantics are preserved. An aggregate log records refused markers and failed
signals.

### D4 — Unlink-only marker GC

`gc_goal_runtime_markers(workspace)` enumerates `fg-*.session` and `bg-*.log`
markers and unlinks a marker (plus sidecar) only when its PID is dead or its
sidecar is invalid. GC never signals a live process and is idempotent via
`_unlink_marker`'s `missing_ok=True`. It is wired as:

- A `background_process_gc` config block (`enabled`, `interval_seconds`,
  `drain_grace_seconds`) synced across `config/models.py`,
  `config/settings.py`, and `setup/templates/daemon.yml`.
- A `periodic-background-process-gc` tracked task in `group="periodic"`,
  resolving workspaces via `_thread_registry.all_thread_ids()` →
  `get_workspace` plus `_daemon_workspace`.
- A non-interrupted branch in the StrangeLoop `finally`, so markers are GC'd
  when a goal ends normally.

`drain_grace_seconds` is threaded into the daemon cancel drain; the `soothe`
runner cancel path keeps the module default because its config is nano-owned.

### D5 — Guard correctness and observability

`daemon_protected_kill_refusal` accepts a `port` (default
`PRODUCTION_DAEMON_WS_PORT`); `ensure_daemon_kill_guards_installed` accepts an
optional port, registers a `lambda` so nano's single-arg hook contract holds,
and becomes idempotent via `_installed`. `core.py` passes the configured
WebSocket port. The orphan reaper requires a valid sidecar for background-path
candidates, skips protected pgids, and escalates SIGTERM → short grace →
SIGKILL (the caller already uses `asyncio.to_thread`). Both drain call sites
log the reaped count.

## Changes

- `packages/soothe/src/soothe/runner/shell_drain.py`: strict sidecar, public
  helpers, batched drain, `gc_goal_runtime_markers`, expanded `__all__`.
- `packages/soothe/src/soothe/security/daemon_kill_guards.py`: port parameter,
  idempotent install, port in refusal message.
- `packages/soothe-daemon/src/soothe_daemon/persistence/process_cleanup.py`:
  sidecar + protected-set checks, SIGKILL escalation.
- `packages/soothe-daemon/src/soothe_daemon/config/{models,settings}.py`,
  `setup/templates/daemon.yml`: `background_process_gc` config block.
- `packages/soothe-daemon/src/soothe_daemon/server/core.py`: periodic GC task,
  handle cleanup, configured guard port.
- `packages/soothe-daemon/src/soothe_daemon/query/engine.py`: configured grace,
  reaped-count log.
- `packages/soothe/src/soothe/runner/_runner_strange_loop.py`: completion-path
  GC, reaped-count log.
- Tests in `packages/soothe/tests/unit/` and
  `packages/soothe-daemon/tests/unit/`: strict-sidecar fixture, omitted-field
  refusal, `None` token refusal, single shared grace window, GC, reaper
  guard/escalation, kill-guard port/idempotency.
- `docs/wiki/capabilities/tools.md`,
  `docs/wiki/configuration-guide/yaml-reference.md`, `CHANGELOG.md`.

## Risks & assumptions

- **Strict sidecar contract is a deliberate tightening**: markers written by
  nano older than the pinned floor, or hand-crafted ones, are refused and
  retained for inspection. Test fixtures model a valid sidecar instead of
  weakening assertions.
- **GC workspace enumeration is daemon-local**: on a shared filesystem another
  replica's markers may appear; GC is unlink-only, so the blast radius is
  limited to stale markers (see `docs/wiki/deployment/scaling.md`).
- **Double-drain on cancel remains**: the engine and StrangeLoop paths can
  both drain; `_unlink_marker` makes it idempotent and the batched drain plus
  once-computed protected set removes most of the waste.
- **`drain_grace_seconds` applies only to the daemon cancel path**; the
  `soothe` runner path keeps `_DRAIN_GRACE_SECONDS` because its config is
  nano-owned.

## Verification

`./scripts/verify_finally.sh` (lint, format, tests, vulture, import
boundaries). No TUI, `client/*`, or `soothe-nano` files are touched.
