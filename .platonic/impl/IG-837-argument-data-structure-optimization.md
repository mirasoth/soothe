# IG-837 — Argument data-structure optimization (struct → dict → Any)

## Problem

Argument annotations across the monorepo are inconsistent: identifiers are typed
`Any` (`router.py` has ~60 `_handle_*` signatures with `client_id: Any`), internal
multi-field bundles travel as `dict[str, Any]` through four modules before becoming
a dataclass, and weakly-shaped dicts (`ChannelMessage.metadata`, event dicts, two
`Any` params fields) hide their key vocabulary. Meanwhile some `dict` / `Any` uses
are inherent to a boundary and must not be "fixed".

This is the "analyze what could be used" deliverable: fix the meaning of each tier,
record a classification inventory of argument surfaces, and name the exceptions so
conversions do not change wire or persistence contracts.

## Priority

`struct > dict > Any`. Struct first for internal multi-field bundles; dict only
where serialization or a framework channel requires it; `Any` last and justified
with an explicit `# noqa: ANN401` reason.

## Tier definitions (concrete Python constructs)

"Struct" here means the structured types **already present in the codebase** — no
new dependency is introduced:

| Construct | When to use | Existing evidence |
|-----------|-------------|-------------------|
| `@dataclass(frozen=True, slots=True)` | Immutable internal multi-field bundles passed between owned modules; fixed field set, attribute access, no runtime validation needed. Add `to_dict()` / `from_dict()` only at a real serialization boundary. | `sloop/engine/execute/step_wave_types.py:69,129,167`; `cli/tui/app/_types.py:22,37,48`; `display/step_card_reconcile.py:33,47` |
| Pydantic `BaseModel` | Values crossing a validation boundary where coercion/field constraints matter; already the wire-envelope vocabulary. | `soothe/wire/codec.py:434` (`ConnectionInitParams`); `soothe_daemon/protocol/schemas.py:76` (`ParamsBase`) |
| `TypedDict` (`total=False`) | Annotation-only overlay on dicts whose runtime topology must stay a dict (JSON-shaped events, channel state, wire keys). No constructor changes, no runtime cost. | `sloop/orchestrator/stations.py:64` (`LoopGraphState`); `soothe_cli/_cli_context.py:10`; `soothe_cli/loops/sessions.py:15` |
| `NamedTuple` | Small positional/tuple-shaped results that are unpacked or compared as tuples. | `cli/tui/widgets/loop_selector.py:39`; `soothe/display/message_processing.py:22`; `soothe/events/visibility.py:81` |

`dict` tier: `dict[str, Any]` or a `TypedDict` alias where the value is decoded
JSON, a framework channel, or a `model_validate` target. `Any` tier: genuinely
heterogeneous framework values with a per-site `# noqa: ANN401` reason.

### Why `msgspec.Struct` is rejected

`msgspec` appears in `uv.lock` only as a **transitive** dependency of `arcbox`
(`uv.lock:298-306` lists `{ name = "msgspec" }` under `arcbox`; `uv.lock:2508` is
its package entry). No owned `pyproject.toml` declares it and no source module
imports it. Using `msgspec.Struct` would therefore:

- **Break ecosystem-first** (`development-process.md` rule 3): prefer constructs
  already provided by the stdlib / existing ecosystem (`langchain-core`,
  `deepagents`, Pydantic, dataclasses) over adding a direct dependency whose only
  advantage is faster (de)serialization — and serialization speed is not the
  problem being solved here.
- **Break API Exposure / minimum-exposure** (`package-boundaries.md` rule 16):
  promoting a transitive-only package to a direct, imported dependency expands
  the exposed dependency surface of every owned package that would define a
  `Struct`, plus a release-gate dependency, for no contract benefit.
- **Add a lockfile/build coupling** with no wire benefit: RFC-450 envelopes,
  checkpoint state, and durable rows are JSON dicts; a `Struct` would still need
  a dict adapter at each boundary, duplicating the `to_dict()` / `from_dict()`
  that a frozen slots dataclass already provides.

Decision: no new dependency. `msgspec` stays transitive; the struct tier is the
four constructs above.

## Argument surfaces: current type → target type → reason

