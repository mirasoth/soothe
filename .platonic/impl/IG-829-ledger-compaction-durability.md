# IG-829: CE ledger compaction durability and observability

> Implementation guide for eliminating silent data loss in
> `LedgerManager.compact`: today the ledger silently drops its oldest entries
> past `max_entries` (no summary function is wired anywhere, no log line is
> emitted on the default path), and the dropped entries are never persisted.
>
> **Crate/Module**: `soothe/context/ledger.py`, `soothe/context/engine.py`
> **Source**: step-execution chain review (2026-12-08), finding B2
> **Related IGs**: IG-828 (wave ledger integrity), persistence-and-loops.md rule
> 1 (CE is the durable goal-DAG + ledger layer), IG-542 (execute ledger
> projection), IG-809
> **Language**: Python 3.11+ (no new dependencies)
> **Repos**: soothe monorepo, `packages/soothe` only

---

## 1. Overview

### 1.1 Problem

`LedgerManager` (`context/ledger.py:29`) defaults to `max_entries=200` and
compacts in `record_message` (lines 42-43). Three defects:

- **Latent footgun in the dataclass default.** The production
  `ContextEngine` constructs `LedgerManager(max_entries=0)`
  (`engine.py:181` — compaction deliberately disabled, full history kept in
  memory), so the `200` default never fires there. But any **bare**
  `LedgerManager()` construction — tests, plugin code, future callers that
  forget the explicit cap — silently gets a 200-entry ledger that discards
  history past that line. The default contradicts the engine's documented
  "preserve full ledger history" stance.
- **Silent loss when compaction does run.** A repo-wide search shows
  `compact_fn` is **never assigned** by any construction site. `compact()`
  therefore always takes the bare-truncation branch (lines 83-84): oldest
  entries are sliced off with **no log, no summary, no callback**. The
  `compact_fn` failure branch (lines 67-74) also drops entries on exception
  with only a warning — no record of what was dropped.
- **Permanent loss across persistence.** `ContextEngine.persistence_snapshot`
  (`engine.py:1132-1143`) dumps only the current in-memory entries; entries
  already compacted away are gone from `save_ledger`. For a framework whose
  rules state "CE (goal DAG + ledger)" is one of the three durable state
  layers, a bounded, lossy in-memory ledger contradicts the persistence
  contract: long goals lose their `execute_step` / `goal_completion` history
  that Slice A / cross-goal grounding and audit consumers may still need.

### 1.2 Decisions

| Decision | Choice |
|---|---|
| Live cap default | `LedgerManager.max_entries` dataclass default changed **200 → 0 (unbounded)** — the default now matches the engine's "preserve full ledger history" stance instead of contradicting it; compaction runs **only** when a caller explicitly opts into a positive cap, and even then evicted entries survive in the archive |
| Compaction semantics | Compaction stays **in-memory working-set trimming**, not history destruction: dropped entries are persisted before eviction |
| Drop observability | Every eviction logs (level `info` in production paths, `warning` on `compact_fn` failure) with entry count, phase histogram of dropped entries, and first/last dropped `phase` tags |
| Persisted history | `persistence_snapshot` gains the compacted tail: `LedgerManager` keeps an **append-only evicted-archive** list (`_evicted: list[_LedgerEntry]`); snapshot emits archive first, then live entries. `load()` restores the archive plus live entries so ledger revision semantics stay consistent |
| Archive bound | Archive is capped (`max_archived_entries`, default `2000`, config `agent.loop.ledger_max_archived_entries: 0 = unlimited`, matching the codebase-wide zero-means-unlimited convention); entries dropped past a positive archive cap are removed oldest-first with a `warning` log (the only unrecoverable drop). Archiving is active whenever a positive `max_entries` cap exists |
| compact_fn contract | Unchanged: when a `compact_fn` is configured later, its summary replaces evicted entries in the live list, but evicted entries still enter the archive before the callback runs |
| dump_entries | Extended to `dump_entries(include_archive: bool = True)`; per-entry `model_dump` memoization unchanged (archive entries are immutable, memoized once) |
| Consumers | In-memory readers (`get_messages`, `entries`, projection inputs) see **live entries only** — projection and `loop_messages` behavior is byte-identical today |

### 1.3 Constraints

- `LoopState.get_loop_messages` memo is keyed on ledger `revision`; archive
  writes must not bump `revision` (archive append is not a live mutation) so
  memoization stays correct.
- CE serde allowlist in `context/engine.py` already reconstructs entries from
  `(dump, phase, msg_type)` tuples; archive entries use the identical shape —
  no schema change, only more tuples in `save_ledger` payloads.
- Postgres/SQLite backends follow `persistence.default_backend` unchanged
  (rule 10); no backend-specific code.
