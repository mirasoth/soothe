"""Channel manager for coordinating all communication channels."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import inspect
import logging
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI

from soothe_daemon.channels.message import ChannelMessage
from soothe_daemon.config import SootheDaemonConfig
from soothe_daemon.event import EventBus, loop_event_topic
from soothe_daemon.runtime.loop_dispatcher import LoopInputMessage

logger = logging.getLogger(__name__)

# Retry delays for message sending (exponential backoff: 1s, 2s, 4s)
_SEND_RETRY_DELAYS = (1, 2, 4)

# Loop ids derived from untrusted channel identifiers become filesystem
# directory names and routing keys; only a safe charset is accepted.
_LOOP_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_:.@-]{0,200}$")

# Per-conversation delta buffer cap for non-streaming channels. A stream that
# never ends would otherwise grow the buffer without bound.
_STREAM_BUFFER_MAX_ITEMS = 500


class ChannelManager:
    """Manages channels, routes inbound messages, and dispatches outbound events."""

    def __init__(
        self,
        config: SootheDaemonConfig,
        event_bus: EventBus,
        runner: Any | None = None,
        soothe_config: Any | None = None,
        session_manager: Any | None = None,
        cron_service: Any | None = None,
        memory_profiler: Any | None = None,
        loop_input_dispatcher: Any | None = None,
        persistence_manager: Any | None = None,
    ) -> None:
        """Initialize channel manager."""
        self._config = config
        self._event_bus = event_bus
        self._runner = runner
        self._soothe_config = soothe_config
        self._session_manager = session_manager
        self._cron_service = cron_service
        self._memory_profiler = memory_profiler
        # Loop-native submission (RFC-229): channels submit user turns here,
        # since publishing a ChannelMessageReceived event runs nothing.
        self._loop_input_dispatcher = loop_input_dispatcher
        self._persistence_manager = persistence_manager

        # Channel instances
        self._channels: dict[str, Any] = {}  # name → Channel instance

        # Identity mapping (RFC-620 §4)
        self._loop_to_channel: dict[str, tuple[str, str]] = {}  # loop_id → (channel, chat_id)
        self._channel_to_loop: dict[tuple[str, str], str] = {}  # (channel, chat_id) → loop_id

        # Streaming state
        self._stream_buffers: dict[
            tuple[str, str], list[Any]
        ] = {}  # (channel, chat_id) → delta list (capped, FIFO eviction)

        # Outbound dispatch
        self._outbound_task: asyncio.Task[None] | None = None
        self._started = False

        # Unified ASGI app (when WS + HTTP both enabled)
        self._unified_app: FastAPI | None = None
        self._unified_server: uvicorn.Server | None = None
        self._unified_serve_task: asyncio.Task[None] | None = None
        self._acp_ws_enabled: bool = False

        # Message handler wired before start_all(); channels read it from manager state.
        self._message_handler: Callable[[str, dict[str, Any]], None] | None = None
        self._handshake_callback: Callable[[Any], list[dict[str, Any]]] | None = None

    def set_message_handler(self, handler: Callable[[str, dict[str, Any]], None]) -> None:
        """Set the unified message handler for all channels.

        Args:
            handler: Callback to handle incoming messages from any channel.
            Takes (client_id, message) as arguments.
        """
        self._message_handler = handler

    def set_handshake_callback(self, callback: Callable[[Any], list[dict[str, Any]]]) -> None:
        """Set the handshake callback for initial client messages.

        Args:
            callback: Callback to generate initial handshake messages.
        """
        self._handshake_callback = callback

    async def handle_inbound(
        self,
        channel: str,
        chat_id: str,
        sender_id: str,
        content: str,
        media: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> str | None:
        """Handle inbound message from a channel.

        Called by Channel._handle_message(). Creates or retrieves loop_id,
        publishes ChannelMessageReceived to EventBus.

        The loop routing key is ``metadata["session_key"]`` when the channel
        supplies one (e.g. Feishu group/topic sessions), otherwise ``chat_id``.
        It is consumed from the metadata before publishing.

        Args:
            channel: Channel name (e.g., "websocket", "telegram").
            chat_id: Conversation identifier on the platform.
            sender_id: User identifier on the platform.
            content: Message text.
            media: Optional attachments.
            metadata: Optional channel-specific metadata; may carry
                ``session_key`` as the loop routing key.

        Returns:
            loop_id for this conversation, or None when the routing key or
            derived loop_id is invalid.
        """
        metadata = dict(metadata) if metadata else {}
        session_key = metadata.pop("session_key", None)
        routing_key = (
            session_key if isinstance(session_key, str) and session_key.strip() else chat_id
        )

        # Create or retrieve loop_id
        loop_id = self._get_or_create_loop_id(channel, routing_key)
        if loop_id is None:
            logger.warning(
                "Rejected inbound message from %s: invalid routing key (chat_id=%r)",
                channel,
                chat_id,
            )
            return None

        # Create ChannelMessageReceived event
        from soothe_daemon.channels.events import ChannelMessageReceived

        event = ChannelMessageReceived(
            channel=channel,
            chat_id=chat_id,
            sender_id=sender_id,
            content=content,
            media=media or [],
            metadata=metadata,
        )

        # Publish to loop topic
        topic = loop_event_topic(loop_id)
        await self._event_bus.publish(topic, event.to_dict())

        logger.debug(
            "Inbound message from %s:%s routed to loop %s",
            channel,
            chat_id,
            loop_id,
        )

        return loop_id

    def ensure_loop_id(self, channel: str, chat_id: str) -> str | None:
        """Get existing or create new loop_id for (channel, chat_id) WITHOUT publishing.

        This is the public counterpart of ``_get_or_create_loop_id``.  It allows
        channels (e.g. ACP) to obtain the loop_id *before* calling
        ``handle_inbound`` so they can subscribe to the EventBus topic first,
        avoiding the publish-before-subscribe race where the first
        ``ChannelMessageReceived`` event is dropped.

        Args:
            channel: Channel name.
            chat_id: Conversation identifier.

        Returns:
            loop_id for this conversation, or None when the identifier is invalid.
        """
        return self._get_or_create_loop_id(channel, chat_id)

    async def ensure_loop_registered(
        self,
        loop_id: str,
        *,
        workspace: str | Path | None = None,
    ) -> bool:
        """Register ``loop_id`` in persistence so turns can be submitted to it.

        ``workspace`` is persisted as ``current_workspace`` (the runner's cwd);
        omitted means the daemon workspace. Idempotent — an existing loop is
        left untouched.

        Returns:
            True when a new registration was written, False when it already
            existed or the loop_id failed charset validation.
        """
        if not _LOOP_ID_PATTERN.match(loop_id or ""):
            logger.warning("Rejected loop registration for invalid loop_id %r", loop_id)
            return False
        if self._persistence_manager is None:
            msg = "ChannelManager.ensure_loop_registered requires persistence_manager"
            raise RuntimeError(msg)

        existing = await self._persistence_manager.get_loop_metadata(loop_id)
        if existing is not None:
            return False

        from soothe.sloop.checkpoints.directory_manager import PersistenceDirectoryManager

        loop_dir = PersistenceDirectoryManager.get_loop_directory(loop_id)
        loop_dir.mkdir(parents=True, exist_ok=True)

        await self._persistence_manager.register_loop(
            loop_id=loop_id,
            current_thread_id="",
            status="created",
        )
        await self._persistence_manager.update_loop_metadata(
            loop_id,
            current_workspace=str(self._resolve_loop_workspace(loop_id, workspace)),
        )
        logger.debug("Registered channel loop %s (workspace=%s)", loop_id, workspace)
        return True

    async def submit_loop_input(
        self,
        loop_id: str,
        text: str,
        *,
        channel: str,
        chat_id: str,
        interaction_mode: str | None = None,
        clarification_answers: list[str] | None = None,
        approved_plan_path: str | None = None,
    ) -> None:
        """Submit a user turn for ``loop_id`` through the loop-native path.

        Registers the loop first if needed. The payload mirrors the RPC path
        (``protocol/router.py``); ``autopilot_rail_id`` is omitted so this is a
        normal chat turn, not a rail-governed goal.

        ``interaction_mode`` carries the caller's chosen Soothe mode
        (``ask`` / ``plan`` / ``bypass``), which the daemon's
        ``_queue_options_from_daemon_message`` validator accepts as-is and the
        runner turns into a per-mode agent graph. It is omitted when ``None``:
        that is how the default mode travels, and leaving the field out means the
        runner resolves the mode from config exactly as it did before channels
        could choose one.

        ``clarification_answers`` submits an answer to a suspended
        clarification rather than a new goal. The flag matters as much as the
        answers: a bare action string without ``clarification_answer`` is
        classified as a fresh task, which is why the caller also sends a
        prefixed human-readable ``text``.

        Args:
            loop_id: Daemon loop the turn belongs to.
            text: The user's prompt text (or a clarification summary).
            channel: Channel the turn arrived on (e.g. ``"acp"``).
            chat_id: Platform-side conversation id.
            interaction_mode: Optional Soothe mode override for this turn.
            clarification_answers: Answers to a suspended clarification, in
                question order. For action selectors this is
                ``[action, comment]``.
            approved_plan_path: Plan artifact to execute, when the clarification
                was a plan review that was approved.
        """
        if self._loop_input_dispatcher is None:
            msg = "ChannelManager.submit_loop_input requires loop_input_dispatcher"
            raise RuntimeError(msg)

        await self.ensure_loop_registered(loop_id)

        message = LoopInputMessage(text=text)
        if interaction_mode:
            message = dataclasses.replace(message, interaction_mode=interaction_mode)
        if clarification_answers:
            message = dataclasses.replace(
                message,
                clarification_answer=True,
                clarification_answers=[str(answer) for answer in clarification_answers],
            )
        if approved_plan_path:
            message = dataclasses.replace(message, approved_plan_path=approved_plan_path)

        await self._loop_input_dispatcher.enqueue(loop_id, message)
        logger.debug(
            "Submitted turn from %s:%s to loop %s",
            channel,
            chat_id,
            loop_id,
        )

        if self._persistence_manager is not None:
            # Best-effort bookkeeping, exactly as the RPC path does it: a failure
            # here must not fail the turn.
            with contextlib.suppress(Exception):
                await self._persistence_manager.increment_loop_message_count(loop_id, human=1)

    def _resolve_loop_workspace(self, loop_id: str, workspace: str | Path | None) -> Path:
        """Resolve the workspace a channel loop should run in."""
        from soothe.workspace import resolve_loop_workspace

        try:
            return Path(
                resolve_loop_workspace(
                    loop_id=loop_id,
                    client_workspace=str(workspace) if workspace else None,
                )
            )
        except ValueError:
            from soothe.workspace import resolve_daemon_workspace

            return Path(resolve_daemon_workspace())

    def _get_or_create_loop_id(self, channel: str, chat_id: str) -> str | None:
        """Get existing loop_id or create new one for (channel, chat_id).

        Args:
            channel: Channel name.
            chat_id: Conversation identifier (or a channel-supplied session
                key used as the routing key).

        Returns:
            loop_id for this conversation, or None when the derived loop_id
            fails charset validation (untrusted identifiers become filesystem
            directories and must never escape the loops root).
        """
        key = (channel, chat_id)

        if key in self._channel_to_loop:
            return self._channel_to_loop[key]

        # Create new loop_id based on channel pattern (RFC-620 §4)
        if channel == "websocket":
            # WebSocket uses explicit loop_id from client
            loop_id = chat_id  # chat_id IS the loop_id for WebSocket
        else:
            # External channels: "{channel}:{chat_id}"
            loop_id = f"{channel}:{chat_id}"

        if not _LOOP_ID_PATTERN.match(loop_id):
            logger.warning(
                "Rejected invalid conversation identifier for channel=%s (derived loop_id "
                "failed charset validation)",
                channel,
            )
            return None

        # Store mapping
        self._channel_to_loop[key] = loop_id
        self._loop_to_channel[loop_id] = key

        return loop_id

    def _build_channels(self) -> None:
        """Build channel instances based on configuration."""
        # Use new Channel implementations
        from soothe_daemon.channels.websocket import WebSocketChannel

        # Check if at least one transport channel is enabled
        acp_enabled = (
            getattr(self._config.channels, "acp", None) is not None
            and self._config.channels.acp.enabled
        )
        if not self._config.transports.websocket.enabled and not acp_enabled:
            raise RuntimeError("At least one transport channel (websocket or acp) must be enabled")

        # Determine whether ACP is in WebSocket transport mode.
        self._acp_ws_enabled = (
            acp_enabled and getattr(self._config.channels.acp, "transport", "stdio") == "websocket"
        )

        # Create the unified FastAPI app when either native WebSocket or
        # ACP-WS transport is enabled.  Both register WS routes on this app.
        ws_enabled = self._config.transports.websocket.enabled
        need_unified_app = ws_enabled or self._acp_ws_enabled
        if need_unified_app:
            self._unified_app = FastAPI(
                title="Soothe Daemon",
                description="WebSocket API for Soothe",
                version="1.0.0",
                docs_url=None,
                redoc_url=None,
                openapi_url=None,
            )

            # Add simple /healthz endpoint for Docker healthcheck (RFC-620)
            # Returns HTTP 200 with {"status": "ok"} immediately - no dependencies
            @self._unified_app.get("/healthz")
            async def docker_healthcheck() -> dict[str, str]:
                """Simple health check for Docker healthcheck.

                Returns immediately without checking any dependencies.
                Used by Docker to verify the server is listening.
                """
                return {"status": "ok"}

        # Create WebSocket channel (when native WebSocket is enabled)
        if ws_enabled:
            ws_channel = WebSocketChannel(
                self._config.transports.websocket,
                manager=self,
                unified_app=self._unified_app,
                session_manager=self._session_manager,
                cron_service=self._cron_service,
                memory_profiler=self._memory_profiler,
                **self._identity_kwargs(WebSocketChannel),
            )
            self._channels["websocket"] = ws_channel
            logger.debug("Configured WebSocket channel")

        # Create ACP channel (when enabled)
        if acp_enabled:
            from soothe_daemon.channels.acp import ACPChannel

            if self._acp_ws_enabled and self._unified_app is None:
                raise RuntimeError(
                    "ACP WebSocket transport requires a unified FastAPI app, but none was created"
                )

            acp_channel = ACPChannel(
                self._config.channels.acp,
                manager=self,
                unified_app=self._unified_app if self._acp_ws_enabled else None,
                **self._identity_kwargs(ACPChannel),
            )
            self._channels["acp"] = acp_channel
            logger.debug(
                "Configured ACP channel (%s transport)", self._config.channels.acp.transport
            )

        # Apply global channel settings to all channels
        for channel in self._channels.values():
            channel.send_progress = getattr(self._config.channels, "send_progress", True)
            channel.send_tool_hints = getattr(self._config.channels, "send_tool_hints", False)
            channel.show_reasoning = getattr(self._config.channels, "show_reasoning", True)

    def _identity_kwargs(self, channel_cls: type) -> dict[str, Any]:
        """Build the ``identity_enabled`` constructor kwarg for a channel class.

        True when the daemon config enables the identity service (the same
        gate the daemon uses to create its identity service). The kwarg is
        only passed when the channel's constructor accepts it (the parameter
        or a ``**kwargs`` catch-all), so channels that have not adopted the
        auth contract yet keep constructing unchanged.
        """
        if not bool(
            getattr(getattr(self._config, "identity", None), "enabled", False),
        ):
            return {}
        try:
            params = inspect.signature(channel_cls).parameters
        except (TypeError, ValueError):  # builtins / C extensions
            return {}
        accepts = "identity_enabled" in params or any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
        if not accepts:
            return {}
        return {"identity_enabled": True}

    async def _start_unified_listener(self) -> None:
        """Bind one uvicorn server for the FastAPI WebSocket app.

        Serves all WS-transport routes registered on `self._unified_app`
        (native WebSocket at `/` and/or ACP WebSocket at `/acp`).
        """
        if self._unified_app is None:
            return

        ws = self._config.transports.websocket

        ssl_keyfile = None
        ssl_certfile = None
        if ws.tls_enabled and ws.tls_cert and ws.tls_key:
            ssl_certfile = ws.tls_cert
            ssl_keyfile = ws.tls_key
        elif ws.tls_enabled:
            logger.warning("TLS enabled but no certificate/key configured")

        uv_cfg = uvicorn.Config(
            app=self._unified_app,
            host=ws.host,
            port=ws.port,
            ssl_keyfile=ssl_keyfile,
            ssl_certfile=ssl_certfile,
            log_level="warning",
            ws_max_size=ws.max_frame_size,
            ws_ping_interval=None,
            ws_ping_timeout=None,
        )
        self._unified_server = uvicorn.Server(uv_cfg)
        self._unified_serve_task = asyncio.create_task(self._unified_server.serve())

        protocol = "wss" if ws.tls_enabled else "ws"
        logger.info(
            "Unified WS listener on %s://%s:%d (routes: %s)",
            protocol,
            ws.host,
            ws.port,
            ", ".join(
                route
                for route, enabled in [
                    ("/", self._config.transports.websocket.enabled),
                    (
                        getattr(self._config.channels.acp, "ws_path", "/acp"),
                        getattr(self._config.channels.acp, "transport", "stdio") == "websocket"
                        and self._config.channels.acp.enabled,
                    ),
                ]
                if enabled
            ),
        )

    async def start_all(self) -> None:
        """Start all enabled channels.

        Raises:
            RuntimeError: If no message handler set or WebSocket not enabled.
        """
        if self._started:
            logger.warning("Channel manager already started")
            return

        if not self._message_handler:
            raise RuntimeError("Message handler not set - call set_message_handler() first")

        self._build_channels()

        # Start each channel (handlers are read from manager by built-in channels)
        start_tasks = []
        for name, channel in self._channels.items():
            if hasattr(channel, "start"):
                start_tasks.append(channel.start())

        try:
            await asyncio.gather(*start_tasks)
            if self._unified_app is not None and (
                self._config.transports.websocket.enabled or self._acp_ws_enabled
            ):
                await self._start_unified_listener()
            self._started = True
            logger.debug(
                "Started %d channel(s): %s",
                len(self._channels),
                ", ".join(self._channels.keys()),
            )
        except Exception:
            await self.stop_all()
            raise

    async def stop_all(self) -> None:
        """Stop all channels."""
        if self._unified_server is not None:
            self._unified_server.should_exit = True
            if self._unified_serve_task is not None:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await asyncio.wait_for(self._unified_serve_task, timeout=30.0)
                self._unified_serve_task = None
            self._unified_server = None

        if self._channels:
            try:
                await asyncio.gather(
                    *[channel.stop() for channel in self._channels.values()],
                    return_exceptions=True,
                )
            except Exception:
                logger.exception("Error stopping channels")

            self._channels.clear()

        # Clear mappings
        self._loop_to_channel.clear()
        self._channel_to_loop.clear()
        self._stream_buffers.clear()

        self._started = False
        self._unified_app = None
        logger.info("All channels stopped")

    async def broadcast(self, message: dict[str, Any]) -> None:
        """Broadcast message to all channels.

        Args:
            message: Message dict to broadcast.
        """
        if not self._started:
            logger.warning("Broadcast called but channel manager not started")
            return

        logger.debug("Broadcasting to %d channels", len(self._channels))

        broadcast_tasks = [
            channel.broadcast(message)
            for channel in self._channels.values()
            if hasattr(channel, "broadcast")
        ]

        results = await asyncio.gather(*broadcast_tasks, return_exceptions=True)

        failure_count = 0
        for i, result in enumerate(results):
            if isinstance(result, Exception):
                failure_count += 1
                logger.exception(
                    "Failed to broadcast to %s",
                    list(self._channels.keys())[i],
                    exc_info=result,
                )

        logger.debug("Broadcast completed, %d failures", failure_count)

    async def send_to_channel(
        self,
        channel_name: str,
        chat_id: str,
        message: Any,
    ) -> None:
        """Send message to specific channel/chat.

        Args:
            channel_name: Target channel name.
            chat_id: Target conversation identifier.
            message: ChannelMessage or dict to send.
        """
        channel = self._channels.get(channel_name)
        if channel is None:
            logger.warning("Unknown channel: %s", channel_name)
            return

        if not hasattr(channel, "supports_outbound") or not getattr(
            channel, "supports_outbound", True
        ):
            logger.debug("Channel %s doesn't support outbound", channel_name)
            return

        await self._send_with_retry(channel, chat_id, message)

    async def _send_with_retry(
        self,
        channel: Any,
        chat_id: str,
        message: Any,
    ) -> None:
        """Send with exponential backoff retry.

        Args:
            channel: Channel instance.
            chat_id: Target conversation.
            message: Message to send.
        """
        max_retries = getattr(self._config.channels, "send_max_retries", 3)
        max_attempts = max(max_retries, 1)

        for attempt in range(max_attempts):
            try:
                if hasattr(channel, "send"):
                    await channel.send(chat_id, message)
                return
            except asyncio.CancelledError:
                raise
            except Exception as e:
                if attempt == max_attempts - 1:
                    logger.exception(
                        "Failed to send to %s after %d attempts",
                        getattr(channel, "name", "unknown"),
                        max_attempts,
                    )
                    return
                delay = _SEND_RETRY_DELAYS[min(attempt, len(_SEND_RETRY_DELAYS) - 1)]
                logger.warning(
                    "Send to %s failed (attempt %d/%d): %s, retrying in %ds",
                    getattr(channel, "name", "unknown"),
                    attempt + 1,
                    max_attempts,
                    type(e).__name__,
                    delay,
                )
                await asyncio.sleep(delay)

    async def transcribe_audio(self, file_path: str | Path) -> str:
        """Transcribe audio via configured provider.

        Args:
            file_path: Path to audio file.

        Returns:
            Transcribed text, or empty string on failure.
        """
        # TODO: Implement transcription using configured provider
        # (moved from nanobot channel-level to manager-level)
        return ""

    def get_channel(self, name: str) -> Any | None:
        """Get channel by name.

        Args:
            name: Channel name.

        Returns:
            Channel instance, or None if not found.
        """
        return self._channels.get(name)

    def get_loop_for_channel_chat(self, channel: str, chat_id: str) -> str | None:
        """Get loop_id for a (channel, chat_id) pair.

        Args:
            channel: Channel name.
            chat_id: Conversation identifier.

        Returns:
            loop_id, or None if not mapped.
        """
        return self._channel_to_loop.get((channel, chat_id))

    def get_channel_chat_for_loop(self, loop_id: str) -> tuple[str, str] | None:
        """Get (channel, chat_id) for a loop_id.

        Args:
            loop_id: Loop identifier.

        Returns:
            (channel, chat_id) tuple, or None if not mapped.
        """
        return self._loop_to_channel.get(loop_id)

    @property
    def client_count(self) -> int:
        """Return total connected clients across all channels."""
        return sum(getattr(ch, "client_count", 0) for ch in self._channels.values())

    @property
    def channel_count(self) -> int:
        """Return number of active channels."""
        return len(self._channels)

    def get_channel_info(self) -> list[dict[str, Any]]:
        """Get information about all channels.

        Returns:
            List of channel info dicts.
        """
        return [
            {
                "type": getattr(ch, "name", "unknown"),
                "client_count": getattr(ch, "client_count", 0),
            }
            for ch in self._channels.values()
        ]

    @property
    def channels(self) -> dict[str, Any]:
        """Return channels dict."""
        return self._channels

    @property
    def enabled_channels(self) -> list[str]:
        """Return list of enabled channel names."""
        return list(self._channels.keys())

    # -------------------------------------------------------------------------
    # Streaming Support (RFC-620 §6.3)
    # -------------------------------------------------------------------------

    async def send_streaming_message(
        self,
        channel_name: str,
        chat_id: str,
        message: ChannelMessage,
    ) -> None:
        """Send message with streaming support.

        For streaming channels, sends deltas directly (optionally coalesced).
        For non-streaming channels, buffers deltas until stream end.

        Args:
            channel_name: Target channel name.
            chat_id: Target conversation.
            message: ChannelMessage with streaming metadata.
        """
        channel = self._channels.get(channel_name)
        if channel is None:
            logger.warning("Unknown channel for streaming: %s", channel_name)
            return

        if not getattr(channel, "supports_outbound", True):
            return

        # Check if channel supports streaming
        supports_streaming = getattr(channel, "supports_streaming", False)

        if message.is_stream_delta() and not message.is_stream_end():
            # Delta chunk (not end)
            if supports_streaming:
                # Streaming channel: send delta (may coalesce)
                await self._send_stream_delta(channel, chat_id, message)
            else:
                # Non-streaming channel: buffer
                await self._buffer_stream_delta(channel_name, chat_id, message)
        elif message.is_stream_end():
            # Stream end marker
            if supports_streaming:
                # Send final delta with end marker
                await self._send_stream_end(channel, chat_id, message)
            else:
                # Flush buffer as complete message
                await self._flush_stream_buffer(channel_name, chat_id)
        else:
            # Non-streaming message: send directly
            await self._send_with_retry(channel, chat_id, message)

    async def _send_stream_delta(
        self,
        channel: Any,
        chat_id: str,
        message: ChannelMessage,
    ) -> None:
        """Send streaming delta to channel (with optional coalescing).

        Args:
            channel: Channel instance.
            chat_id: Target conversation.
            message: Delta message.
        """
        # Coalesce deltas if enabled
        coalesced = await self._coalesce_stream_delta(channel, chat_id, message)

        if hasattr(channel, "send_delta"):
            try:
                await channel.send_delta(
                    chat_id,
                    coalesced.content,
                    coalesced.metadata,
                )
            except Exception as e:
                logger.warning("Failed to send delta: %s", e)
                await self._send_with_retry(channel, chat_id, message)

    async def _send_stream_end(
        self,
        channel: Any,
        chat_id: str,
        message: ChannelMessage,
    ) -> None:
        """Send stream end marker.

        Args:
            channel: Channel instance.
            chat_id: Target conversation.
            message: End marker message.
        """
        # Send any remaining delta content with end flag
        if hasattr(channel, "send_delta"):
            try:
                metadata = dict(message.metadata)
                metadata["_stream_end"] = True
                await channel.send_delta(chat_id, message.content or "", metadata)
            except Exception as e:
                logger.warning("Failed to send stream end: %s", e)

    async def _coalesce_stream_delta(
        self,
        channel: Any,
        chat_id: str,
        message: ChannelMessage,
    ) -> ChannelMessage:
        """Coalesce consecutive deltas for same stream.

        Reduces API calls when LLM generates faster than channel can process.
        Simple implementation: just return the message (coalescing is optional).

        Args:
            channel: Channel instance.
            chat_id: Target conversation.
            message: Incoming delta.

        Returns:
            Coalesced message (or original if no coalescing).
        """
        # For now, return original message
        # Full coalescing implementation would buffer and merge consecutive deltas
        return message

    async def _buffer_stream_delta(
        self,
        channel_name: str,
        chat_id: str,
        message: ChannelMessage,
    ) -> None:
        """Buffer delta for non-streaming channel.

        Args:
            channel_name: Channel name.
            chat_id: Target conversation.
            message: Delta to buffer.
        """
        key = (channel_name, chat_id)
        buffer = self._stream_buffers.setdefault(key, [])
        if len(buffer) >= _STREAM_BUFFER_MAX_ITEMS:
            # FIFO eviction: keep the newest deltas (stream tail matters) and
            # bound memory when a stream never ends.
            del buffer[: len(buffer) - _STREAM_BUFFER_MAX_ITEMS + 1]
            logger.warning(
                "Stream buffer for %s:%s exceeded %d deltas; dropping oldest",
                channel_name,
                chat_id,
                _STREAM_BUFFER_MAX_ITEMS,
            )
        buffer.append(message)

    async def _flush_stream_buffer(
        self,
        channel_name: str,
        chat_id: str,
    ) -> None:
        """Flush buffered deltas as complete message.

        Args:
            channel_name: Channel name.
            chat_id: Target conversation.
        """
        key = (channel_name, chat_id)
        if key not in self._stream_buffers:
            return

        buffered = self._stream_buffers[key]
        if not buffered:
            return

        # Combine all buffered deltas into one message
        combined_content = "".join(m.content for m in buffered)
        # Use metadata from last delta
        final_metadata = dict(buffered[-1].metadata) if buffered else {}
        final_metadata.pop("_stream_delta", None)
        final_metadata["_streamed"] = True  # Mark as combined stream

        # Create combined message
        from soothe_daemon.channels.message import ChannelMessage

        combined_message = ChannelMessage(
            channel=channel_name,
            chat_id=chat_id,
            content=combined_content,
            metadata=final_metadata,
        )

        # Clear buffer
        del self._stream_buffers[key]

        # Send combined message
        channel = self._channels.get(channel_name)
        if channel:
            await self._send_with_retry(channel, chat_id, combined_message)
