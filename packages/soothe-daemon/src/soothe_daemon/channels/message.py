"""Channel message types."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, TypedDict


class ChannelMetadata(TypedDict, total=False):
    """Optional routing hints carried by `ChannelMessage.metadata`.

    Internal `_`-prefixed flags control streaming/progress rendering; other
    keys are channel-specific identifiers merged into the outbound wire frame.
    Keys are optional and the mapping stays a plain dict at runtime.
    """

    _stream_delta: bool
    _stream_end: bool
    _stream_id: str
    _streamed: bool
    _progress: bool
    _tool_hint: bool
    _reasoning: bool
    _reasoning_delta: bool
    _reasoning_end: bool
    message_id: str
    message_thread_id: str | int
    thread_id: str
    thread_ts: str
    channel_type: str
    callback_query_id: str
    button_label: str
    subject: str
    force_send: bool
    resume: bool
    fork_from: str
    cwd: str
    slack: dict[str, Any]
    group_id: str
    is_group: bool
    sender_name: str
    sender_email: str
    sender_number: str
    sender_username: str
    timestamp: str | int | float
    target_kind: str
    parent_id: str
    root_id: str
    thread_reply_to_event_id: str
    event_id: str
    attachments: list[Any]
    metadata: dict[str, Any]


@dataclass
class ChannelMessage:
    """Message for channel routing and platform delivery."""

    channel: str
    chat_id: str
    content: str
    media: list[str] = field(default_factory=list)
    buttons: list[list[str]] = field(default_factory=list)
    metadata: ChannelMetadata = field(default_factory=dict)
    reply_to: str | None = None

    def is_stream_delta(self) -> bool:
        """Check if this is a streaming delta chunk."""
        return bool(self.metadata.get("_stream_delta"))

    def is_stream_end(self) -> bool:
        """Check if this ends a stream."""
        return bool(self.metadata.get("_stream_end"))

    def is_progress(self) -> bool:
        """Check if this is a progress indicator."""
        return bool(self.metadata.get("_progress"))

    def is_tool_hint(self) -> bool:
        """Check if this is a tool execution hint."""
        return bool(self.metadata.get("_tool_hint"))

    def is_reasoning(self) -> bool:
        """Check if this is reasoning content."""
        return bool(
            self.metadata.get("_reasoning")
            or self.metadata.get("_reasoning_delta")
            or self.metadata.get("_reasoning_end")
        )

    def get_stream_id(self) -> str | None:
        """Get stream identifier for stateful streaming."""
        return self.metadata.get("_stream_id")


# Internal metadata keys
META_STREAM_DELTA = "_stream_delta"
META_STREAM_END = "_stream_end"
META_STREAM_ID = "_stream_id"
META_STREAMED = "_streamed"
META_PROGRESS = "_progress"
META_TOOL_HINT = "_tool_hint"
META_REASONING = "_reasoning"
META_REASONING_DELTA = "_reasoning_delta"
META_REASONING_END = "_reasoning_end"