- No new ledger phase, no change to `LoopHumanMessage`/`LoopAIMessage`.
- Memory bound: archived entries hold the same `_dump_cache` memoization; the
  cap keeps worst-case memory bounded (default ≈ 2000 message dumps).

---

## 2. Implementation Details

### 2.1 `context/ledger.py`

- `LedgerEntry` unchanged. `LedgerManager` gains
  `_evicted: list[_LedgerEntry]` and `max_archived_entries: int = 2000`;
  the `max_entries` dataclass default changes `200` → `0` (unbounded,
  `context/ledger.py:33`). With the default now expressing the
  unbounded-history intent, the explicit `LedgerManager(max_entries=0)` at
  `engine.py:181` becomes redundant: simplify the call site to
  `self._ledger = LedgerManager()` and delete the two-line comment above it
  (the docstring on `max_entries` carries the intent; rule 19).
- `compact()`:
  1. `self._evicted.extend(old_entries)` before any branch; trim archive to
     `max_archived_entries` (drop-oldest, `warning` log — the only
     unrecoverable drop) **only when** the cap is positive and exceeded.
  2. If `compact_fn` is set, run it (existing contract); on exception log at
     `warning` **including how many entries were evicted and their phases**.
  3. On the bare-truncation branch, log at `info`:
     `"ledger compacted: archived=%d phases=%s"`.
- `restore(messages: list[tuple[BaseMessage, str | None]])`: bulk replace used
  by `load()` — clears, appends all pairs to the live list, bumps `revision`
  once, then runs one `compact()` call so overflow routes to the archive in a
  single step (per-entry `record_message` would emit one compaction log per
  restored entry).
- `dump_entries(include_archive: bool = True)` returns archive tuples first,
  then live tuples.
- `clear()` also clears `_evicted` (used by `restore()`).

### 2.2 `context/engine.py`

- `persistence_snapshot` calls `dump_entries()` (archive included) — the
  `save_ledger` payload naturally gains history.
- `load()` builds `(message, phase)` pairs and calls the new
  `LedgerManager.restore()`; entries beyond `max_entries` are routed into
  `_evicted` by the single restore-time compaction, so an in-memory
  `record_message` from a fresh load behaves identically.

### 2.3 Config + wiring

`config/models.py`, loop section, next to the existing ledger-related knobs:

```python
ledger_max_archived_entries: int = Field(
    default=2000,
    ge=0,
    description="Compacted ledger entries retained in persistence snapshots (0 = unlimited)",
)
```

Wired in `sloop/strange_loop.py` at CE construction — the same
post-construction assignment pattern `execute_ai_ledger_max_tokens` uses
(`self._ce.ledger.max_archived_entries = ...`); without this wiring the
field would be dead config. Config sync (rule 2): `config/models.py` plus a
check of `config/develop`, `config/production` and daemon nano templates for
loop-config snapshots; the default makes the change behavior-visible without
YAML edits.

---

## 3. Testing

| Test file | Scope |
|---|---|
| `tests/unit/core/context/test_ledger_compaction_archive.py` (new) | eviction moves entries to archive; live reads unchanged; `revision` not bumped by archive append; bare `LedgerManager()` default `max_entries == 0` (unbounded — no compaction until a positive cap is set); archive cap drop logs; `compact_fn` failure retains archive and logs |
| `tests/unit/core/context/test_ledger_persistence_roundtrip.py` (new) | snapshot includes archive; `load()` restores archive + live with identical `get_messages`/`dump_entries` output; second `save` after restore is lossless |
| `tests/unit/core/loop/engine/execute/test_ce_bound_loop_messages_memoization.py` (update) | `get_loop_messages` memo does not invalidate on archive-only changes |
| `tests/unit/context/test_ledger_manager.py` (update) | existing compaction tests keep passing with archive routing (compact_fn contract unchanged) |
| `tests/unit/core/context/` existing engine tests | `persistence_snapshot` shape backward-compatible (tuple list, same per-entry dict keys) |

---

## 4. Coding Plan

**Total Tasks**: 4  **Estimated Files**: 3 modified + 2 new test files

1. `LedgerManager` archive + eviction logging + `max_entries` default
   200 → 0 + `dump_entries(include_archive)`.
2. `engine.py` snapshot/load archive routing + serde verification.
3. Config field + config sync pass.
4. Tests + `./scripts/verify_finally.sh`, Cleanse → Verify → Fix.

### Verification Checklist

- [ ] Compaction with `compact_fn=None` emits a log line and archives entries
- [ ] `LedgerManager()` default constructs with `max_entries=0` (unbounded); `engine.py:181` call site simplified to `LedgerManager()` with the redundant comment removed
- [ ] Snapshot → load → snapshot round-trip loses no entry within the archive cap
- [ ] In-memory projection inputs (`get_messages`, `entries`) byte-identical to pre-change behavior
- [ ] `./scripts/verify_finally.sh` green; CHANGELOG entry added
