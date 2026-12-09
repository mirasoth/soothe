# IG-834 — Wire registry invariant and follow-on notification cleanup

## Problem

The `loop_follow_on` notification was rejected at the transport boundary because
`PARAMS_REGISTRY` lacked its `(type, method)` key. `validate_message()` does an
exact lookup, so a handler + client + spec can all exist while the message is
still rejected. The same class of defect already occurred once with
`stream_resume`. The existing "completeness" tests are hardcoded lists that
have drifted: `test_schemas.py` lists 37 envelope keys against 46 registry
entries, and `test_router_dispatch.py` lists 33 methods against 41 registered
methods. Neither has a reverse assertion, so adding a handler without a
registry entry stays green.

Derived evidence (current HEAD):

- 49 handler-derived method names (`_METHOD_TO_HANDLER` keys plus
  `MessageRouter._handle_*` attributes).
- 41 methods appear in `PARAMS_REGISTRY`; 46 keys total.
- Every registered method resolves to a handler, but 8 handler-derived names
  have no registry key: `command`, `command_request`, `connection_init`,
  `daemon_info`, `detach`, `loop_subscribe`, `ping`, `pong`.
- Seven are internal names reached via `_METHOD_TO_HANDLER` overrides or the
  control-type `HANDLER_REGISTRY`. `daemon_info` is different: the Python
  client calls `request("daemon_info", {})` and the spec declares
  `daemonInfoRequest`, but no `("request", "daemon_info")` registry key exists.
  That is the same live defect as `loop_follow_on`, currently masked by the
  client's `try/except` around `fetch_daemon_info()`.

Two secondary issues on the same chain:

- `_handle_loop_follow_on()` sends a `response` envelope even though
  `notify()` documents "the daemon does not reply". With `request_id=None`
  this is an uncorrelated `response` frame that becomes a stale control frame
  in `_pending_events` (the Python peel word list does not include `response`).
- `.platonic/specs/asyncapi.yaml` lists four notifications but not
  `loop_follow_on`, so the spec and registry drift in the other direction.

## Design

### 1. Derived bidirectional registry invariant

Replace the hardcoded `ENVELOPE_ENTRIES` / `envelope_methods` completeness
assertions with sets derived from code:

- Expected methods = `_METHOD_TO_HANDLER` keys ∪ `_handle_*` attribute suffixes
  on `MessageRouter`, minus the known internal-only names (control types and
  override handler names).
- Expected keys = `{("request", m) | m in expected methods}` ∪
  `{("notification", m), ("subscribe", m) | m in expected methods}` where the
  corresponding `_handle_*` exists, plus the control keys
  `(t, None) for t in HANDLER_REGISTRY` and `("unsubscribe", None)`.
- Assert both directions: no expected key missing from `PARAMS_REGISTRY`, and
  no registry key outside the expected set. Also assert every registered
  method resolves through `_resolve_handler()` and that
  `validate_message({"proto":"1", "type": t, "method": m, "params": {...}})`
  does not return an "Unknown method" error for each key.

The derivation lives in the test module as a helper; a small explicit
`_INTERNAL_HANDLER_NAMES` set documents why the eight override/control names
are excluded. Because the expected set is derived from `_METHOD_TO_HANDLER`
and `_handle_*`, adding a handler without registering it fails the test.

### 2. Register `daemon_info`

Add `DaemonInfoParams(ParamsBase)` (no required fields) and
`("request", "daemon_info"): DaemonInfoParams` to `PARAMS_REGISTRY`, export it
in `__all__`, and add it to the AsyncAPI receive list (the message definition
already exists). This closes the live boundary rejection.

### 3. Notification reply removal

Drop the `_send_response()` call in `_handle_loop_follow_on()`. The method is
fire-and-forget; the enqueue is the side effect. Keep the existing
`build_error_response` path for malformed payloads (those should still be
visible). Add a test asserting no frame is sent on success and that the
transport boundary (`_handle_client_message`) reaches the handler.

### 4. Wire model tightening

`LoopFollowOnParams.as_mode` becomes `Literal["agent", "plan"] | None` so an
invalid mode is rejected at the transport boundary with `-32602` instead of
silently degrading to `agent` in the handler. The handler keeps its defensive
normalization (defense in depth, no behavior rewrite). Add a validation test
for a bad `as_mode`.

### 5. AsyncAPI sync

Add `loopFollowOnNotification` to the receive message list and define its
message + `loopFollowOnParams` schema (`loop_id`, `follow_on_id`, `action`
enum, `as_mode` enum). Add a lightweight test that parses the spec YAML and
asserts every `notification` registry method has a matching `method: const`
entry, so the spec cannot silently drift again.

### 6. Tests

- `test_schemas.py`: derived completeness (both directions), remove stale
  hardcoded `ENVELOPE_ENTRIES` assertions and the obsolete `>= 30` count test.
- `test_router_dispatch.py`: derive `envelope_methods` from the same helper;
  add notification-no-reply assertion.
- `test_validation_full.py`: `daemon_info` request envelope, bad `as_mode`.
- New `tests/unit/protocol/test_wire_contract_sync.py`: registry ↔ spec
  notification parity and `validate_message` round-trip for every key.
- Boundary test in `tests/unit/protocol/test_server_handlers.py` (or nearest
  equivalent) exercising `_handle_client_message → dispatch → enqueue` for a
  `loop_follow_on` notification.

## Non-goals

- Go/Rust/TypeScript stale-error peel parity: those are submodules, consumed
  as code, not edited here.
- Changing `loop_follow_on` to a `request` method, or adding subscription
  ownership checks in the handler.
- Stripping whitespace on all string fields (separate schema-wide concern).
