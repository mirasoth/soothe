"""Transport message dispatch for the daemon."""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

from pydantic import ValidationError
from soothe import __version__ as core_version
from soothe.sloop.checkpoints.directory_manager import PersistenceDirectoryManager
from soothe.wire.protocol import _serialize_for_json
from soothe_nano.utils.text_preview import preview_first

from soothe_daemon import __version__ as daemon_version
from soothe_daemon.bootstrap.logging import set_client_id
from soothe_daemon.protocol.error_codes import (
    ErrorCode,
    RpcProtocolError,
    build_error_response,
)
from soothe_daemon.protocol.intake_scope import validate_and_normalize_intake_scope
from soothe_daemon.protocol.intent_hints import validate_and_normalize_intent_hint
from soothe_daemon.protocol.schemas import PARAMS_REGISTRY
from soothe_daemon.protocol.validation import validate_message
from soothe_daemon.services.image_understanding import validate_and_normalize_image_attachments

logger = logging.getLogger(__name__)

_LOOP_PROMPT_PREVIEW_MAX = 200
_LOOP_AI_RESPONSE_PREVIEW_MAX = 160

# Server-side upper bound for client-supplied `limit` values (loop_list /
# loop_messages). Prevents a single request from paging the entire store.
_LOOP_LIST_LIMIT_MAX = 200
_LOOP_MESSAGES_LIMIT_MAX = 200

# Cap on tracked per-client handshake states. Clients that disconnect without
# reaching the transport-level cleanup path would otherwise leak an entry each.
_HANDSHAKE_STATE_MAX = 1024

# Config keys whose values must never leave the daemon over the wire
# (case-insensitive substring match) plus the whole credentials mapping.
_SECRET_KEY_MARKERS = ("api_key", "secret", "password", "token")
_MASKED_VALUE = "***"


def _redact_secret_values(value: Any) -> Any:
    """Recursively mask secret-bearing values in a dumped config tree.

    Keys whose name contains ``api_key``, ``secret``, ``password``, or
    ``token`` (case-insensitive) are replaced with ``***``; the whole
    ``storage_options`` mapping (object-store credentials) is masked too.
    """
    if isinstance(value, dict):
        redacted: dict[str, Any] = {}
        for key, val in value.items():
            key_str = str(key)
            lowered = key_str.lower()
            if lowered == "storage_options" or any(m in lowered for m in _SECRET_KEY_MARKERS):
                redacted[key_str] = _MASKED_VALUE
            else:
                redacted[key_str] = _redact_secret_values(val)
        return redacted
    if isinstance(value, list):
        return [_redact_secret_values(item) for item in value]
    return value


def _peek_loop_prompt(loop_id: str) -> str | None:
    """Return the loop's initial user prompt from `display.db`, if available."""
    try:
        from soothe_daemon.display.display_store import get_display_card_store

        return get_display_card_store().peek_user_prompt(
            loop_id, max_chars=_LOOP_PROMPT_PREVIEW_MAX
        )
    except Exception:  # noqa: BLE001 — peek is best-effort, never block the RPC
        logger.debug("peek_loop_prompt failed for %s", loop_id, exc_info=True)
    return None


def _peek_latest_assistant_response(loop_id: str) -> str | None:
    """Return latest assistant response preview from `display.db`."""
    try:
        from soothe_daemon.display.display_store import get_display_card_store

        return get_display_card_store().peek_latest_assistant_response(
            loop_id,
            max_chars=_LOOP_AI_RESPONSE_PREVIEW_MAX,
        )
    except Exception:  # noqa: BLE001 — preview is best-effort, never block the RPC
        logger.debug("peek_latest_assistant_response failed for %s", loop_id, exc_info=True)
    return None


def _resolve_loop_topic(
    *,
    prompt: str | None,
    resume_topic: str | None,
) -> str:
    """Return the resume-picker topic label for one loop row."""
    stored = (resume_topic or "").strip()
    if stored:
        return stored
    goal_text = (prompt or "").strip()
    return goal_text or "(no goal)"


# Client messages logged at DEBUG on every dispatch; skip types that poll frequently.
_SKIP_PER_MESSAGE_DEBUG_TYPES = frozenset({"daemon_status", "ping", "pong"})

# Daemon-supported capabilities for connection_ack negotiation (RFC-450 §8.2).
_DAEMON_CAPABILITIES = ["streaming", "batch", "heartbeat", "receipts"]

# Messages exempt from handshake-complete enforcement (RFC-450 §8.2 §8.3).
# connection_init is the handshake itself; ping/pong must work even before the
# handshake completes so a slow client can keep the connection alive.
_HANDSHAKE_EXEMPT_TYPES = frozenset({"connection_init", "ping", "pong"})

# Protocol-1 envelope message classes (RFC-450 §5/§9). Messages of these types
# carry `method`/`params`/`id` and are dispatched to handlers by method.
_ENVELOPE_TYPES = frozenset({"request", "notification", "subscribe", "unsubscribe"})

# Method-name → handler method name for envelope dispatch (RFC-450 §5/§9). The
# daemon accepts protocol-1 envelopes only; the five method names below map to
# handlers whose internal names predate the envelope method naming. All other
# methods (`loop_list`, `job_create`, …) map to `_handle_<method>`.
_METHOD_TO_HANDLER: dict[str, str] = {
    # notification methods
    "slash_command": "_handle_command",
    "disconnect": "_handle_detach",
    # subscribe methods
    "loop_events": "_handle_loop_subscribe",
    # request methods
    "rpc_command": "_handle_command_request",
}


# ---------------------------------------------------------------------------
# Pydantic param models and PARAMS_REGISTRY are defined in schemas.py
# (RFC-450 §6.2).  The router imports the registry for its dispatch-time
# param validation.  All models use `extra = "allow"` so existing clients
# that send flat top-level fields (e.g. `loop_id` at the message root) are
# not rejected during the incremental migration window.
# ---------------------------------------------------------------------------


def _queue_options_from_daemon_message(msg: dict[str, Any]) -> dict[str, Any]:
    """Normalize optional runner fields for `loop_input` messages.

    Args:
        msg: Raw client message dict.

    Returns:
        Keys to merge into the internal queue payload: `preferred_subagent`,
        `intake_scope`, `model`, `model_params`, `router_profile`,
        `intent_hint` (normalized to lowercase when set), `clarification_mode`
        ,
        `interaction_mode` (normalized to `"agent"`/`"ask"`/`"plan"`/`"bypass"` or `None`),
        `resume_interrupted` / `auto_enqueued_exec` (synthetic enqueue-originated
        turn markers, excluded from the organic-input supersession check),
        `autopilot_rail_id` (builtin rail id → binds LoopRailInterpreter),
        `cron_job_id` (cron-dispatched turn marker → boundary reschedule hook).
    """
    preferred_subagent = msg.get("preferred_subagent")
    preferred_norm = (
        preferred_subagent.strip() or None if isinstance(preferred_subagent, str) else None
    )
    # Raw value; `validate_and_normalize_intake_scope` owns parse + reject.
    raw_clar_mode = msg.get("clarification_mode")
    if isinstance(raw_clar_mode, str):
        candidate = raw_clar_mode.strip().lower()
        clarification_mode_norm: str | None = candidate if candidate in ("auto", "manual") else None
    else:
        clarification_mode_norm = None
    raw_interaction_mode = msg.get("interaction_mode")
    if isinstance(raw_interaction_mode, str):
        candidate = raw_interaction_mode.strip().lower()
        interaction_mode_norm: str | None = (
            candidate if candidate in ("agent", "ask", "plan", "bypass") else None
        )
    else:
        interaction_mode_norm = None
    raw_model = msg.get("model")
    model = raw_model.strip() if isinstance(raw_model, str) and raw_model.strip() else None
    raw_params = msg.get("model_params")
    model_params = raw_params if isinstance(raw_params, dict) else None
    raw_router_profile = msg.get("router_profile")
    router_profile = (
        raw_router_profile.strip()
        if isinstance(raw_router_profile, str) and raw_router_profile.strip()
        else None
    )
    raw_hint = msg.get("intent_hint")
    intent_hint = (
        raw_hint.strip().lower() if isinstance(raw_hint, str) and raw_hint.strip() else None
    )
    raw_schema = msg.get("response_schema")
    response_schema = raw_schema if isinstance(raw_schema, dict) and raw_schema else None
    raw_schema_name = msg.get("response_schema_name")
    response_schema_name = (
        raw_schema_name.strip()
        if isinstance(raw_schema_name, str) and raw_schema_name.strip()
        else None
    )
    raw_schema_strict = msg.get("response_schema_strict")
    response_schema_strict: bool | None
    if isinstance(raw_schema_strict, bool):
        response_schema_strict = raw_schema_strict
    else:
        response_schema_strict = None
    raw_clar_answers = msg.get("clarification_answers")
    clarification_answers: list[str] | None
    if isinstance(raw_clar_answers, list) and raw_clar_answers:
        clarification_answers = [str(a) for a in raw_clar_answers]
    else:
        clarification_answers = None
    # Bug #3: plan-mode approve auto-enqueues an exec goal carrying the
    # approved plan artifact path; pass it through so the runner can ground
    # it onto the exec goal's fresh root via DISPATCH.
    raw_plan_path = msg.get("_approved_plan_path") or msg.get("approved_plan_path")
    approved_plan_path: str | None = (
        str(raw_plan_path).strip()
        if isinstance(raw_plan_path, str) and raw_plan_path.strip()
        else None
    )
    # Unified goal follow-on: the handoff id stamped by the engine's enqueue
    # branch; carried on the follow-on goal's input for consume-once
    # idempotency and goal lineage tracking.
    raw_follow_on_id = msg.get("_follow_on_id")
    follow_on_id: str | None = (
        str(raw_follow_on_id).strip()
        if isinstance(raw_follow_on_id, str) and raw_follow_on_id.strip()
        else None
    )
    raw_rail_id = msg.get("autopilot_rail_id")
    autopilot_rail_id: str | None = (
        str(raw_rail_id).strip() if isinstance(raw_rail_id, str) and raw_rail_id.strip() else None
    )
    raw_cron_job_id = msg.get("cron_job_id")
    cron_job_id: str | None = (
        str(raw_cron_job_id).strip()
        if isinstance(raw_cron_job_id, str) and raw_cron_job_id.strip()
        else None
    )
    return {
        "preferred_subagent": preferred_norm,
        "intake_scope": msg.get("intake_scope"),
        "model": model,
        "model_params": model_params,
        "router_profile": router_profile,
        "intent_hint": intent_hint,
        "response_schema": response_schema,
        "response_schema_name": response_schema_name,
        "response_schema_strict": response_schema_strict,
        "clarification_mode": clarification_mode_norm,
        "interaction_mode": interaction_mode_norm,
        "clarification_answer": bool(msg.get("clarification_answer", False)),
        "clarification_answers": clarification_answers,
        "resume_interrupted": bool(msg.get("resume_interrupted", False)),
        "auto_enqueued_exec": bool(msg.get("_auto_enqueued_exec", False)),
        "approved_plan_path": approved_plan_path,
        "follow_on_id": follow_on_id,
        "autopilot_rail_id": autopilot_rail_id,
        "cron_job_id": cron_job_id,
    }


def _coerce_loop_input_text(content: Any) -> str | None:
    """Normalize `loop_input` content to a non-empty user text string.

    Preferred wire shape is a bare string. Some clients send a small JSON
    object (e.g. `{"text": "..."}`); extract the first known string field.

    Args:
        content: Raw `content` field from a `loop_input` message.

    Returns:
        Stripped non-empty text, or `None` if no usable string was found.
    """
    if isinstance(content, str):
        stripped = content.strip()
        return stripped if stripped else None
    if isinstance(content, dict):
        for key in ("text", "prompt", "message", "input"):
            val = content.get(key)
            if isinstance(val, str):
                s = val.strip()
                if s:
                    return s
        return None
    return None


