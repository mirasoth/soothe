# IG-847: B4 daemon fidelity fixes and simplification batch

> Implementation guide for the B4 review batch (P0 decision items + P1/P2
> simplification). Line references verified against HEAD `5a1d3b979`.
>
> **Crate/Module**: `packages/soothe-daemon` (`channels/*`, `protocol/*`,
> `server/*`, `runner/*`, `runtime/*`, `cron/*`, `health/*`) + tests.
> **Rules**: development-process.md rules 1/4/5/6/20; code-style.md rules
> 9/17/18; package-boundaries.md rule 7b; persistence-and-loops.md rule 15.
> **Language**: Python 3.11+ (no new dependencies)
> **Status**: Implemented

---

## 1. Problem

The B4 scope measures 40,523 lines in 74 files, with 18 functions over 150
lines. Two distinct classes of work share the same root cause: **parallel paths
that were copied and then diverged**. Where the divergence changes observable
behavior it is a fidelity defect (P0); where the copies are still identical it
is a simplification opportunity (P1/P2). The invariant-first rule separates
them: only P1/P2 claim behavior invariance, P0 fixes are decision items.

## 2. Fidelity defects (P0)

### 2.1 Process-pool worker slot notifications

`runner/pool_runner.py:1734-1742` and `:1801-1808` pop a dead worker without
calling `_notify_worker_slot_available()`; `runner/thread_runner.py:1332` and
`:1362` do. `cond.wait()` in `submit` (`:1574`, `:1593`) and
`await_loop_dispatchable` (`:1849`) has no timeout, so after a ready-timeout
recovery (`:1488`) or `force_kill_worker` (`:1827`) a waiter can hang forever.
Fix: notify in both cleanup branches.

### 2.2 Pool/thread shutdown terminal frames

`runner/thread_runner.py:1436-1452` sets `cancel_event` on in-flight workers
before the sentinel so a dying run is reported as a cooperative cancel;
`runner/pool_runner.py:1902-1906` does not. Fix: mirror the loop in the process
pool shutdown before sending sentinels.

### 2.3 Broadcast budget guard

`runtime/loop_broadcast_budget.py:34-39` creates/caches per-loop semaphores
under `_guard`, while `drop_loop` (`:54-58`) pops outside the lock. A GC purge
concurrent with a broadcast can create a second semaphore and double the
effective per-loop limit. Fix: make `drop_loop` async and take `_guard`, then
update the caller (`runtime/loop_gc.py:27-29`) and tests.

### 2.4 Cron Postgres close vs in-flight writes

`cron/store_postgres.py:461-468` nulls `_pool` and closes it without holding
`_writer_lock` (all writes take it: `:90`, `:211`, `:241`, `:310`, `:360`,
`:417`). `cron/service.py:302` closes during stop while
`handle_goal_completion` callbacks may still write. Fix: hold `_writer_lock` in
`close()`.

### 2.5 Rail-scoped goal workspace resolution

`protocol/router.py:2922-3034` claims "same logic as _handle_loop_new,
simplified" but omits the scheme rejection (`:1981-1991`),
`workspace_sync_source` rejection (`:1971-1980`), `host_root` mapping
(`:2013-2032`), and user/workspace isolation (`:2040-2049`); it also swallows
`(ValueError, OSError)` silently (`:2960-2961`). Fix: extract one pure
resolution core used by both paths so the rail path gets identical validation
and isolation, preserving each path's response envelope.

### 2.6 Stale-loop timestamp parsing

`runtime/auto_resume.py:40-50` and `health/checks/loop_stall_check.py:40-51`
share an identical `_parse_updated_at`; `server/core.py:1289-1295` hand-writes
`datetime.fromisoformat(raw.replace("Z", "+00:00"))` without stripping. A
whitespace-padded `updated_at` makes the reconciler skip a stale demotion while
the stall check reports a stall. Fix: import the shared parser in the
reconciler and re-export it from the health check (its tests import that name).

### 2.7 Channel-plate divergences

- `channels/whatsapp.py:327` wraps dedup in `if message_id:` although
  `wecom.py:263-265` and `weixin.py:639-641` mint a fallback id. Fix: mint the
  same shape of fallback when the bridge omits the id.
- `channels/whatsapp.py:243-245` sleeps 5s only inside `except`, so a normal
  websocket close busy-reconnects; `dingtalk.py:289-291` and `qq.py:198-200`
  sleep outside. Fix: move the sleep out of the exception handler.
- `channels/slack.py:111` emits `"streaming": True`, silently dropped by the
  `hasattr` filter in `slack.py:64-73`. Fix: remove the dead key and add a
  config/default-consistency nail.
- `channels/registry.py:26` does not skip `platform_helpers`, so
  `discover_all()` (`:131-144`) logs "No Channel subclass found". Fix: extend
  the skip tuple; assert it in the registry test.

## 3. Behavior-invariant simplifications (P1)

1. Static dispatch tables rebuilt per request: `channels/acp.py:1855-1884`
   (29 bound methods) and `server/commands.py:60-75` (14). Use module-level
   name tables + `getattr(self, name)` at dispatch time.
2. `_loop_has_active_runner` copy in `health/checks/loop_stall_check.py:77-96`:
   re-export the shared `runtime/auto_resume.py:230-243` definition.
3. Error-code literals in `channels/acp.py:788-789`, `:1893`, `:1727`, `:1787`:
   use `ErrorCode`. Add a coverage nail for `protocol/error_codes.py:82-121`'s
   `_SEVERITY` so `severity_of` can never silently default a new code.
4. Five removed-job RPC stubs (`protocol/router.py:3036-3210`): table-drive the
   identical guards and rejection, keeping each message verbatim.
5. `channels/acp.py:2329-2349` / `:2489-2509`: extract the identical 21-line
   teardown.
6. `channels/acp.py:2802-2824` / `:2826-2848`: extract `_mark_suggestion`,
   keeping log/error strings.
7. Dedup capacity `1000` in five adapters: one constant in
   `channels/platform_helpers.py`, referenced by each.
8. `health/checker.py` ERROR-category constructor (4 sites) and
   `server/commands.py` profiler-disabled recipe (6 sites): local helpers.

## 4. Nail-first refactors (P2)

- `channels/platform_helpers.py:149-193` is an orphan (only `__all__` cites
  it); `telegram.py:54-84` and `signal.py:53-70` carry copies, and
  `telegram.py:87-116` / `signal.py:73-102` are a 1.000-similarity table
  renderer pair. Add stripper/table nails first, then route both platforms to
  the shared helpers with the stripper as a parameter.
- `channels/acp.py`: extract `_custom_data(frame)` for the four
  `mode == "custom" and isinstance(data, dict)` guards (`:3346`, `:3536`,
  `:3626`, `:3728`), preserving `_consume_loop_events` (`:3054-3080`) order.
- `health/checker.py`: extract `_category_owner(name)` from the three category
  ownership predicates, preserving selected-category order.

## 5. Verification

Targeted daemon suites per cluster, then `./scripts/verify_finally.sh` before
each pathspec commit. P0 items add reproduction nails; P2 items add
characterization nails before the refactor. No wire-contract, config-sync, or
cross-package boundary changes.
