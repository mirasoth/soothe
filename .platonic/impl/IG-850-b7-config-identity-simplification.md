# IG-850: B7 config/identity/logging behavior-invariant simplification batch

> Implementation guide for the B7 review batch (A-series simplifications only,
> no P0 fidelity defect). Line references verified against HEAD `800689e69`.
>
> **Crate/Module**: `packages/soothe/src/soothe/{config,identity,logging}` +
> `tests/unit/{config,core/security,logging}`.
> **Rules**: development-process.md rules 1/4/5/6/19/20; code-style.md rules
> 9/17/18; package-boundaries.md rules 7b/16.
> **Language**: Python 3.11+ (no new dependencies)
> **Status**: Implemented

---

## 1. Problem

B7 measures 14,727 lines in 56 files. The invariant-first lens found no
observable drift: every duplication in scope was still byte-equivalent to its
peer. That makes B7 a pure simplification batch — the bar is "behavior
invariant" with zero tolerance for benign differences, so each extraction is
nailed on the shape it must preserve.

## 2. Behavior-invariant simplifications (A-series)

1. `_IDENTITY_SCHEMA_STATEMENTS` in `identity/db.py` is the ordered tuple of
   10 schema statements. PostgreSQL's `open_identity_connection` and SQLite's
   `_apply_identity_schema` both iterate it; the old `_IDENTITY_SCHEMA_PG`
   string split on `;` and the 10 inlined `conn.execute` calls are deleted.
   The nail asserts both backends execute the same 10 normalized statements and
   that `commit` is last.
2. `identity/tokens.py`: `_claims_to_payload` / `_payload_to_claims` own the
   JWT claim shape, and `_issue` owns `datetime.now(UTC)`, `uuid.uuid4()`,
   lifetime arithmetic and signing. `generate_access_token` passes
   `timedelta(hours=...)`, `generate_refresh_token` `timedelta(days=...)`;
   `validate_token` uses `_payload_to_claims`. Nails pin payload key order,
   values, round-trip and exactly one clock read / one uuid per issue.
3. `config/settings.py`: `_resolved_postgres_base_dsn()` and
   `_postgres_dsn_for_database()` own the `${VAR}` resolution and database-key
   lookup shared by `resolve_postgres_dsn_for_database` and
   `resolve_persistence_postgres_dsn`. `_duplicate_names` owns the duplicate
   detection shared by the router-profile and MCP-server validators.
4. `config/reload.py`: `on_created = on_modified` in the watchdog handler; the
   duplicated creation-event body is deleted. A nail checks both handlers
   forward watched files and ignore directories / unwatched paths.
5. `logging/global_history.py`: `_read_entries(read_error_log)` owns JSONL
   parsing for `get_recent` and `get_entries`; the reader-specific debug
   message is a parameter so the startup loader's near-copy stays untouched.
6. `config/env_contract.py`: `apply_env_contract` accepts precomputed
   `contract_providers` (keyword-only, optional), so `SootheConfig` derives
   the `SOOTHE_PROVIDER_*` entries once for both the explicit-provider flag
   and the gap-fill pass. The public positional signature is unchanged.

## 3. Cleanse outcome

Operator-approved full cleanse (deletion/consolidation only). Removed:
`_IDENTITY_SCHEMA_PG`, 10 duplicated SQLite `conn.execute` calls, two
duplicated payload/claim dicts, two duplicated DSN-resolution bodies, two
duplicated duplicate-name comprehensions, the duplicated `on_created` body,
one duplicated JSONL reader, and the redundant second env read in
`_apply_env_contract`. `vulture` at ≥90% reports no dead code in the touched
modules. Retained with evidence: `soothe/ux/types.py`'s
`ESSENTIAL_EVENT_TYPES` has no Python consumer in the monorepo but is the
host-axis twin of `soothe_client/ux/types.py` (referenced by
`client/go/events.go`) and is re-exported from `soothe/ux/__init__.py`;
deleting a public, cross-axis contract copy is a hard break, so it stays a
decision item rather than a cleanse action.

## 4. Nail-first order and verification

1. Nails for schema parity, claims/payload shape, DSN composition, watcher
   events, JSONL reads and env-contract provider declaration were added before
   the extractions; the untouched-source baseline was `258 passed`.
2. Directed `tests/unit/{config,persistence,logging,wire,core/security,middleware}`:
   560 passed, 6 skipped (baseline 545 passed, 6 skipped; +15 nails).
3. `ruff format` / `ruff check` on touched files, then
   `./scripts/verify_finally.sh --force` full green before pathspec commits.

## 5. Decision items deferred to this doc

- Diverged persistence coordinators (`persistence/loop_writer.py` vs
  `persistence/sqlite_loop_flush.py`): a merge selects one commit ordering.
- `_typesafe_provider_from_env` vs `provider_entries_from_env` disagree on
  blank values; unifying changes which env declarations are accepted.
- `ux/types.py` dead exported API: public contract twin, hard break (§3).
- Diagnose category contract: the two axes name categories differently;
  aligning changes wire-visible strings.

## 6. Risk gradient

Every item is a local extraction whose call order, payload shape, statement
order and error text are preserved verbatim; nails pin the shapes most likely
to drift. No persistence schema, wire contract, or package boundary changes.