| Surface | Current type | Target type | Reason |
|---------|--------------|-------------|--------|
| `soothe_daemon/protocol/router.py` handlers (`dispatch`, `_send_response`, `_send_next`, ~60 `_handle_*` signatures) | `client_id: Any`, `msg: dict[str, Any]` | `client_id: str`; `msg` stays `dict[str, Any]` | `ClientSession.client_id` and `ClientSessionManager` keys are `str` (`server/session.py:223`); coerce once at `dispatch` entry. `msg` is a validated wire envelope (`PARAMS_REGISTRY`), not a converted struct — narrowing it would fight `validate_message`. |
| `soothe_daemon/event/bus.py::publish` (`topic: str, event: dict[str, Any], event_meta: EventMeta \| None`) | `event: dict[str, Any]`, subscriber queues `asyncio.Queue[dict[str, Any]]` | `WireEvent(TypedDict, total=False)` alias for `event` and queue item | Known wire-key vocabulary consumed by `_resolve_publish_priority`, `_deliver_to_subscriber`, `record_event_dict`; annotation-only overlay, `field(default_factory=dict)` unchanged, no runtime topology change. |
| `soothe_daemon/channel_manager.py::broadcast` (`message: dict[str, Any]`) | `dict[str, Any]` | `WireEvent` alias (same shape as bus events) | Broadcast payload is the same event dict handed to `channel.broadcast` and the wire encoder; a `TypedDict` overlay documents keys without changing JSON output. |
| `soothe_daemon/runtime/loop_dispatcher.py::LoopInputDispatcher.enqueue` (and `_enqueue_memory`) | `message: dict[str, Any]` | `LoopInputMessage` frozen slots dataclass (new, in `runtime/loop_dispatcher.py`) with `to_wire_dict()` / `from_wire_dict()` | `queue_payload` built at `router.py:2345` and `:3025` flows untyped through `enqueue` → `_enqueue_memory` → `serialize_durable_payload` (`loop_input_store.py:343`) → `_process_loop_input_message` → `LoopRunRequest`. Fields: `type`, `text`, `client_id`, `attachments`, runner `**q_opts`, `autopilot_rail_id`. Producers construct the struct; `dataclasses.asdict` at the persistence boundary; recovery (`loop_dispatcher.py:261-273`) deserializes JSON + `__durable_id` via `from_wire_dict`. |
| `soothe_daemon/server/handlers.py::_process_loop_input_message` | `msg: dict[str, Any]` | `LoopInputMessage` | Consumer reads fields instead of `.get(...)` when building `LoopRunRequest`; control-plane signal types (`command`, `command_request`, `follow_on_*`) remain explicit branches on `type`. |
| `soothe/protocols/runner.py::LoopRunRequest` | `@dataclass` (mutable), `workspace_mapping: dict[str, Any]`, `model_params: dict[str, Any]` | Keep `@dataclass`; keep the two dict fields | Already the struct tier — it is the destination of the `loop_input` chain. `workspace_mapping` / `model_params` are JSON-shaped config bags; no fixed field vocabulary to promote. |
| `soothe/sloop/orchestrator/node_base.py::state_patch` (`RouteDecision`, `GuardOutcome`, `as_state_patch`) | `dict[str, Any]` | **Must stay dict** | `as_state_patch()` returns the LangGraph node return value; channel keys are dynamic (`last_outcome`, `step_id`, `reconcile_route`, …) and merged by the graph. `LoopGraphState` is a `TypedDict` channel schema. |
| `soothe_daemon/channels/message.py::ChannelMessage.metadata` | `dict[str, Any]` | `ChannelMetadata(TypedDict, total=False)` | Known flag vocabulary from `META_*` constants (`_stream_delta`, `_stream_end`, `_stream_id`, `_streamed`, `_progress`, `_tool_hint`, `_reasoning*`); `is_stream_delta()` etc. become typed `.get()` calls. `field(default_factory=dict)` unchanged. |
| CLI `Any` params (`tui/app/_entrypoints.py::run_textual_app.daemon_config`, `run_textual_tui.config`, `textual_adapter.py` five `daemon_session: Any  # noqa: ANN401  # TuiDaemonSession`, `cli/execution/launcher.py::_last_app_result: Any`, `tui/focus.py::__init__(app: Any)`) | `Any` + `# noqa: ANN401` | Concrete types (`CLIConfig`, `TuiDaemonSession`, `AppResult`, `SootheApp`) via `if TYPE_CHECKING:` imports | `launcher.py:134` passes `cfg: CLIConfig`; deferred imports avoid existing circular-import constraints. Remove the corresponding `# noqa: ANN401` lines and the "Use Any to avoid circular import issues" comment. |
| `soothe_daemon/protocol/schemas.py::LoopInputParams.intake_scope` / `clarification_mode` (and `:345`) | `Any` | `str \| None` (or `Literal[...]` where the handler already normalizes) | Handler normalizes to `minimal\|simple\|complex` and `auto\|manual\|None`; `ParamsBase.model_config = {"extra": "allow"}` is unchanged. |
| `soothe/sloop/engine/execute/step_wave_types.py::_StreamCollectChunk` `outcomes: tuple[dict[str, Any], ...]`, `latest_todos: list[dict[str, Any]]` | `dict[str, Any]` | Frozen slots `ToolOutcome` dataclass with `to_dict()` for ledger/wire projection | Internal aggregates with fixed keys, unlike `state_patch` / `execution_metrics: dict[str, int]` which stay dicts. |

## Must stay dict

These are inherent boundaries; converting them would change emitted JSON keys,
checkpoint values, or validation semantics:

1. **Wire decode/encode** — `soothe/wire/protocol.py:41,54,70,89` (`encode`,
   `encode_websocket_text`, `decode_websocket_text`, `decode`) and
   `_serialize_for_json`: JSON `dict[str, Any]` is the RFC-450 transport shape.
   Adapters convert struct ↔ dict at this boundary only.