class MessageRouter:
    """Dispatches client messages by `type` field using a registry table.

    The `HANDLER_REGISTRY` maps each supported `type` value to the name of
    the async `_handle_*` method that processes it. `dispatch()` performs
    a dict lookup instead of a linear `if msg_type == ...` chain, validates
    params via `PARAMS_REGISTRY`, and sends standardized `ErrorCode`
    responses for unknown types (-32601) and param validation failures
    (-32602).
    """

    # Maps message `type` → handler method name for the non-envelope control
    # types (connection_init, ping, pong). All RPC/notification/subscribe
    # methods are dispatched by envelope `method` via :data:`_METHOD_TO_HANDLER`
    # (for the five method-name overrides) or the `_handle_<method>` convention.
    HANDLER_REGISTRY: dict[str, str] = {
        "connection_init": "_handle_connection_init",
        "ping": "_handle_ping",
        "pong": "_handle_pong",
    }

    @classmethod
    def _resolve_handler(cls, flat_type: str) -> str | None:
        """Return the handler method name for a flattened envelope method.

        `flat_type` is the envelope `method` (or the unsubscribe-inferred
        key). The five method-name overrides in :data:`_METHOD_TO_HANDLER` map
        to their handlers; every other method maps to `_handle_<method>`.

        Args:
            flat_type: Flattened method/handler key.

        Returns:
            Handler method name, or `None` if no handler exists.
        """
        if flat_type in _METHOD_TO_HANDLER:
            return _METHOD_TO_HANDLER[flat_type]
        handler = f"_handle_{flat_type}"
        return handler if hasattr(cls, handler) else None

    def __init__(self, daemon: Any) -> None:
        """Keep a reference to the daemon for config, runner, and session access."""
        self._daemon = daemon
        # Per-client handshake state (RFC-450 §8.2). Maps client_id →
        # (proto_version, capabilities).
        self._handshake_state: dict[Any, tuple[str, list[str]]] = {}

    async def _send_response(
        self,
        client_id: Any,
        request_id: str | None,
        result: dict[str, Any],
        *,
        proto: str = "1",
    ) -> None:
        """Send a protocol-1 response envelope to a client.

        Wraps `result` in the standard `{proto, type:'response', result, id}`
        envelope and dispatches via `d._send_client_message`. When
        `request_id` is `None` the `id` field is omitted (notification-
        style responses, though this is unusual).

        Args:
            client_id: Client connection identifier.
            request_id: The originating request's correlation id, or `None`.
            result: The result payload dict (method-specific return value).
            proto: Protocol version string (default `"1"`).
        """
        d = self._daemon
        envelope: dict[str, Any] = {
            "proto": proto,
            "type": "response",
            "result": result,
        }
        if request_id is not None:
            envelope["id"] = request_id
        await d._send_client_message(client_id, envelope)

    async def _send_next(
        self,
        client_id: Any,
        subscription_id: str | None,
        payload: dict[str, Any],
        *,
        proto: str = "1",
    ) -> None:
        """Send a protocol-1 `next` event for an active subscription.

        Streaming/subscription events use `{proto, type:'next', payload, id}`
        where `id` matches the original subscription request's id. The stream
        terminates with a separate `complete` message (not sent here).

        Args:
            client_id: Client connection identifier.
            subscription_id: The subscription correlation id from the original
            `subscribe` request.
            payload: The event payload dict.
            proto: Protocol version string (default `"1"`).
        """
        d = self._daemon
        envelope: dict[str, Any] = {
            "proto": proto,
            "type": "next",
            "payload": payload,
        }
        if subscription_id is not None:
            envelope["id"] = subscription_id
        await d._send_client_message(client_id, envelope)

    async def _client_subscribed_loop_id(self, client_id: Any) -> str | None:
        """Return the `loop_id` this client receives loop-scoped events for.

        The session manager enforces **at most one** loop subscription per client
        (`subscribe_loop` replaces any prior loop). **Many clients** may subscribe
        to the **same** loop; this method only answers "which loop is *this* client
        watching?", not ownership of the loop.

        If `subscriptions` ever contains more than one id (unexpected), pick a
        deterministic value and log a warning so behavior stays stable until
        multi-loop-per-client is explicitly designed.
        """
        session = await self._daemon._session_manager.get_session(client_id)
        if not session or not session.subscriptions:
            return None
        subs = session.subscriptions
        if len(subs) > 1:
            logger.warning(
                "[MsgRouter] Client %s has %d loop subscriptions (expected 1); using min(loop_id)",
                client_id,
                len(subs),
            )
        return min(subs)

    @staticmethod
    def _unwrap_envelope(msg_type: str, msg: dict[str, Any]) -> dict[str, Any] | None:
        """Flatten a protocol-1 envelope into the handler-facing message dict.

        Handlers consume a flat dict with operation fields at the top level
        (e.g. `{"type": "loop_list", "verbose": True, "request_id": "..."}`).
        The protocol-1 envelope wraps these as
        `{"type": "request", "method": "loop_list", "params": {"verbose": True},
        "id": "..."}`. This internal adapter extracts `method`/`params` and
        builds that flat dict so handlers stay agnostic to the envelope shape.

        The flat `type` is the envelope `method` (the handler-name key in
        :data:`_METHOD_TO_HANDLER`). `unsubscribe` carries no `method`;
        its target is inferred from `params` (`loop_id` → loop detach,
        otherwise a generic disconnect).

        The envelope `id` is carried as both `request_id` and `id` so
        handlers and error responses can correlate it. `params is None` is
        treated as `{}` because the SDK drops empty params dicts.

        Args:
            msg_type: The envelope `type` (request/notification/subscribe/
            unsubscribe).
            msg: The full envelope message dict.

        Returns:
            A flat message dict ready for handler dispatch, or `None` if the
            envelope is malformed (missing `method` on a non-unsubscribe
            envelope).
        """
        method = msg.get("method")
        # unsubscribe carries no method — the target is inferred from params.
        if msg_type != "unsubscribe" and not method:
            return None

        params = msg.get("params")
        if not isinstance(params, dict):
            params = {}

        proto = msg.get("proto", "1")
        envelope_id = msg.get("id")

        if msg_type == "unsubscribe":
            # No method field: infer the handler key from params content.
            # loop_id present → loop detach; otherwise treat as a generic
            # disconnect (autopilot unsubscribe was removed with the
            # autopilot RPC surface).
            flat_type = "loop_detach" if "loop_id" in params else "disconnect"
        else:
            flat_type = method

        flat: dict[str, Any] = {
            "proto": proto,
            "type": flat_type,
        }
        # request and subscribe carry a correlation id; notifications do not.
        if msg_type in ("request", "subscribe", "unsubscribe") and envelope_id is not None:
            flat["request_id"] = envelope_id
            flat["id"] = envelope_id
        # Merge params without letting them override the dispatch
        # discriminators (`type`/`proto`) or correlation ids — params are
        # operation fields, never envelope-control fields.
        flat.update(
            {k: v for k, v in params.items() if k not in ("type", "proto", "request_id", "id")}
        )
        return flat

    async def _dispatch_batch(self, client_id: Any, batch: list[Any]) -> None:
        """Process a batch request array.

        Each item is dispatched independently. Every failed item produces
        exactly one dict error envelope sent directly to the client; successful
        items are answered by their own handlers. Empty or invalid arrays
        return a single `-32600 INVALID_REQUEST` error.

        Args:
            client_id: Client connection identifier.
            batch: JSON array of protocol-1 messages.
        """
        d = self._daemon

        # Empty array → single error response
        if not batch:
            err = build_error_response(
                ErrorCode.INVALID_REQUEST,
                "Batch array is empty",
            )
            await d._send_client_message(client_id, err)
            return

        # Check batch capability (RFC-450 §5.6)
        caps = self._get_negotiated_capabilities(client_id)
        if "batch" not in caps:
            err = build_error_response(
                ErrorCode.INVALID_REQUEST,
                "Batch requests require 'batch' capability in connection_init",
            )
            await d._send_client_message(client_id, err)
            return

        for item in batch:
            # Skip non-dict items
            if not isinstance(item, dict):
                await d._send_client_message(
                    client_id,
                    build_error_response(
                        ErrorCode.INVALID_REQUEST,
                        "Batch item must be a valid message object",
                    ),
                )
                continue

            # Process item via single-message dispatch logic
            # (handshake check, envelope unwrap, registry dispatch)
            item_type = item.get("type", "")

            # Handshake enforcement
            if item_type not in _HANDSHAKE_EXEMPT_TYPES:
                if not self._is_handshake_complete(client_id):
                    await d._send_client_message(
                        client_id,
                        build_error_response(
                            ErrorCode.INVALID_REQUEST,
                            "Handshake must complete before sending messages",
                            request_id=item.get("id"),
                            data={"type": item_type},
                        ),
                    )
                    continue

            # Validation (on the raw envelope, before unwrapping)
            errors = validate_message(item)
            if errors:
                await d._send_client_message(
                    client_id,
                    build_error_response(
                        ErrorCode.INVALID_PARAMS,
                        "Invalid params",
                        request_id=item.get("id"),
                        data={"errors": errors},
                    ),
                )
                continue

            # Envelope unwrapping
            if item_type in _ENVELOPE_TYPES:
                unwrapped = self._unwrap_envelope(item_type, item)
                if unwrapped is None:
                    await d._send_client_message(
                        client_id,
                        build_error_response(
                            ErrorCode.INVALID_REQUEST,
                            f"Invalid envelope: missing 'method' for type={item_type}",
                            request_id=item.get("id"),
                            data={"type": item_type},
                        ),
                    )
                    continue
                item = unwrapped
                item_type = item.get("type", "")
                handler_name = self._resolve_handler(item_type)
            else:
                handler_name = self.HANDLER_REGISTRY.get(item_type)

            # Registry dispatch
            if handler_name is None:
                await d._send_client_message(
                    client_id,
                    build_error_response(
                        ErrorCode.METHOD_NOT_FOUND,
                        f"Method not found: {item_type}",
                        request_id=item.get("request_id") or item.get("id"),
                        data={"method": item_type},
                    ),
                )
                continue

            # Invoke handler; handlers send their own responses via
            # _send_response, so only handler-raised protocol errors need an
            # error envelope here (exactly one dict envelope per failed item).
            handler = getattr(self, handler_name)
            request_id = item.get("request_id") or item.get("id")
            try:
                await handler(client_id, item)
            except RpcProtocolError as exc:
                await d._send_client_message(
                    client_id,
                    build_error_response(
                        exc.code,
                        exc.message,
                        request_id=request_id,
                        data=exc.data if exc.data else None,
                    ),
                )

    async def dispatch(self, client_id: Any, msg: dict[str, Any] | list[Any]) -> None:
        """Handle a single client message or batch via the `HANDLER_REGISTRY` dispatch table.

        Performs a dict lookup by `msg.get("type")` instead of a linear
        if-chain. Unknown types receive `-32601 METHOD_NOT_FOUND`; param
        validation failures receive `-32602 INVALID_PARAMS`; handler-raised
        `RpcProtocolError` exceptions are serialized to the standard error
        envelope.

        6: Batch requests (JSON arrays) are processed by dispatching
        each item independently and collecting responses into an array.

        Args:
            client_id: Client connection identifier.
            msg: Decoded message dict or batch array.
        """
        # Set client_id in logging context for full ID in daemon.log
        if isinstance(client_id, str):
            set_client_id(client_id)
        d = self._daemon

        # -- Batch dispatch (RFC-450 §5.6) --------------------------------------
        # A batch is a JSON array of protocol-1 messages. Process each item
        # and collect responses for items with id. Empty/invalid arrays return
        # a single error.
        if isinstance(msg, list):
            await self._dispatch_batch(client_id, msg)
            return

        msg_type = msg.get("type", "")
        if msg_type not in _SKIP_PER_MESSAGE_DEBUG_TYPES:
            logger.debug(
                "[MsgRouter] Received message type=%s from client=%s",
                msg_type,
                client_id,
            )

        # -- Handshake enforcement (RFC-450 §8.2) -----------------------------
        # Messages received before connection_init/ack completes are rejected
        # with -32600 INVALID_REQUEST, except connection_init itself and
        # ping/pong (which may arrive during a slow handshake).
        if msg_type not in _HANDSHAKE_EXEMPT_TYPES:
            if not self._is_handshake_complete(client_id):
                err = build_error_response(
                    ErrorCode.INVALID_REQUEST,
                    "Handshake must complete before sending messages",
                    data={"type": msg_type},
                )
                await d._send_client_message(client_id, err)
                return

        # -- Protocol-1 envelope dispatch (RFC-450 §5/§9) ---------------------
        # The daemon accepts protocol-1 envelopes (request/notification/
        # subscribe/unsubscribe) plus the three control types in
        # HANDLER_REGISTRY (connection_init/ping/pong). Flat-form messages
        # (e.g. `{type:"loop_get", loop_id:...}`) are rejected with
        # METHOD_NOT_FOUND — clients MUST use the envelope form.
        if msg_type in _ENVELOPE_TYPES:
            unwrapped = self._unwrap_envelope(msg_type, msg)
            if unwrapped is None:
                err = build_error_response(
                    ErrorCode.INVALID_REQUEST,
                    f"Invalid envelope: missing 'method' for type={msg_type}",
                    request_id=msg.get("id"),
                    data={"type": msg_type},
                )
                await d._send_client_message(client_id, err)
                return
            msg = unwrapped
            msg_type = msg.get("type", "")
            handler_name = self._resolve_handler(msg_type)
        else:
            handler_name = self.HANDLER_REGISTRY.get(msg_type)

        # -- Registry dispatch -------------------------------------------------
        if handler_name is None:
            # Unknown message type / method → -32601 METHOD_NOT_FOUND.
            err = build_error_response(
                ErrorCode.METHOD_NOT_FOUND,
                f"Method not found: {msg_type}",
                request_id=msg.get("request_id") or msg.get("id"),
                data={"method": msg_type},
            )
            await d._send_client_message(client_id, err)
            logger.debug("[MsgRouter] Unknown message type: %s", msg_type)
            return

        # -- Param validation (RFC-450 §6) -------------------------------------
        # Validate the envelope `params` against the (type, method) model.
        # `msg` here is the flattened envelope: operation fields live at the
        # top level (spread from params), so validate `msg` itself.
        params_model = PARAMS_REGISTRY.get(("request", msg_type))
        if params_model is None:
            params_model = PARAMS_REGISTRY.get(("notification", msg_type))
        if params_model is None:
            params_model = PARAMS_REGISTRY.get(("subscribe", msg_type))
        if params_model is not None:
            try:
                params_model.model_validate(msg)
            except ValidationError as exc:
                errors = [
                    f"{'.'.join(str(loc) for loc in e['loc'])}: {e['msg']}" for e in exc.errors()
                ]
                err = build_error_response(
                    ErrorCode.INVALID_PARAMS,
                    "Invalid params",
                    request_id=msg.get("request_id") or msg.get("id"),
                    data={"errors": errors},
                )
                await d._send_client_message(client_id, err)
                logger.debug(
                    "[MsgRouter] Param validation failed for type=%s: %s",
                    msg_type,
                    errors,
                )
                return

        # -- Handler call ------------------------------------------------------
        handler = getattr(self, handler_name)
        try:
            await handler(client_id, msg)
        except RpcProtocolError as exc:
            err = build_error_response(
                exc.code,
                exc.message,
                request_id=msg.get("request_id") or msg.get("id"),
                data=exc.data if exc.data else None,
            )
            await d._send_client_message(client_id, err)
            logger.debug(
                "[MsgRouter] Handler %s raised RpcProtocolError: %s",
                handler_name,
                exc.message,
            )

    # -- Handshake & heartbeat handlers (RFC-450 §8) -------------------------

    @staticmethod
    def _handshake_key(client_id: Any) -> Any:
        """Return a hashable key for `client_id`.

        Args:
            client_id: Client identifier (string or other hashable value).

        Returns:
            A hashable key: `id(client_id)` for unhashable objects, otherwise
            the original `client_id`.
        """
        try:
            hash(client_id)
            return client_id
        except TypeError:
            return id(client_id)

    def _is_handshake_complete(self, client_id: Any) -> bool:
        """Check whether the protocol-1 handshake has completed for this client."""
        return self._handshake_key(client_id) in self._handshake_state

    def forget_client(self, client_id: Any) -> None:
        """Drop per-client router state when the client disconnects.

        Args:
            client_id: Client identifier or connection object.
        """
        self._handshake_state.pop(self._handshake_key(client_id), None)

    def _mark_handshake_complete(
        self, client_id: Any, proto_version: str, capabilities: list[str]
    ) -> None:
        """Mark the handshake as complete and store negotiated parameters.

        Args:
            client_id: Client identifier or connection object.
            proto_version: Negotiated protocol version.
            capabilities: Negotiated capabilities (intersection).
        """
        key = self._handshake_key(client_id)
        # FIFO cap so disconnected clients that never hit the cleanup path
        # cannot grow this dict without bound.
        if len(self._handshake_state) >= _HANDSHAKE_STATE_MAX and key not in self._handshake_state:
            oldest = next(iter(self._handshake_state))
            self._handshake_state.pop(oldest, None)
        self._handshake_state[key] = (proto_version, capabilities)
        # Also track in the WebSocket channel's client info (if any) so the
        # transport layer can enforce handshake ordering on subsequent messages.
        d = self._daemon
        chan = getattr(d, "_channel_manager", None)
        if chan is not None:
            for ch in getattr(chan, "_channels", {}).values():
                ws_clients = getattr(ch, "_clients", None)
                if not ws_clients:
                    continue
                for _ws, info in ws_clients.items():
                    if info.get("client_id") == client_id:
                        info["handshake_complete"] = True
                        info["proto_version"] = proto_version
                        info["negotiated_capabilities"] = capabilities
                        break

    def _get_proto_version(self, client_id: Any) -> str | None:
        """Return the negotiated protocol version for a client, if any.

        Args:
            client_id: Client identifier.

        Returns:
            Protocol version string (e.g. `"1"`) or `None`.
        """
        key = self._handshake_key(client_id)
        entry = self._handshake_state.get(key)
        if entry is not None:
            return entry[0]
        d = self._daemon
        chan = getattr(d, "_channel_manager", None)
        if chan is not None:
            for ch in getattr(chan, "_channels", {}).values():
                ws_clients = getattr(ch, "_clients", None)
                if not ws_clients:
                    continue
                for _ws, info in ws_clients.items():
                    if info.get("client_id") == client_id:
                        return info.get("proto_version")
        return None

    def _get_negotiated_capabilities(self, client_id: Any) -> list[str]:
        """Return the negotiated capabilities for a client, if any.

        Args:
            client_id: Client identifier.

        Returns:
            List of capability strings (may be empty).
        """
        key = self._handshake_key(client_id)
        entry = self._handshake_state.get(key)
        if entry is not None:
            return entry[1]
        d = self._daemon
        chan = getattr(d, "_channel_manager", None)
        if chan is not None:
            for ch in getattr(chan, "_channels", {}).values():
                ws_clients = getattr(ch, "_clients", None)
                if not ws_clients:
                    continue
                for _ws, info in ws_clients.items():
                    if info.get("client_id") == client_id:
                        return info.get("negotiated_capabilities") or []
        return []

    def _mark_pong_received(self, client_id: Any) -> None:
        """Record that a pong was received (heartbeat liveness tracking).

        Args:
            client_id: Client identifier.
        """
        d = self._daemon
        chan = getattr(d, "_channel_manager", None)
        if chan is not None:
            ws_chan = chan.get_channel("websocket") if hasattr(chan, "get_channel") else None
            if ws_chan is not None and hasattr(ws_chan, "_mark_pong_received"):
                ws_chan._mark_pong_received(client_id)

    async def _handle_connection_init(self, client_id: Any, msg: dict[str, Any]) -> None:
        """Handle `connection_init` handshake message.

        Parses client-declared protocol versions and capabilities, negotiates
        with the daemon's supported set, and responds with `connection_ack`.

        Args:
            client_id: Client identifier.
            msg: Decoded `connection_init` message dict.
        """
        d = self._daemon
        params = msg.get("params") or {}
        accept_proto = params.get("accept_proto")
        if accept_proto is None:
            accept_proto = ["1"]
        client_capabilities = params.get("capabilities") or []

        ack = d.build_connection_ack(
            accept_proto=accept_proto,
            client_capabilities=client_capabilities,
        )
        result = ack.get("result") or {}

        # If incompatible, send ack and let the transport layer close the connection.
        if result.get("readiness_state") == "incompatible":
            await d._send_client_message(client_id, ack)
            logger.info(
                "[MsgRouter] Client %s rejected: no compatible protocol version",
                client_id,
            )
            return

        # Store negotiated parameters on the connection object.
        self._mark_handshake_complete(
            client_id,
            proto_version=result.get("protocol_version", "1"),
            capabilities=result.get("capabilities", []),
        )

        await d._send_client_message(client_id, ack)
        logger.info(
            "[MsgRouter] Handshake complete for client %s (proto=%s, caps=%s, state=%s)",
            client_id,
            result.get("protocol_version", "1"),
            result.get("capabilities", []),
            result.get("readiness_state", "unknown"),
        )

    async def _handle_ping(self, client_id: Any, msg: dict[str, Any]) -> None:
        """Handle `ping` heartbeat message.

        Responds with a `pong` message.

        Args:
            client_id: Client identifier.
            msg: Decoded `ping` message dict.
        """
        d = self._daemon
        pong = {"proto": "1", "type": "pong"}
        await d._send_client_message(client_id, pong)

    async def _handle_pong(self, client_id: Any, msg: dict[str, Any]) -> None:
        """Handle `pong` heartbeat acknowledgment.

        Pong is an acknowledgment of our ping; no response is sent. This method
        records liveness via `_mark_pong_received`.

        Args:
            client_id: Client connection identifier.
            msg: Decoded `pong` message dict.
        """
        self._mark_pong_received(client_id)

    async def _handle_delivery_ack(self, client_id: Any, msg: dict[str, Any]) -> None:
        """Record client delivery acknowledgment for stream drain gating."""
        params = msg.get("params")
        if not isinstance(params, dict):
            params = msg
        loop_id = str(params.get("loop_id") or "").strip()
        try:
            seq = int(params.get("seq") or 0)
        except (TypeError, ValueError):
            seq = 0
        if not loop_id or seq <= 0:
            return
        d = self._daemon
        d._session_manager.record_delivery_ack(str(client_id), loop_id, seq)

    async def _handle_command(self, client_id: Any, msg: dict[str, Any]) -> None:
        """Handle `slash_command` notifications.

        Routes `/exit` and `/quit` to detach, `/cancel` to loop
        cancellation, and everything else to the loop input dispatcher.

        Args:
            client_id: Client connection identifier.
            msg: Message dict with `cmd` field.
        """
        d = self._daemon
        cmd = msg.get("cmd", "")
        normalized = cmd.strip().lower()
        if normalized in ("/exit", "/quit"):
            logger.info(
                "Received %s via router — treating as client detach (daemon keeps running)",
                normalized,
            )
            await d._send_client_message(client_id, {"type": "status", "state": "detached"})
            return
        if normalized == "/cancel" and getattr(d, "_query_engine", None) is not None:
            owned = await d._session_manager.get_owned_loop(client_id)
            target_loop = owned or await self._client_subscribed_loop_id(client_id)
            if target_loop:
                await d._query_engine.cancel_loop(target_loop)
            return
        active_loop = await self._client_subscribed_loop_id(client_id)
        if not active_loop:
            err = build_error_response(
                ErrorCode.NO_LOOP_SUBSCRIPTION,
                "loop_subscribe required before slash commands",
            )
            await d._send_client_message(client_id, err)
            return
        await d._loop_input_dispatcher.enqueue(
            active_loop,
            {"type": "command", "cmd": cmd, "client_id": client_id},
        )

    async def _handle_detach(self, client_id: Any, msg: dict[str, Any]) -> None:
        """Handle `detach` message — mark session as detached.

        Args:
            client_id: Client connection identifier.
            msg: Message dict.
        """
        d = self._daemon
        session = await d._session_manager.get_session(client_id)
        if session:
            session.detach_requested = True
        await d._send_client_message(client_id, {"type": "status", "state": "detached"})
        logger.info("Client %s requested detach - query will continue after disconnect", client_id)

    async def _handle_command_request(self, client_id: Any, msg: dict[str, Any]) -> None:
        """Handle `command_request` RPC — enqueue structured command to loop.

        Args:
            client_id: Client connection identifier.
            msg: Message dict with `request_id`.
        """
        d = self._daemon
        active_loop = await self._client_subscribed_loop_id(client_id)
        if not active_loop:
            err = build_error_response(
                ErrorCode.NO_LOOP_SUBSCRIPTION,
                "loop_subscribe required before command_request",
                request_id=msg.get("request_id"),
            )
            await d._send_client_message(client_id, err)
            return
        req = dict(msg)
        req["client_id"] = client_id
        await d._loop_input_dispatcher.enqueue(active_loop, req)

    async def _mark_session_authenticated(self, client_id: Any, *, user_id: str | None) -> None:
        """Flag the client's session as authenticated after a successful auth RPC.

        Args:
            client_id: Client identifier.
            user_id: Identity user id carried by the auth response, if any.
        """
        d = self._daemon
        session_manager = getattr(d, "_session_manager", None)
        if session_manager is None:
            return
        try:
            session = await session_manager.get_session(client_id)  # type: ignore[arg-type]
        except Exception:  # noqa: BLE001 — auth bookkeeping must never break dispatch
            logger.debug(
                "[MsgRouter] Failed to resolve session for auth marking (client=%s)",
                client_id,
                exc_info=True,
            )
            return
        if session is not None:
            session.authenticated = True
            if user_id:
                session.auth_user_id = str(user_id)

    async def _require_admin_auth(self, client_id: Any) -> bool:
        """Return True when the client may call admin/destructive RPCs.

        Identity-disabled deployments are trusted-local (behavior unchanged).
        With the identity service enabled, the client's session must have
        completed a successful `auth` RPC. Sends an `AUTH_REQUIRED` error
        envelope and returns False otherwise.

        Args:
            client_id: Client connection identifier.

        Returns:
            True when the RPC may proceed.
        """
        d = self._daemon
        if getattr(d, "_identity_service", None) is None:
            return True
        session_manager = getattr(d, "_session_manager", None)
        session = None
        if session_manager is not None:
            try:
                session = await session_manager.get_session(client_id)  # type: ignore[arg-type]
            except Exception:  # noqa: BLE001 — fail closed below
                logger.debug(
                    "[MsgRouter] Session lookup failed during authz gate (client=%s)",
                    client_id,
                    exc_info=True,
                )
        if session is not None and getattr(session, "authenticated", False):
            return True
        await d._send_client_message(
            client_id,
            build_error_response(
                ErrorCode.AUTH_REQUIRED,
                "Authentication required for this operation",
            ),
        )
        logger.warning(
            "[MsgRouter] Rejected unauthenticated admin RPC from client=%s",
            client_id,
        )
        return False

    async def _handle_auth(self, client_id: Any, msg: dict[str, Any]) -> None:
        """Handle `auth` WebSocket message.

        Args:
            client_id: Client identifier.
            msg: Message dict with `access_key` and `secret_key`.
        """
        d = self._daemon
        from soothe_daemon.server.auth_handler import build_auth_response_error

        request_id = msg.get("request_id")

        auth_handler = getattr(d, "_auth_handler", None)
        if auth_handler is None:
            result = build_auth_response_error("identity_disabled")
            result.pop("type", None)
            await self._send_response(client_id, request_id, result)
            return

        access_key = msg.get("access_key", "")
        secret_key = msg.get("secret_key", "")

        if not access_key or not secret_key:
            result = build_auth_response_error("missing_credentials")
            result.pop("type", None)
            await self._send_response(client_id, request_id, result)
            return

        response = auth_handler.handle_auth(access_key, secret_key)
        result = dict(response)
        result.pop("type", None)
        if result.get("success"):
            await self._mark_session_authenticated(client_id, user_id=result.get("user_id"))
        await self._send_response(client_id, request_id, result)

    async def _handle_auth_refresh(self, client_id: Any, msg: dict[str, Any]) -> None:
        """Handle `auth_refresh` WebSocket message.

        Args:
            client_id: Client identifier.
            msg: Message dict with `refresh_token`.
        """
        d = self._daemon
        from soothe_daemon.server.auth_handler import build_refresh_response_error

        request_id = msg.get("request_id")

        auth_handler = getattr(d, "_auth_handler", None)
        if auth_handler is None:
            result = build_refresh_response_error("identity_disabled")
            result.pop("type", None)
            await self._send_response(client_id, request_id, result)
            return

        refresh_token = msg.get("refresh_token", "")
        if not refresh_token:
            result = build_refresh_response_error("missing_refresh_token")
            result.pop("type", None)
            await self._send_response(client_id, request_id, result)
            return

        response = auth_handler.handle_refresh(refresh_token)
        result = dict(response)
        result.pop("type", None)
        if result.get("success"):
            await self._mark_session_authenticated(client_id, user_id=None)
        await self._send_response(client_id, request_id, result)

    async def _handle_skills_list(self, client_id: str, msg: dict[str, Any]) -> None:
        """Return wire-safe skill metadata for the daemon's agent config."""
        d = self._daemon
        from soothe_nano.skills.catalog import SkillCatalog

        if not await self._require_admin_auth(client_id):
            return

        # Prefer explicit workspace param (RPC sidecar has no loop subscription),
        # then fall back to client's subscribed loop workspace, then cwd. The
        # explicit param goes through the same `validate_client_workspace` gate
        # as `loop_new` — it must never be an arbitrary host path probe.
        workspace: str | None = msg.get("params", {}).get("workspace") or msg.get("workspace")
        if not (isinstance(workspace, str) and workspace.strip()):
            workspace = None
        else:
            from soothe.workspace import validate_client_workspace

            try:
                resolved = validate_client_workspace(workspace.strip())
            except ValueError as exc:
                logger.warning(
                    "[skills_list] Rejecting invalid client workspace %r: %s", workspace, exc
                )
                await d._send_client_message(
                    client_id,
                    build_error_response(
                        ErrorCode.WORKSPACE_RESOLUTION_FAILED,
                        f"invalid workspace: {exc}",
                        request_id=msg.get("request_id"),
                    ),
                )
                return
            workspace = str(resolved) if resolved.exists() else None
        loop_id = None if workspace else await self._client_subscribed_loop_id(client_id)
        if loop_id:
            current_thread_id = getattr(d, "_current_thread_id", None)
            ws_path = d._thread_registry.get_workspace(current_thread_id or loop_id)
            if ws_path:
                workspace = str(ws_path)
            else:
                # Thread registry not populated yet (before first loop_input);
                # read workspace from loop metadata set at loop_new time.
                meta = await d._persistence_manager.get_loop_metadata(loop_id)
                if meta:
                    raw_ws = meta.get("current_workspace") or meta.get("client_workspace")
                    if isinstance(raw_ws, str) and raw_ws.strip():
                        workspace = raw_ws.strip()

        # Run filesystem I/O in a thread to avoid blocking the event loop
        def _wire() -> list[dict]:
            return SkillCatalog(d._config, workspace).wire_entries(
                skill_index=d._skill_index,
            )

        skills = await asyncio.to_thread(_wire)
        await self._send_response(
            client_id,
            msg.get("request_id"),
            {"skills": skills},
        )

    async def _handle_models_list(self, client_id: str, msg: dict[str, Any]) -> None:
        """Return model rows from the daemon host `SootheConfig` (for TUI `/model`)."""
        d = self._daemon
        from soothe.config.models_catalog import build_models_list_payload

        payload = build_models_list_payload(d._config)
        await self._send_response(
            client_id,
            msg.get("request_id"),
            {
                "models": payload["models"],
                "default_model": payload.get("default_model"),
                "router_profiles": payload.get("router_profiles") or [],
                "active_router_profile": payload.get("active_router_profile"),
            },
        )

    async def _handle_mcp_status(self, client_id: str, msg: dict[str, Any]) -> None:
        """Return MCP server status for the TUI MCP viewer."""
        d = self._daemon
        registry = d._mcp_registry
        if registry is None:
            await self._send_response(
                client_id,
                msg.get("request_id"),
                {"servers": []},
            )
            return

        servers: list[dict[str, Any]] = []
        error: str | None = None
        try:
            for name, conn in registry.connection_status().items():
                tools: list[dict[str, str]] = []
                for td in registry._tool_descriptors.get(name, []):
                    tools.append({"name": td.name, "description": td.description or ""})
                servers.append(
                    {
                        "name": name,
                        "transport": conn.transport.value
                        if hasattr(conn.transport, "value")
                        else str(conn.transport),
                        "connected": conn.connected,
                        "tools": tools,
                    }
                )
        except Exception as exc:  # noqa: BLE001 — status is best-effort
            logger.warning("[mcp_status] Server status collection failed", exc_info=True)
            error = f"MCP server status collection failed: {exc}"

        result: dict[str, Any] = {"servers": servers}
        if error is not None:
            result["error"] = error
        await self._send_response(client_id, msg.get("request_id"), result)

    async def _handle_invoke_skill(self, client_id: str, msg: dict[str, Any]) -> None:
        """Resolve a skill on the daemon host, ack the client, then queue the composed turn."""
        d = self._daemon
        from soothe_nano.skills.catalog import SkillCatalog, SlashSkillLine

        # Capacity check moved to query_engine.py to eliminate race

        raw_skill = msg.get("skill")
        if not isinstance(raw_skill, str) or not raw_skill.strip():
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.INVALID_PARAMS,
                    "invoke_skill requires non-empty string field: skill",
                    request_id=msg.get("request_id"),
                ),
            )
            return

        args_val = msg.get("args", "")
        args = args_val if isinstance(args_val, str) else ""

        # Use client's loop workspace if subscribed, otherwise cwd
        workspace: str | None = None
        loop_id = await self._client_subscribed_loop_id(client_id)
        if loop_id:
            # Get workspace from thread registry (set by bind_execution_thread_for_loop)
            current_thread_id = getattr(d, "_current_thread_id", None)
            ws_path = d._thread_registry.get_workspace(current_thread_id or loop_id)
            if ws_path:
                workspace = str(ws_path)
            else:
                # Thread registry not populated yet (before first loop_input);
                # read workspace from loop metadata set at loop_new time.
                # Mirrors the fallback in _handle_skills_list so workspace-local
                # skills resolve on freshly created, not-yet-dispatched loops.
                persistence = getattr(d, "_persistence_manager", None)
                if persistence is not None:
                    loop_meta = await persistence.get_loop_metadata(loop_id)
                    if loop_meta:
                        raw_ws = loop_meta.get("current_workspace") or loop_meta.get(
                            "client_workspace"
                        )
                        if isinstance(raw_ws, str) and raw_ws.strip():
                            workspace = raw_ws.strip()

        catalog = SkillCatalog(d._config, workspace)
        meta = catalog.resolve_skill(raw_skill)
        if meta is None:
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.SKILL_NOT_FOUND,
                    f"Unknown skill: {raw_skill.strip()!r}",
                    request_id=msg.get("request_id"),
                ),
            )
            return

        md = catalog.read_markdown(meta)
        if md is None or not md.strip():
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.SKILL_LOAD_FAILED,
                    f"Could not read SKILL.md for skill: {meta.get('name', raw_skill)!r}",
                    request_id=msg.get("request_id"),
                ),
            )
            return

        active_loop = await self._client_subscribed_loop_id(client_id)
        if not active_loop:
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.NO_LOOP_SUBSCRIPTION,
                    "loop_subscribe required before invoke_skill",
                    request_id=msg.get("request_id"),
                ),
            )
            return

        plain_user_line = SlashSkillLine.format(str(meta.get("name", "")), args)
        echo = {
            "skill_name": meta["name"],
            "description": meta.get("description", ""),
            "source": meta.get("source", ""),
            "body": md,
            "args": args,
        }

        await self._send_response(
            client_id,
            msg.get("request_id"),
            {"echo": echo},
        )

        # Honor the client's RFC-622 mode for slash-skill turns too. Without
        # this, the synthetic loop input always carries None and the runner
        # falls back to `config.agent.clarification.default_mode` (typically
        # "manual"), so veritas never engages for /skill:* invocations.
        q_opts = _queue_options_from_daemon_message(msg)
        clarification_mode = q_opts["clarification_mode"]
        interaction_mode = q_opts["interaction_mode"]
        await d._loop_input_dispatcher.enqueue(
            active_loop,
            {
                "type": "input",
                "text": plain_user_line,
                "preferred_subagent": None,
                "clarification_mode": clarification_mode,
                "interaction_mode": interaction_mode,
                "client_id": client_id,
            },
        )

    async def _handle_daemon_status(self, client_id: Any, msg: dict[str, Any]) -> None:
        """Handle daemon_status RPC request (Phase 0).

        Args:
            client_id: Client connection identifier.
            msg: Request message with optional request_id.
        """
        d = self._daemon
        request_id = msg.get("request_id")

        # Check daemon running state
        running = d._running
        port_live = False
        channel_manager = d._channel_manager
        if channel_manager is not None:
            for channel in channel_manager.get_channel_info():
                if channel.get("type") == "websocket":
                    # Channels report client_count only; port is live when daemon is up.
                    port_live = bool(running)
                    break

        # Count active threads
        active_threads = len(d._active_threads) if hasattr(d, "_active_threads") else 0

        await self._send_response(
            client_id,
            request_id,
            {
                "running": running,
                "port_live": port_live,
                "active_threads": active_threads,
                "daemon_pid": os.getpid() if running else None,
                "started_at": d._started_at,
                "readiness_state": d._readiness_state,
                "readiness_message": d._readiness_message,
                "daemon_version": daemon_version,
                "core_version": core_version,
            },
        )

    async def _handle_daemon_shutdown(self, client_id: Any, msg: dict[str, Any]) -> None:
        """Handle daemon_shutdown RPC request (Phase 0).

        Args:
            client_id: Client connection identifier.
            msg: Request message with optional request_id.
        """
        import asyncio

        d = self._daemon
        request_id = msg.get("request_id")

        if not await self._require_admin_auth(client_id):
            return

        # Send acknowledgment
        await self._send_response(
            client_id,
            request_id,
            {"status": "acknowledged"},
        )

        # Schedule shutdown after brief delay
        await asyncio.sleep(0.5)

        # Trigger daemon shutdown
        logger.info("Daemon shutdown requested via WebSocket RPC from client=%s", client_id)
        await d.stop()

    async def _handle_config_get(self, client_id: Any, msg: dict[str, Any]) -> None:
        """Handle config_get RPC request (Phase 0).

        Args:
            client_id: Client connection identifier.
            msg: Request message with section and optional request_id.
        """
        d = self._daemon
        request_id = msg.get("request_id")
        section = msg.get("section", "all")

        if not await self._require_admin_auth(client_id):
            return

        # Get config section (wire-safe serialization). Secret-bearing values
        # (provider api_keys, storage_options credentials) are masked before
        # the dump ever leaves the daemon.
        config_dict = _redact_secret_values(d._config.model_dump())

        if section == "all":
            section_data = config_dict
        else:
            section_data = config_dict.get(section, {})

        result: dict[str, Any] = {section: section_data}
        await self._send_response(client_id, request_id, result)

    async def _handle_config_reload(self, client_id: Any, msg: dict[str, Any]) -> None:
        """Handle config_reload RPC request.

        Triggers immediate reload of watched config files.

        Args:
            client_id: Client connection identifier.
            msg: Request message with optional request_id.
        """
        d = self._daemon
        request_id = msg.get("request_id")

        if not await self._require_admin_auth(client_id):
            return

        # Check if config reload is enabled
        if not getattr(d, "_config_reload_enabled", False):
            await self._send_response(
                client_id,
                request_id,
                {
                    "success": False,
                    "error": "config_reload_not_enabled",
                    "message": "Config hot-reload is not enabled on this daemon",
                },
            )
            return

        # Trigger reload
        try:
            d.reload_config_now()
            await self._send_response(
                client_id,
                request_id,
                {"success": True, "message": "Config reload triggered"},
            )
        except Exception as e:
            logger.error("Config reload failed: %s", e)
            await self._send_response(
                client_id,
                request_id,
                {"success": False, "error": str(e)},
            )

    # ---------------------------------------------------------------------------
    # Loop RPC Helpers (Self-healing metadata sync)
    # ---------------------------------------------------------------------------

    async def _ensure_loop_exists(self, loop_id: str) -> bool:
        """Check the loop exists in the database.

        Args:
            loop_id: Loop identifier

        Returns:
            True if loop exists in DB, False otherwise.
        """
        metadata = await self._daemon._persistence_manager.get_loop_metadata(loop_id)
        return metadata is not None

    # ---------------------------------------------------------------------------
    # Loop RPC Handlers (RFC-504 Loop Management CLI Commands)
    # ---------------------------------------------------------------------------

    async def _handle_loop_list(self, client_id: Any, msg: dict[str, Any]) -> None:
        """Handle loop_list RPC request.

        Args:
            client_id: Client connection identifier.
            msg: Request message with optional `filter` and `limit`.
            `filter.status` — narrows to one persisted status value.
            `filter.exclude_empty` — when True (default), hides loops
            with zero human + zero AI messages.
            `filter.workspace` — narrows to loops with matching client_workspace.
        """
        d = self._daemon
        request_id = msg.get("request_id")
        filter_data = msg.get("filter") or {}
        try:
            limit = max(1, min(int(msg.get("limit", 20)), _LOOP_LIST_LIMIT_MAX))
        except (TypeError, ValueError):
            limit = 20

        status_filter = filter_data.get("status") if isinstance(filter_data, dict) else None
        # Default to hiding empty loops so the picker stops showing bootstrap-only rows.
        exclude_empty = True
        if isinstance(filter_data, dict) and "exclude_empty" in filter_data:
            exclude_empty = bool(filter_data["exclude_empty"])
        workspace_filter = filter_data.get("workspace") if isinstance(filter_data, dict) else None

        rows = await d._persistence_manager.list_loops(
            status_filter=status_filter,
            limit=limit,
            exclude_empty=exclude_empty,
            workspace_filter=workspace_filter,
        )
        # Snapshot of loops with an active runner stream right now. Used to derive
        # `live` so consumers can distinguish stale "running" persisted status
        # from genuinely-running loops (this daemon only).
        active_loop_ids: set[str] = set(getattr(d, "_active_stream_loop_ids", ()) or ())
        loops = []
        for row in rows:
            loop_id = row["loop_id"]
            entry: dict[str, Any] = {
                "loop_id": loop_id,
                "status": row.get("status", "unknown"),
                "live": loop_id in active_loop_ids,
                "goals": row.get("total_goals_completed", 0),
                "switches": row.get("total_thread_switches", 0),
                "human_messages": row.get("human_message_count", 0),
                "ai_messages": row.get("ai_message_count", 0),
                "last_message_at": row.get("last_message_at"),
                "updated_at": row.get("updated_at"),
                # Wire as full ISO 8601 (including the `+00:00` offset). The
                # previous `[:16]` truncation stripped the timezone suffix,
                # so the client's `datetime.fromisoformat` returned a naive
                # datetime that `.astimezone()` then treated as local — an
                # 8h drift in UTC+8 ("8h ago" for a loop created minutes ago).
                "created": row.get("created_at") or "",
                "duration_ms": int(row.get("total_duration_ms") or 0),
                "client_workspace": row.get("client_workspace"),
            }
            # Display.db reads run in a thread so a slow store never blocks
            # the dispatch loop while a list response is being assembled.
            prompt = await asyncio.to_thread(_peek_loop_prompt, loop_id)
            if prompt:
                entry["prompt"] = prompt
            latest_ai_response = await asyncio.to_thread(_peek_latest_assistant_response, loop_id)
            if latest_ai_response:
                entry["latest_ai_response"] = latest_ai_response
            entry["topic"] = _resolve_loop_topic(
                prompt=prompt,
                resume_topic=row.get("resume_topic"),
            )
            loops.append(entry)

        await self._send_response(
            client_id,
            request_id,
            {"loops": loops, "total": len(loops)},
        )

    async def _handle_loop_get(self, client_id: Any, msg: dict[str, Any]) -> None:
        """Handle loop_get RPC request.

        Args:
            client_id: Client connection identifier.
            msg: Request message with loop_id and optional verbose flag.
        """
        d = self._daemon
        request_id = msg.get("request_id")
        loop_id = msg.get("loop_id")

        if not loop_id:
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.INVALID_REQUEST,
                    "loop_id required",
                    request_id=request_id,
                ),
            )
            return

        # Load metadata from DB
        metadata = await d._persistence_manager.get_loop_metadata(loop_id)
        if metadata is None:
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.LOOP_NOT_FOUND,
                    f"Loop {loop_id} not found",
                    request_id=request_id,
                ),
            )
            return

        loop_data = {
            "loop_id": metadata.get("loop_id", loop_id),
            "status": metadata.get("status", "unknown"),
            "schema_version": metadata.get("schema_version", "unknown"),
            "current_thread_id": metadata.get("current_thread_id", "unknown"),
            "total_goals_completed": metadata.get("total_goals_completed", 0),
            "total_thread_switches": metadata.get("total_thread_switches", 0),
            "total_duration_ms": metadata.get("total_duration_ms", 0),
            "total_tokens_used": metadata.get("total_tokens_used", 0),
            "created_at": metadata.get("created_at", "unknown"),
            "updated_at": metadata.get("updated_at", "unknown"),
            "client_workspace": metadata.get("client_workspace"),
            "current_workspace": metadata.get("current_workspace"),
            "detached_at": metadata.get("detached_at"),
            "is_ephemeral": bool(metadata.get("is_ephemeral", False)),
            "last_message_at": metadata.get("last_message_at"),
        }

        await self._send_response(
            client_id,
            request_id,
            {"loop": loop_data},
        )

    async def _handle_loop_delete(self, client_id: Any, msg: dict[str, Any]) -> None:
        """Handle loop_delete RPC request.

        Args:
            client_id: Client connection identifier.
            msg: Request message with loop_id.
        """
        from soothe_daemon.runtime.loop_gc import purge_loop_fully

        d = self._daemon
        request_id = msg.get("request_id")
        loop_id = msg.get("loop_id")

        if not await self._require_admin_auth(client_id):
            return

        if not loop_id:
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.INVALID_REQUEST,
                    "loop_id required",
                    request_id=request_id,
                ),
            )
            return

        metadata = await d._persistence_manager.get_loop_metadata(loop_id)
        if metadata is None:
            await self._send_response(
                client_id,
                request_id,
                {
                    "success": True,
                    "message": f"Loop {loop_id} not found (already deleted)",
                },
            )
            return

        try:
            await purge_loop_fully(d, loop_id, metadata)
            await self._send_response(
                client_id,
                request_id,
                {
                    "success": True,
                    "message": f"Loop {loop_id} deleted successfully",
                },
            )
        except Exception as e:
            logger.error("Failed to delete loop %s: %s", loop_id, str(e))
            await self._send_response(
                client_id,
                request_id,
                {
                    "success": False,
                    "message": f"Failed to delete loop: {str(e)}",
                },
            )

    async def _handle_loop_reattach(self, client_id: Any, msg: dict[str, Any]) -> None:
        """Handle loop_reattach RPC request.

        Reconstruct event history and replay to client for loop reattachment.

        Args:
            client_id: Client connection identifier.
            msg: Request message with loop_id.
        """
        from soothe_daemon.event import handle_loop_reattach

        d = self._daemon
        request_id = msg.get("request_id")
        loop_id = msg.get("loop_id")

        if not loop_id:
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.INVALID_REQUEST,
                    "loop_id required",
                    request_id=request_id,
                ),
            )
            return

        if not await self._ensure_loop_exists(loop_id):
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.LOOP_NOT_FOUND,
                    f"Loop {loop_id} not found",
                    request_id=request_id,
                ),
            )
            return

        # Acknowledge the request before streaming the replay. Per RFC-450
        # §5.2 a `request` with an `id` MUST receive a `response`; the
        # replay itself is streamed as soothe.card.replay.* / history frames, not as
        # the response payload.
        await self._send_response(
            client_id,
            request_id,
            {"loop_id": loop_id, "success": True},
        )
        # Execute reattachment handler (schedules the background replay task)
        await handle_loop_reattach(loop_id, d, client_id)

    async def _handle_loop_subscribe(self, client_id: Any, msg: dict[str, Any]) -> None:
        """Handle loop_subscribe RPC request.

        Subscribe client to loop topic for real-time event streaming.
        Used by loop continue and loop attach commands.

        Args:
            client_id: Client connection identifier.
            msg: Request message with loop_id.
        """
        from soothe_daemon.event.reattachment import schedule_loop_reattach

        d = self._daemon
        request_id = msg.get("request_id")
        loop_id = msg.get("loop_id")

        if not loop_id:
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.INVALID_REQUEST,
                    "loop_id required",
                    request_id=request_id,
                ),
            )
            return

        # Check loop exists in DB
        if not await self._ensure_loop_exists(loop_id):
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.LOOP_NOT_FOUND,
                    f"Loop {loop_id} not found",
                    request_id=request_id,
                ),
            )
            return

        wire_tier = msg.get("wire_tier", "full")
        # three first-class modes (batch / adaptive / streaming);
        # default to `adaptive` for new subscribers since it gives the best
        # all-round UX. Unknown values fall back to adaptive too.
        stream_delivery = msg.get("stream_delivery", "adaptive")
        if stream_delivery not in ("batch", "adaptive", "streaming"):
            stream_delivery = "adaptive"
        await d._session_manager.subscribe_loop(
            client_id,
            loop_id,
            stream_delivery=stream_delivery,
            wire_tier=wire_tier,
            subscription_id=request_id,  # correlate protocol-1 `next` envelopes
        )

        # Per RFC-450 §9.4, subscription confirmation is a `next` event
        # carrying the subscription id (the request's correlation id).
        await self._send_next(
            client_id,
            request_id,
            {
                "loop_id": loop_id,
                "event": "subscribed",
                "success": True,
                "client_id": client_id,
            },
        )

        schedule_loop_reattach(str(loop_id), d, client_id)

    async def _handle_loop_detach(self, client_id: Any, msg: dict[str, Any]) -> None:
        """Handle loop_detach RPC request.

        Unsubscribe client from loop events while loop continues running.
        Saves detachment checkpoint for later reattachment.

        Args:
            client_id: Client connection identifier.
            msg: Request message with loop_id.
        """
        from datetime import UTC, datetime

        d = self._daemon
        request_id = msg.get("request_id")
        loop_id = msg.get("loop_id")

        if not loop_id:
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.INVALID_REQUEST,
                    "loop_id required",
                    request_id=request_id,
                ),
            )
            return

        # Check loop exists in DB
        if not await self._ensure_loop_exists(loop_id):
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.LOOP_NOT_FOUND,
                    f"Loop {loop_id} not found",
                    request_id=request_id,
                ),
            )
            return

        # Update detachment status in DB
        try:
            await d._persistence_manager.update_loop_metadata(
                loop_id,
                status="detached",
                detached_at=datetime.now(UTC).isoformat(),
            )
        except Exception as e:
            logger.warning("Failed to update metadata for detachment: %s", str(e))

        await d._session_manager.unsubscribe_loop(client_id, loop_id)

        # Send detach response
        await self._send_response(
            client_id,
            request_id,
            {"loop_id": loop_id, "success": True},
        )

    async def _handle_loop_new(self, client_id: Any, msg: dict[str, Any]) -> None:
        """Handle loop_new RPC request.

        Create fresh loop with new loop_id for new query/conversation. If the client
        provides a `workspace` field (e.g., user's CWD), validate it and record it
        as the loop's filesystem workspace. If client provides `user` field, store
        for workspace isolation (per-user workspace under `$SOOTHE_HOME/data/workspaces/`).

        Args:
            client_id: Client connection identifier.
            msg: Request message; may contain optional `workspace` and `user` fields.
        """
        from soothe.workspace import (
            resolve_loop_workspace,
            translate_client_path_to_container,
            validate_client_workspace,
        )
        from uuid_utils import uuid7

        d = self._daemon
        request_id = msg.get("request_id")
        is_ephemeral = bool(msg.get("is_ephemeral", False))

        mount = d._config.workspace_mount
        host_root = mount.host_root if mount and mount.is_configured else None
        container_root = mount.container_root if mount and mount.is_configured else None

        # Generate new loop_id
        loop_id = str(uuid7())

        # Workspace sync is a host-side capability driven through
        # TurnScopedWorkspaces; the daemon does not wire it.
        raw_workspace = msg.get("client_workspace") or msg.get("workspace")
        sync_source = msg.get("workspace_sync_source")

        if isinstance(sync_source, str) and sync_source.strip():
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.WORKSPACE_RESOLUTION_FAILED,
                    "workspace sync is not supported by the daemon (host-side capability)",
                    request_id=request_id,
                ),
            )
            return
        if isinstance(raw_workspace, str) and "://" in raw_workspace:
            scheme = raw_workspace.split("://", 1)[0].lower()
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.WORKSPACE_RESOLUTION_FAILED,
                    f"workspace URI schemes are not supported by the daemon: {scheme!r}",
                    request_id=request_id,
                ),
            )
            return

        # --- Resolve effective workspace ---
        client_workspace: str | None = None
        user: str | None = None
        client_workspace_id: str | None = None
        # Existing local-path resolution (RFC-621)
        if isinstance(raw_workspace, str) and raw_workspace.strip():
            try:
                resolved = validate_client_workspace(raw_workspace)
            except ValueError as e:
                logger.warning(
                    "[loop_new] Rejecting invalid client workspace %r: %s", raw_workspace, e
                )
            else:
                if resolved.exists():
                    client_workspace = str(resolved)
                    logger.info(
                        "[loop_new] Loop %s using client workspace: %s",
                        loop_id,
                        client_workspace,
                    )
                elif host_root is not None:
                    try:
                        translate_client_path_to_container(
                            resolved,
                            host_root=host_root,
                            container_root=container_root,
                        )
                    except ValueError as e:
                        logger.info(
                            "[loop_new] Loop %s ignoring client workspace (not under host_root): %s",
                            loop_id,
                            e,
                        )
                    else:
                        client_workspace = str(resolved)
                        logger.info(
                            "[loop_new] Loop %s using mapped client workspace: %s",
                            loop_id,
                            client_workspace,
                        )
                else:
                    logger.info(
                        "[loop_new] Loop %s ignoring client workspace (not on daemon host): %s",
                        loop_id,
                        resolved,
                    )

        # Extract user identity for workspace isolation
        user = None
        raw_user = msg.get("user_id") or msg.get("user")
        if isinstance(raw_user, str) and raw_user.strip():
            user = raw_user.strip()
            logger.info("[loop_new] Loop %s user identity: %s", loop_id, user)

        raw_client_ws_id = msg.get("client_workspace_id")
        if isinstance(raw_client_ws_id, str) and raw_client_ws_id.strip():
            client_workspace_id = raw_client_ws_id.strip()

        workspace_mapping: dict[str, str] | None = None
        if host_root is not None and container_root is not None:
            workspace_mapping = {
                "host_root": host_root,
                "container_root": container_root,
            }

        try:
            if client_workspace is not None and host_root is not None:
                effective_workspace = translate_client_path_to_container(
                    client_workspace,
                    host_root=host_root,
                    container_root=container_root,
                )
            else:
                effective_workspace = resolve_loop_workspace(
                    loop_id=loop_id,
                    client_workspace=client_workspace,
                    user_id=user,
                    client_workspace_id=client_workspace_id,
                    workspace_mapping=workspace_mapping,
                )
        except ValueError as e:
            if client_workspace is not None and host_root is not None:
                logger.warning("[loop_new] Loop %s workspace mount error: %s", loop_id, e)
                await d._send_client_message(
                    client_id,
                    build_error_response(
                        ErrorCode.WORKSPACE_RESOLUTION_FAILED,
                        str(e),
                        request_id=request_id,
                    ),
                )
                return
            logger.warning(
                "[loop_new] Loop %s workspace resolution failed (%s); using daemon workspace",
                loop_id,
                e,
            )
            from soothe.workspace import resolve_daemon_workspace

            effective_workspace = resolve_daemon_workspace()

        # Create loop directory (still needed for goals/ and working_memory/ subdirs)
        loop_dir = PersistenceDirectoryManager.get_loop_directory(loop_id)
        loop_dir.mkdir(parents=True, exist_ok=True)

        # Register loop in database
        await d._persistence_manager.register_loop(
            loop_id=loop_id,
            current_thread_id="",
            status="created",
        )

        # last_message_at is populated on first counter increment, not at creation,
        # so empty-loop GC can detect bootstrap-only loops via COALESCE(last_message_at, created_at).
        meta_updates: dict[str, Any] = {
            "is_ephemeral": is_ephemeral,
            "current_workspace": str(effective_workspace),
        }
        if client_workspace is not None:
            meta_updates["client_workspace"] = client_workspace
        if user is not None:
            meta_updates["user_id"] = user
        if client_workspace_id is not None:
            meta_updates["client_workspace_id"] = client_workspace_id
        if host_root is not None:
            meta_updates["workspace_mapping"] = {
                "host_root": host_root,
                "container_root": container_root,
            }
        await d._persistence_manager.update_loop_metadata(loop_id, **meta_updates)

        logger.info(
            "Created new loop %s (ephemeral=%s workspace=%s)",
            loop_id,
            is_ephemeral,
            effective_workspace,
        )

        # Send response
        result: dict[str, Any] = {
            "loop_id": loop_id,
            "success": True,
            "is_ephemeral": is_ephemeral,
        }
        if host_root is not None:
            result["workspace_mapping"] = {
                "host_root": host_root,
                "container_root": container_root,
                "client_workspace": client_workspace,
                "container_workspace": str(effective_workspace),
            }
        await self._send_response(client_id, request_id, result)

    async def _handle_daemon_info(self, client_id: Any, msg: dict[str, Any]) -> None:
        """Handle `daemon_info` RPC: daemon identity for client-side restart detection."""
        d = self._daemon
        await self._send_response(client_id, msg.get("request_id"), d.daemon_info())

    async def _handle_task_snapshot(self, client_id: Any, msg: dict[str, Any]) -> None:
        """Handle `task_snapshot` RPC: read-model projection of background work.

        Aggregates cron jobs and loop rows (never a source of truth); see
        `soothe_daemon.runtime.task_view.build_task_snapshot`.
        """
        from soothe_daemon.runtime.task_view import build_task_snapshot

        d = self._daemon
        try:
            limit = int(msg.get("limit") or 50)
        except (TypeError, ValueError):
            limit = 50
        snapshot = await build_task_snapshot(d, limit=limit)
        await self._send_response(client_id, msg.get("request_id"), snapshot)

    async def _handle_stream_resume(self, client_id: Any, msg: dict[str, Any]) -> None:
        """Handle `stream_resume` RPC: replay buffered frames after `last_seq`."""
        d = self._daemon
        request_id = msg.get("request_id")
        raw_loop_id = msg.get("loop_id")
        if not isinstance(raw_loop_id, str) or not raw_loop_id.strip():
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.INVALID_PARAMS,
                    "stream_resume requires non-empty string field: loop_id",
                    request_id=request_id,
                ),
            )
            return
        raw_last_seq = msg.get("last_seq")
        if not isinstance(raw_last_seq, int) or isinstance(raw_last_seq, bool) or raw_last_seq < 0:
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.INVALID_PARAMS,
                    "stream_resume requires non-negative integer field: last_seq",
                    request_id=request_id,
                ),
            )
            return
        engine = getattr(d, "_query_engine", None)
        if engine is None or not hasattr(engine, "stream_resume"):
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.DAEMON_STARTING,
                    "Query engine not ready",
                    request_id=request_id,
                ),
            )
            return
        result = engine.stream_resume(raw_loop_id, raw_last_seq)
        await self._send_response(client_id, request_id, result)

    async def _handle_loop_input(self, client_id: Any, msg: dict[str, Any]) -> None:
        """Handle loop_input RPC: authorize, then enqueue to the loop's isolated input queue."""
        d = self._daemon
        request_id = msg.get("request_id")
        loop_id = msg.get("loop_id")
        q_opts = _queue_options_from_daemon_message(msg)
        intent_hint_preview = q_opts.get("intent_hint")
        prompt_text = _coerce_loop_input_text(msg.get("content"))

        if not loop_id:
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.INVALID_REQUEST,
                    "loop_id is required",
                    request_id=request_id,
                ),
            )
            return

        raw_attachments = msg.get("attachments")
        if raw_attachments is not None:
            normalized_attachments, attachment_error = validate_and_normalize_image_attachments(
                raw_attachments
            )
            if attachment_error is not None:
                await d._send_client_message(
                    client_id,
                    build_error_response(
                        ErrorCode.INVALID_PARAMS,
                        attachment_error,
                        request_id=request_id,
                    ),
                )
                return
            attachments_for_queue = normalized_attachments or None
        else:
            attachments_for_queue = None

        has_response_schema = bool(q_opts.get("response_schema"))
        normalized_hint, hint_error = validate_and_normalize_intent_hint(
            intent_hint_preview,
            prompt_text=prompt_text,
            has_attachments=bool(attachments_for_queue),
            has_response_schema=has_response_schema,
        )
        if hint_error is not None:
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.INVALID_REQUEST,
                    hint_error,
                    request_id=request_id,
                ),
            )
            return
        if normalized_hint is not None:
            q_opts["intent_hint"] = normalized_hint

        normalized_scope, scope_error = validate_and_normalize_intake_scope(
            q_opts.get("intake_scope"),
            intent_hint=q_opts.get("intent_hint"),
        )
        if scope_error is not None:
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.INVALID_REQUEST,
                    scope_error,
                    request_id=request_id,
                ),
            )
            return
        q_opts["intake_scope"] = normalized_scope

        if not await self._ensure_loop_exists(loop_id):
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.LOOP_NOT_FOUND,
                    f"Loop {loop_id} not found",
                    request_id=request_id,
                ),
            )
            return

        session = await d._session_manager.get_session(client_id)
        if not session or loop_id not in session.subscriptions:
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.LOOP_NOT_SUBSCRIBED,
                    "loop_subscribe required before loop_input",
                    request_id=request_id,
                ),
            )
            return

        response_schema = q_opts.get("response_schema")
        if response_schema is not None:
            try:
                from soothe_nano.llm.schema_wire import validate_response_schema

                q_opts["response_schema"] = validate_response_schema(response_schema)
            except ValueError as exc:
                await d._send_client_message(
                    client_id,
                    build_error_response(
                        ErrorCode.INVALID_REQUEST,
                        str(exc),
                        request_id=request_id,
                    ),
                )
                return

        text_for_queue = prompt_text if prompt_text is not None else ""
        logger.info(
            "Queueing input for loop %s: %s",
            loop_id,
            preview_first(text_for_queue, 50),
        )

        queue_payload: dict[str, Any] = {
            "type": "input",
            "text": text_for_queue,
            "client_id": client_id,
            **q_opts,
        }
        if attachments_for_queue:
            queue_payload["attachments"] = attachments_for_queue

        await d._loop_input_dispatcher.enqueue(loop_id, queue_payload)

        try:
            await d._persistence_manager.increment_loop_message_count(loop_id, human=1)
        except Exception:
            logger.warning(
                "Failed to increment human_message_count for loop %s", loop_id, exc_info=True
            )

        await self._send_response(
            client_id,
            request_id,
            {"loop_id": loop_id, "success": True},
        )

    async def _handle_loop_messages(self, client_id: Any, msg: dict[str, Any]) -> None:
        """Return persisted conversation / activity rows for a loop.

        Resolves the loop's bound LangGraph checkpoint id from metadata, then reads
        ThreadAuditLogger rows via the runner (same storage as `get_persisted_thread_messages`).
        """
        d = self._daemon
        request_id = msg.get("request_id")
        loop_id = msg.get("loop_id")
        limit = msg.get("limit", 100)
        offset = msg.get("offset", 0)
        include_events = bool(msg.get("include_events", False))

        try:
            lim = int(limit) if isinstance(limit, (int, str)) else 100
        except (TypeError, ValueError):
            lim = 100
        lim = max(1, min(lim, _LOOP_MESSAGES_LIMIT_MAX))
        try:
            off = int(offset) if isinstance(offset, (int, str)) else 0
        except (TypeError, ValueError):
            off = 0

        runner = d._runner
        if runner is None:
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.RUNNER_UNAVAILABLE,
                    "Daemon runner not initialized",
                    request_id=request_id,
                ),
            )
            return

        if not loop_id:
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.INVALID_REQUEST,
                    "loop_id required",
                    request_id=request_id,
                ),
            )
            return

        try:
            from soothe_daemon.runtime.loop_dispatcher import bind_execution_thread_for_loop

            checkpoint_thread_id = await bind_execution_thread_for_loop(d, str(loop_id))
        except Exception as exc:
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.LOOP_CONTEXT_ERROR,
                    str(exc),
                    request_id=request_id,
                ),
            )
            return

        rows = await runner.get_persisted_thread_messages(
            checkpoint_thread_id,
            limit=lim,
            offset=off,
            include_events=include_events,
        )
        serialized: list[Any] = []
        for r in rows:
            if hasattr(r, "model_dump"):
                serialized.append(_serialize_for_json(r.model_dump(mode="json")))
            elif isinstance(r, dict):
                serialized.append(_serialize_for_json(r))
            else:
                serialized.append(_serialize_for_json(r))

        await self._send_response(
            client_id,
            request_id,
            {"messages": serialized},
        )

    async def _handle_loop_state_get(self, client_id: Any, msg: dict[str, Any]) -> None:
        """Return LangGraph channel values for the loop's bound checkpoint thread."""
        d = self._daemon
        request_id = msg.get("request_id")
        loop_id = msg.get("loop_id")
        if not loop_id:
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.INVALID_REQUEST,
                    "loop_id required",
                    request_id=request_id,
                ),
            )
            return

        runner = d._runner
        if runner is None:
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.RUNNER_UNAVAILABLE,
                    "Daemon runner not initialized",
                    request_id=request_id,
                ),
            )
            return

        try:
            from soothe_daemon.runtime.loop_dispatcher import bind_execution_thread_for_loop

            checkpoint_thread_id = await bind_execution_thread_for_loop(d, str(loop_id))
            values = await runner.get_thread_state_values(checkpoint_thread_id)
        except Exception as exc:
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.LOOP_STATE_ERROR,
                    str(exc),
                    request_id=request_id,
                ),
            )
            return

        await self._send_response(
            client_id,
            request_id,
            {"values": _serialize_for_json(values)},
        )

    async def _handle_loop_state_update(self, client_id: Any, msg: dict[str, Any]) -> None:
        """Apply partial checkpoint values for the loop's bound checkpoint thread."""
        d = self._daemon
        request_id = msg.get("request_id")
        loop_id = msg.get("loop_id")
        raw_values = msg.get("values")
        if not loop_id or not isinstance(raw_values, dict):
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.INVALID_REQUEST,
                    "loop_id and values dict required",
                    request_id=request_id,
                ),
            )
            return

        runner = d._runner
        if runner is None:
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.RUNNER_UNAVAILABLE,
                    "Daemon runner not initialized",
                    request_id=request_id,
                ),
            )
            return

        raw_as_node = msg.get("as_node")
        as_node = str(raw_as_node) if isinstance(raw_as_node, str) and raw_as_node else None

        try:
            from soothe_daemon.runtime.loop_dispatcher import bind_execution_thread_for_loop

            checkpoint_thread_id = await bind_execution_thread_for_loop(d, str(loop_id))
            kwargs: dict[str, Any] = {}
            if as_node is not None:
                kwargs["as_node"] = as_node
            await runner.update_thread_state_values(
                checkpoint_thread_id, dict(raw_values), **kwargs
            )
        except Exception as exc:
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.LOOP_STATE_ERROR,
                    str(exc),
                    request_id=request_id,
                ),
            )
            return

        await self._send_response(
            client_id,
            request_id,
            {"success": True},
        )

    async def _handle_loop_set_clarification_mode(
        self,
        client_id: Any,
        msg: dict[str, Any],
    ) -> None:
        """Hot-swap the agent mode on a running goal.

        Forwards `mode` + optional `interaction_mode` (bypass) to the active
        loop runner. Only agent sub-modes are hot-swappable; `plan`/`ask` are
        rejected here. Returns `{"applied": False}` when no goal is running or
        the backend doesn't support hot-swap yet (process_pool / ray).
        """
        d = self._daemon
        request_id = msg.get("request_id")
        loop_id = msg.get("loop_id")
        raw_mode = msg.get("mode")
        if not loop_id:
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.INVALID_REQUEST,
                    "loop_id is required",
                    request_id=request_id,
                ),
            )
            return
        if isinstance(raw_mode, str):
            mode = raw_mode.strip().lower()
        else:
            mode = ""
        if mode not in ("auto", "manual"):
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.INVALID_PARAMS,
                    f"mode must be 'auto' or 'manual', got: {raw_mode!r}",
                    request_id=request_id,
                ),
            )
            return
        raw_interaction = msg.get("interaction_mode")
        if raw_interaction is None or (isinstance(raw_interaction, str) and raw_interaction == ""):
            interaction_mode: str | None = None
        elif isinstance(raw_interaction, str):
            interaction_mode = raw_interaction.strip().lower()
        else:
            interaction_mode = ""
        if interaction_mode not in (None, "bypass"):
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.INVALID_PARAMS,
                    "interaction_mode must be 'bypass' or omitted; "
                    "'plan'/'ask' apply on the next turn, not as a hot-swap",
                    request_id=request_id,
                ),
            )
            return

        qe = d._query_engine
        active = qe._active_runners.get(loop_id) if qe is not None else None
        if active is None:
            await self._send_response(client_id, request_id, {"applied": False})
            return

        try:
            applied = await active.runner.set_clarification_mode(
                mode,
                interaction_mode=interaction_mode,
            )
        except Exception as exc:
            logger.warning(
                "[loop_set_clarification_mode] runner call failed for loop=%s: %s",
                loop_id,
                exc,
            )
            await self._send_response(client_id, request_id, {"applied": False})
            return

        await self._send_response(client_id, request_id, {"applied": applied})

    async def _handle_loop_follow_on(self, client_id: Any, msg: dict[str, Any]) -> None:
        """Follow-on handoff control signal (confirm / dismiss) — never a turn.

        Validates the wire shape and enqueues a durable dispatcher entry; the
        loop worker's control-plane branch consumes it without binding a
        checkpoint or broadcasting ``running``. Fire-and-forget: no response
        frame is sent on success, only an error for a malformed payload.
        """
        d = self._daemon
        request_id = msg.get("request_id")
        loop_id = str(msg.get("loop_id") or "").strip()
        action = str(msg.get("action") or "").strip()
        follow_on_id = str(msg.get("follow_on_id") or "").strip()
        if not loop_id or action not in ("confirm", "dismiss") or not follow_on_id:
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.INVALID_REQUEST,
                    "loop_id, follow_on_id and action (confirm|dismiss) required",
                    request_id=request_id,
                ),
            )
            return
        as_mode = str(msg.get("as_mode") or "agent").strip()
        if as_mode not in ("agent", "plan"):
            as_mode = "agent"
        await d._loop_input_dispatcher.enqueue(
            loop_id,
            {
                "type": f"follow_on_{action}",
                "follow_on_id": follow_on_id,
                "as_mode": as_mode,
                "client_id": client_id,
            },
        )

    async def _handle_loop_history_fetch(self, client_id: Any, msg: dict[str, Any]) -> None:
        """Return goal display snapshots plus live card tail."""
        d = self._daemon
        request_id = msg.get("request_id")
        loop_id = msg.get("loop_id")

        if not loop_id:
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.INVALID_REQUEST,
                    "loop_id required",
                    request_id=request_id,
                ),
            )
            return

        card_manager = getattr(d, "_card_manager", None)
        if card_manager is None:
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.CARD_MANAGER_UNAVAILABLE,
                    "Daemon card manager not initialized",
                    request_id=request_id,
                ),
            )
            return

        try:
            loop_id_str = str(loop_id)
            loop_meta = await d._persistence_manager.get_loop_metadata(loop_id_str)
            loop_status = str((loop_meta or {}).get("status") or "")
            payload = await card_manager.fetch_loop_history(
                loop_id_str,
                loop_status=loop_status,
            )
            context_tokens = await self._read_loop_token_total(loop_id_str)
            payload["context_tokens"] = context_tokens
            # Unified goal follow-on: surface the parked user-confirmed
            # handoff so a reconnecting client re-mounts the follow-up bar.
            parked = getattr(d, "_pending_follow_ons", {}).get(loop_id_str)
            if isinstance(parked, dict) and parked:
                payload["pending_follow_on"] = parked
        except Exception as exc:
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.CARDS_FETCH_FAILED,
                    str(exc),
                    request_id=request_id,
                ),
            )
            return

        await self._send_response(client_id, request_id, payload)

    async def _read_loop_token_total(self, loop_id: str) -> int:
        """Best-effort loop token total for TUI resume.

        Reads the authoritative `total_tokens_used` persisted by StrangeLoop
        into loop metadata during checkpoint saves.
        """
        d = self._daemon
        try:
            metadata = await d._persistence_manager.get_loop_metadata(loop_id)
            if isinstance(metadata, dict):
                raw_meta = metadata.get("total_tokens_used")
                if isinstance(raw_meta, int) and raw_meta >= 0:
                    return raw_meta
        except Exception:
            logger.debug(
                "Failed to read loop metadata tokens for loop %s",
                loop_id,
                exc_info=True,
            )
        return 0

    async def _handle_loop_execution_state_fetch(self, client_id: Any, msg: dict[str, Any]) -> None:
        """Return focused execution-progress snapshot: plan, step_index, iteration, status.

        Lighter than `loop_state_get` (which returns the full channel-value
        dict). This RPC extracts the four fields a client needs to render a
        progress indicator from two sources:

        * `iteration` / `status` — from the loop metadata
        `execution_checkpoint` blob (the authoritative persisted values).
        * `plan` / `step_index` — best-effort from the bound checkpoint
        thread's graph channel values (`current_decision` /
        `previous_plan` / `completed_step_ids`).
        * `found` — whether a loop metadata row exists, so callers can tell an
        unknown `loop_id` apart from a real loop whose status defaults to
        `idle`.
        """
        d = self._daemon
        request_id = msg.get("request_id")
        loop_id = msg.get("loop_id")
        if not loop_id:
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.INVALID_REQUEST,
                    "loop_id required",
                    request_id=request_id,
                ),
            )
            return

        loop_id_str = str(loop_id)

        # --- iteration + status: from execution_checkpoint metadata blob ----
        iteration: int = 0
        loop_status: str = "idle"
        try:
            metadata = await d._persistence_manager.get_loop_metadata(loop_id_str)
        except Exception as exc:
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.LOOP_EXECUTION_STATE_ERROR,
                    str(exc),
                    request_id=request_id,
                ),
            )
            return

        found = isinstance(metadata, dict)
        if isinstance(metadata, dict):
            # iteration comes from the execution_checkpoint blob; status from
            # the loop metadata row (authoritative, same field loop_get surfaces).
            exec_cp = metadata.get("execution_checkpoint")
            if isinstance(exec_cp, dict):
                raw_iter = exec_cp.get("iteration")
                if isinstance(raw_iter, (int, float)) and raw_iter >= 0:
                    iteration = int(raw_iter)
                # Fall back to execution_checkpoint status only when the
                # metadata-level status is absent (e.g. legacy/pre-5.0 row).
                raw_exec_status = exec_cp.get("status")
                if isinstance(raw_exec_status, str) and raw_exec_status.strip():
                    loop_status = raw_exec_status.strip()
            meta_status = metadata.get("status")
            if isinstance(meta_status, str) and meta_status.strip():
                loop_status = meta_status.strip()

        # --- plan + step_index: best-effort from graph channel values --------
        plan: Any = None
        step_index: int = 0
        runner = d._runner
        if runner is not None:
            try:
                from soothe_daemon.runtime.loop_dispatcher import (
                    bind_execution_thread_for_loop,
                )

                checkpoint_thread_id = await bind_execution_thread_for_loop(d, loop_id_str)
                values = await runner.get_thread_state_values(checkpoint_thread_id)
            except Exception:
                logger.debug(
                    "execution_state_fetch: thread values read failed for %s",
                    loop_id_str,
                    exc_info=True,
                )
                values = {}

            # Prefer the in-flight decision; fall back to previous_plan.
            decision = values.get("current_decision")
            if decision is not None:
                plan = _serialize_for_json(decision)
            else:
                prev_plan = values.get("previous_plan")
                if prev_plan is not None:
                    plan = _serialize_for_json(prev_plan)

            # step_index = number of completed steps within the current plan.
            completed = values.get("completed_step_ids")
            if isinstance(completed, (list, tuple, set)):
                step_index = len(completed)

        # Active-runner signal so clients can distinguish a loop whose
        # `status` is still `"running"` in metadata (lagging the 5-minute
        # reconciliation) from one with a live runner task actually bound now.
        # Mirrors the reconciliation's `_active_stream_loop_ids` / query
        # engine `_active_runners` checks (server/core.py:1299,
        # runtime/auto_resume.py:_loop_has_active_runner).
        active_runner = False
        try:
            from soothe_daemon.runtime.auto_resume import _loop_has_active_runner

            active_runner = _loop_has_active_runner(d, loop_id_str)
        except Exception:
            logger.debug(
                "execution_state_fetch: active_runner probe failed for %s",
                loop_id_str,
                exc_info=True,
            )

        payload = _serialize_for_json(
            {
                "loop_id": loop_id_str,
                "plan": plan,
                "step_index": step_index,
                "iteration": iteration,
                "status": loop_status,
                "active_runner": active_runner,
                "found": found,
            }
        )
        await self._send_response(client_id, request_id, payload)

    # ---------------------------------------------------------------------------
    # RFC-228: Job IPC Handlers (loop-native path only)
    # ---------------------------------------------------------------------------
    async def _handle_job_create(self, client_id: Any, msg: dict[str, Any]) -> None:
        """Handle job_create RPC request.

        Forwards the goal through the loop-native submission path
        (loop_input dispatcher) with `autopilot_rail_id=rail_id` so
        `StrangeLoop.run_with_progress` binds a `LoopRailInterpreter`.
        `rail_id` is required — the legacy AutopilotService fallback was
        removed with the autopilot dependency.

        Args:
            client_id: Client connection identifier.
            msg: Request with goal (required), rail_id (required),
            verification_rules (optional), workspace (optional), request_id.
        """
        d = self._daemon
        request_id = msg.get("request_id")
        goal_text = msg.get("goal")
        rail_id = msg.get("rail_id")

        if not isinstance(goal_text, str) or not goal_text.strip():
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.INVALID_REQUEST,
                    "goal (non-empty string) is required",
                    request_id=request_id,
                ),
            )
            return

        if not (isinstance(rail_id, str) and rail_id.strip()):
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.INVALID_REQUEST,
                    "rail_id is required (loop-native submission path)",
                    request_id=request_id,
                ),
            )
            return

        # Route through the normal loop submission path so
        # run_with_progress(autopilot_rail_id=rail_id) binds the rail
        # interpreter.
        await self._forward_rail_goal_to_loop(
            client_id,
            goal_text=goal_text.strip(),
            rail_id=rail_id.strip(),
            workspace=msg.get("workspace"),
            request_id=request_id,
        )

    async def _forward_rail_goal_to_loop(
        self,
        client_id: Any,
        *,
        goal_text: str,
        rail_id: str,
        workspace: Any,
        request_id: str | None,
    ) -> None:
        """Forward a rail-scoped goal through the normal loop submission path.

        Creates a fresh loop, subscribes the client, and enqueues a
        `loop_input` carrying `autopilot_rail_id` so the daemon's
        `run_query` → `LoopRunRequest` → `StrangeLoop.run_with_progress`
        path binds a `LoopRailInterpreter` for this goal — bypassing
        `AutopilotService.submit_task()`.

        Args:
            client_id: Client connection identifier.
            goal_text: Stripped goal description.
            rail_id: Builtin rail id to bind.
            workspace: Optional raw client workspace hint.
            request_id: RPC correlation id for the response.
        """
        d = self._daemon
        from uuid_utils import uuid7

        loop_id = str(uuid7())

        # Resolve workspace (same logic as _handle_loop_new, simplified).
        client_workspace: str | None = None
        if isinstance(workspace, str) and workspace.strip():
            try:
                from soothe.workspace import validate_client_workspace

                resolved = validate_client_workspace(workspace.strip())
                if resolved.exists():
                    client_workspace = str(resolved)
            except (ValueError, OSError):
                pass

        # Create the loop via the persistence manager (mirrors _handle_loop_new).
        from soothe.workspace import resolve_loop_workspace

        try:
            effective_workspace = resolve_loop_workspace(
                loop_id=loop_id,
                client_workspace=client_workspace,
            )
        except ValueError:
            from soothe.workspace import resolve_daemon_workspace

            effective_workspace = resolve_daemon_workspace()

        from soothe.sloop.checkpoints.directory_manager import (
            PersistenceDirectoryManager,
        )

        loop_dir = PersistenceDirectoryManager.get_loop_directory(loop_id)
        loop_dir.mkdir(parents=True, exist_ok=True)

        await d._persistence_manager.register_loop(
            loop_id=loop_id,
            current_thread_id="",
            status="created",
        )
        await d._persistence_manager.update_loop_metadata(
            loop_id,
            current_workspace=str(effective_workspace),
            **({"client_workspace": client_workspace} if client_workspace else {}),
        )

        # Subscribe the client to the new loop so it receives stream events.
        await d._session_manager.subscribe_loop(
            client_id,
            loop_id,
            stream_delivery="adaptive",
            wire_tier="full",
            subscription_id=request_id,
        )

        # Enqueue the goal as a loop_input with autopilot_rail_id. The
        # LoopInputDispatcher worker calls _process_loop_input_message →
        # run_query(autopilot_rail_id=…) → LoopRunRequest → run_with_progress.
        queue_payload: dict[str, Any] = {
            "type": "input",
            "text": goal_text,
            "client_id": client_id,
            "autopilot_rail_id": rail_id,
        }
        await d._loop_input_dispatcher.enqueue(loop_id, queue_payload)

        try:
            await d._persistence_manager.increment_loop_message_count(loop_id, human=1)
        except Exception:
            logger.warning(
                "Failed to increment human_message_count for loop %s",
                loop_id,
                exc_info=True,
            )

        await self._send_response(
            client_id,
            request_id,
            {"loop_id": loop_id, "rail_id": rail_id, "status": "submitted"},
        )
        logger.info(
            "[JobCreate] Forwarded rail goal to loop %s (rail=%s): %s",
            loop_id,
            rail_id,
            goal_text[:50],
        )

    async def _handle_job_status(self, client_id: Any, msg: dict[str, Any]) -> None:
        """Handle job_status RPC request.

        The AutopilotService-backed DAG status path was removed with the
        autopilot dependency. This handler now returns a service-unavailable
        error; job state should be queried via the loop-native RPCs
        (`loop_get` / `loop_state_get`) on the loop id returned by
        `job_create`.

        Args:
            client_id: Client connection identifier.
            msg: Request with job_id (required), request_id.
        """
        d = self._daemon
        request_id = msg.get("request_id")
        job_id = msg.get("job_id")

        if not isinstance(job_id, str) or not job_id.strip():
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.INVALID_REQUEST,
                    "job_id is required",
                    request_id=request_id,
                ),
            )
            return

        await d._send_client_message(
            client_id,
            build_error_response(
                ErrorCode.AUTOPILOT_NOT_READY,
                "Job status query requires the legacy AutopilotService DAG "
                "path, which has been removed. Query the loop returned by "
                "job_create via loop_get / loop_state_get instead.",
                request_id=request_id,
            ),
        )

    async def _handle_job_pause(self, client_id: Any, msg: dict[str, Any]) -> None:
        """Handle job_pause RPC request.

        The AutopilotService-backed pause path was removed with the autopilot
        dependency. Returns a service-unavailable error.

        Args:
            client_id: Client connection identifier.
            msg: Request with job_id (required), request_id.
        """
        d = self._daemon
        request_id = msg.get("request_id")
        job_id = msg.get("job_id")

        if not isinstance(job_id, str) or not job_id.strip():
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.INVALID_REQUEST,
                    "job_id is required",
                    request_id=request_id,
                ),
            )
            return

        await d._send_client_message(
            client_id,
            build_error_response(
                ErrorCode.AUTOPILOT_NOT_READY,
                "Job pause requires the legacy AutopilotService DAG path, which has been removed.",
                request_id=request_id,
            ),
        )

    async def _handle_job_resume(self, client_id: Any, msg: dict[str, Any]) -> None:
        """Handle job_resume RPC request.

        The AutopilotService-backed resume path was removed with the autopilot
        dependency. Returns a service-unavailable error.

        Args:
            client_id: Client connection identifier.
            msg: Request with job_id (required), request_id.
        """
        d = self._daemon
        request_id = msg.get("request_id")
        job_id = msg.get("job_id")

        if not isinstance(job_id, str) or not job_id.strip():
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.INVALID_REQUEST,
                    "job_id is required",
                    request_id=request_id,
                ),
            )
            return

        await d._send_client_message(
            client_id,
            build_error_response(
                ErrorCode.AUTOPILOT_NOT_READY,
                "Job resume requires the legacy AutopilotService DAG path, which has been removed.",
                request_id=request_id,
            ),
        )

    async def _handle_job_cancel(self, client_id: Any, msg: dict[str, Any]) -> None:
        """Handle job_cancel RPC request.

        The AutopilotService-backed cancel path was removed with the autopilot
        dependency. Returns a service-unavailable error.

        Args:
            client_id: Client connection identifier.
            msg: Request with job_id (required), request_id.
        """
        d = self._daemon
        request_id = msg.get("request_id")
        job_id = msg.get("job_id")

        if not isinstance(job_id, str) or not job_id.strip():
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.INVALID_REQUEST,
                    "job_id is required",
                    request_id=request_id,
                ),
            )
            return

        await d._send_client_message(
            client_id,
            build_error_response(
                ErrorCode.AUTOPILOT_NOT_READY,
                "Job cancel requires the legacy AutopilotService DAG path, which has been removed.",
                request_id=request_id,
            ),
        )

    async def _handle_job_dag(self, client_id: Any, msg: dict[str, Any]) -> None:
        """Handle job_dag RPC request.

        The AutopilotService-backed DAG snapshot path was removed with the
        autopilot dependency. Returns a service-unavailable error.

        Args:
            client_id: Client connection identifier.
            msg: Request with job_id (required), request_id.
        """
        d = self._daemon
        request_id = msg.get("request_id")
        job_id = msg.get("job_id")

        if not isinstance(job_id, str) or not job_id.strip():
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.INVALID_REQUEST,
                    "job_id is required",
                    request_id=request_id,
                ),
            )
            return

        await d._send_client_message(
            client_id,
            build_error_response(
                ErrorCode.AUTOPILOT_NOT_READY,
                "Job DAG snapshot requires the legacy AutopilotService DAG "
                "path, which has been removed.",
                request_id=request_id,
            ),
        )

    async def _handle_job_guidance(self, client_id: Any, msg: dict[str, Any]) -> None:
        """Handle job_guidance RPC request.

        The AutopilotService-backed guidance absorption path was removed with
        the autopilot dependency. Returns a service-unavailable error.

        Args:
            client_id: Client connection identifier.
            msg: Request with job_id, goal_id (optional), content, request_id.
        """
        d = self._daemon
        request_id = msg.get("request_id")
        job_id = msg.get("job_id")
        content = msg.get("content")

        if not isinstance(job_id, str) or not job_id.strip():
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.INVALID_REQUEST,
                    "job_id is required",
                    request_id=request_id,
                ),
            )
            return

        if not isinstance(content, str) or not content.strip():
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.INVALID_REQUEST,
                    "content (non-empty string) is required",
                    request_id=request_id,
                ),
            )
            return

        await d._send_client_message(
            client_id,
            build_error_response(
                ErrorCode.AUTOPILOT_NOT_READY,
                "Job guidance absorption requires the legacy "
                "AutopilotService intake path, which has been removed.",
                request_id=request_id,
            ),
        )

    # -- Cron RPC handlers (RFC-229) ---------------------------------------------

    async def _require_cron_service(self, client_id: Any, request_id: str | None) -> Any | None:
        """Return CronService if available, else send error response and return None.

        Args:
            client_id: Client connection identifier.
            request_id: Request correlation id.

        Returns:
            CronService instance or None if unavailable.
        """
        d = self._daemon
        service = getattr(d, "_cron_service", None)
        if service is None:
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.AUTOPILOT_NOT_READY,
                    "Cron service not initialized",
                    request_id=request_id,
                ),
            )
            return None
        return service

    async def _handle_cron_add(self, client_id: Any, msg: dict[str, Any]) -> None:
        """Handle cron_add RPC request.

        Create a scheduled job from natural language input.

        Args:
            client_id: Client connection identifier.
            msg: Request with text (required), priority (optional), request_id.
        """
        d = self._daemon
        request_id = msg.get("request_id")
        text = msg.get("text")
        priority = msg.get("priority")

        if not isinstance(text, str) or not text.strip():
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.INVALID_REQUEST,
                    "text (non-empty string) is required",
                    request_id=request_id,
                ),
            )
            return

        service = await self._require_cron_service(client_id, request_id)
        if service is None:
            return

        # Default user for daemon (single-user mode)
        from soothe_daemon.cron.extraction import AutopilotDisabledError
        from soothe_daemon.cron.models import DEFAULT_CRON_USER_ID, DuplicateCronJobError

        user_id = DEFAULT_CRON_USER_ID

        # Create job via CronService
        try:
            job = await service.add_job(text.strip(), user_id, priority=priority)
        except AutopilotDisabledError as exc:
            logger.warning("[CronAdd] Rejected: %s", exc.message)
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.AUTOPILOT_NOT_READY,
                    exc.message,
                    request_id=request_id,
                ),
            )
            return
        except DuplicateCronJobError as exc:
            job = exc.existing_job
            logger.info("[CronAdd] Duplicate rejected, returning existing job %s", job.id)
            await self._send_response(
                client_id,
                request_id,
                {
                    "job_id": job.id,
                    "description": job.description,
                    "schedule_kind": job.schedule_kind.value,
                    "schedule_value": job.schedule_value,
                    "next_run": job.next_run.isoformat() if job.next_run else None,
                    "status": job.status.value,
                    "priority": job.priority,
                    "duplicate": True,
                },
            )
            return
        except Exception as exc:
            logger.error("[CronAdd] Failed to create job: %s", exc, exc_info=True)
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.INTERNAL_ERROR,
                    str(exc),
                    request_id=request_id,
                ),
            )
            return

        await self._send_response(
            client_id,
            request_id,
            {
                "job_id": job.id,
                "description": job.description,
                "schedule_kind": job.schedule_kind.value,
                "schedule_value": job.schedule_value,
                "next_run": job.next_run.isoformat() if job.next_run else None,
                "status": job.status.value,
                "priority": job.priority,
            },
        )
        logger.info("[CronAdd] Created cron job %s: %s", job.id, job.description[:50])

    async def _handle_cron_list(self, client_id: Any, msg: dict[str, Any]) -> None:
        """Handle cron_list RPC request.

        List scheduled jobs for the user.

        Args:
            client_id: Client connection identifier.
            msg: Request with status (optional filter), request_id.
        """
        request_id = msg.get("request_id")
        status_filter = msg.get("status")

        service = await self._require_cron_service(client_id, request_id)
        if service is None:
            return

        from soothe_daemon.cron.models import DEFAULT_CRON_USER_ID

        user_id = DEFAULT_CRON_USER_ID

        # List jobs via CronService
        jobs = await service.list_jobs(user_id, status=status_filter)

        jobs_data = [
            {
                "id": job.id,
                "description": job.description,
                "schedule_kind": job.schedule_kind.value,
                "next_run": job.next_run.isoformat() if job.next_run else None,
                "status": job.status.value,
                "priority": job.priority,
            }
            for job in jobs
        ]

        await self._send_response(client_id, request_id, {"jobs": jobs_data})

    async def _handle_cron_show(self, client_id: Any, msg: dict[str, Any]) -> None:
        """Handle cron_show RPC request.

        Get details for a specific scheduled job.

        Args:
            client_id: Client connection identifier.
            msg: Request with job_id (required), request_id.
        """
        d = self._daemon
        request_id = msg.get("request_id")
        job_id = msg.get("job_id")

        if not isinstance(job_id, str) or not job_id.strip():
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.INVALID_REQUEST,
                    "job_id is required",
                    request_id=request_id,
                ),
            )
            return

        service = await self._require_cron_service(client_id, request_id)
        if service is None:
            return

        from soothe_daemon.cron.models import DEFAULT_CRON_USER_ID

        user_id = DEFAULT_CRON_USER_ID

        # Get job via CronService
        job = await service.show_job(job_id.strip(), user_id)
        if job is None:
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.JOB_NOT_FOUND,
                    f"Cron job {job_id} not found",
                    request_id=request_id,
                ),
            )
            return

        await self._send_response(
            client_id,
            request_id,
            {
                "job_id": job.id,
                "description": job.description,
                "schedule_kind": job.schedule_kind.value,
                "schedule_value": job.schedule_value,
                "end_condition": job.end_condition,
                "next_run": job.next_run.isoformat() if job.next_run else None,
                "status": job.status.value,
                "priority": job.priority,
                "created_at": job.created_at.isoformat() if job.created_at else None,
            },
        )

    async def _handle_cron_cancel(self, client_id: Any, msg: dict[str, Any]) -> None:
        """Handle cron_cancel RPC request.

        Cancel a scheduled job.

        Args:
            client_id: Client connection identifier.
            msg: Request with job_id (required), request_id.
        """
        d = self._daemon
        request_id = msg.get("request_id")
        job_id = msg.get("job_id")

        if not isinstance(job_id, str) or not job_id.strip():
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.INVALID_REQUEST,
                    "job_id is required",
                    request_id=request_id,
                ),
            )
            return

        service = await self._require_cron_service(client_id, request_id)
        if service is None:
            return

        from soothe_daemon.cron.models import DEFAULT_CRON_USER_ID

        user_id = DEFAULT_CRON_USER_ID

        # Cancel job via CronService
        cancelled = await service.cancel_job(job_id.strip(), user_id)
        if not cancelled:
            await d._send_client_message(
                client_id,
                build_error_response(
                    ErrorCode.JOB_NOT_FOUND,
                    f"Cron job {job_id} not found or cannot be cancelled",
                    request_id=request_id,
                ),
            )
            return

        await self._send_response(
            client_id,
            request_id,
            {"job_id": job_id.strip(), "cancelled": True},
        )
        logger.info("[CronCancel] Cancelled cron job %s", job_id)