2. **LangGraph state** — `sloop/orchestrator/stations.py:64` (`LoopGraphState`
   TypedDict) and every `state_patch` / `as_state_patch()` return in
   `sloop/orchestrator/node_base.py`: graph nodes return channel dicts; keys are
   merged by LangGraph, not by our code.
3. **`extra="allow"` validation targets** —
   `soothe_daemon/protocol/validation.py:31` `validate_message(msg: dict[str, Any])`
   with `validation_target = params if isinstance(params, dict) else msg`, plus
   `PARAMS_REGISTRY` (`schemas.py:494`) and `ParamsBase.model_config =
   {"extra": "allow"}` (`schemas.py:79`); also `soothe/wire/codec.py:324,457,484,563`
   and the `extra="allow"` event models in `soothe/sloop/clarification/events.py`
   and `soothe_daemon/skillify/events.py`. `model_validate` requires a mapping;
   extra keys are deliberately tolerated for forward compatibility.
4. **Durable-store rows** — `persistence/loop_input_store.py:343`
   `serialize_durable_payload(message: dict[str, Any])`, `enqueue(...,
   payload_json: str)`, `pending_rows()` and recovery in
   `runtime/loop_dispatcher.py:261-273` (`json.loads`, `__durable_id`). Rows
   written by earlier runs are JSON dicts; `from_wire_dict` at the store boundary
   is inherent deserialization, not a compatibility shim. `payload_json` stays a
   JSON string, not a struct.

Also dict-shaped by nature: `LoopRunRequest.workspace_mapping` / `model_params`,
`execution_metrics: dict[str, int]`, and the `msg: dict[str, Any]` router handler
envelopes (validated, not converted).

## Must stay Any

Genuinely heterogeneous framework values; each keeps an explicit
`# noqa: ANN401` reason:

1. **Dynamic LangGraph messages/results** —
   `soothe_cli/tui/app/_messages_mixin.py:1192-1194`
   (`result: Any  # Dynamic LangGraph stream result type`,
   `message: Any  # Dynamic LangGraph message type`),
   `soothe_cli/runtime/state/file_tracker.py:423,437,477,553`
   (`tool_message: Any  # Tool message type is dynamic`), and the streamed
   `ToolMessage` values handled by `format_tool_message_content`. Concrete types
   are owned by upstream framework packages and vary by provider/message class.
2. **`tool_args_meaningful(raw: Any)`** —
   `soothe_cli/runtime/parse/tool_call_resolution.py:28`. The function is a
   normalization predicate over `None`, `dict`, `str`, or any other raw tool-call
   argument value; its job is to accept the heterogeneous input, so narrowing the
   parameter would remove the behavior.
3. **`format_tool_message_content(content: Any)`** —
   `soothe/src/soothe/display/tool_message_format.py:81` (`# noqa: ANN401`).
   Handles `str`, `list` of multimodal blocks, `dict` blocks, and arbitrary
   fallbacks via `str()` / `json.dumps`; the `Any` is the contract.

## Constraints

- Zero behavior change to RFC-450 wire messages, durable loop-input rows, or
  LangGraph channels. Emitted JSON keys and checkpoint values stay byte-identical.
- No new dependencies, no new parent-package `__init__.py` re-exports
  (`package-boundaries.md` §API Exposure); new types live with their axis
  (daemon runtime/protocol, CLI `tui/app/_types.py`).
- Typed dict shapes are annotation-only overlays — no runtime topology change.
- Broad sweeps of all `dict[str, Any]` annotations (1000+ hits across three
  packages, e.g. `channels/acp.py`) are out of scope; this inventory makes
  unclassified surfaces visible while implementation targets the clusters above.
- Documentation only for this change: no docstrings with internal doc
  identifiers, no `CHANGELOG.md` entry (internal refactor, no user-visible
  effect).

## Durable-id marker contract (IG-837)

`LoopInputMessage.durable_id` is an in-memory marker for the durable row backing
a queued message; it is not a queue payload key. The struct↔JSON↔struct
roundtrip keeps that boundary explicit:

- `serialize_durable_payload` projects the struct with `dataclasses.asdict` and
  removes `durable_id` before `json.dumps`, so the stored row never contains
  `__durable_id`. The marker is stamped by recovery at the store boundary
  (`recover_pending_inputs` sets `payload[_DURABLE_ID_KEY] = message_id`) and
  consumed by `from_wire_dict`, not written into the row's payload.
- `to_wire_dict` emits `__durable_id` only for dict-shaped internal boundaries
  where a live message carries its row id; re-serializing a recovered message
  reproduces the original payload byte-for-byte because the marker is stripped
  again at the persistence boundary.
- `test_struct_json_struct_roundtrip_with_durable_id` asserts this contract:
  no marker in the row, `from_wire_dict` rebuilds the struct with the stamped
  id, and `serialize_durable_payload(recovered) == payload_json`.

This is separate from IG-838 (`run_background` lifecycle hardening); no
`run_background`, shell-drain, or TUI behavior is involved.
