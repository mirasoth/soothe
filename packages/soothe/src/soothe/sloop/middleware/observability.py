"""Shared middleware observability stream-event emitter.

Three middlewares (ask_user gate, auto-mode, reasoning boundary) emit
best-effort observability events through the LangGraph stream writer; the
guarded `get_stream_writer` dance previously lived as drifting copies.
Observability only — never fatal.
"""

from __future__ import annotations

from typing import Any


def stream_observability_event(event: dict[str, Any]) -> None:
    """Emit one observability stream event, best effort.

    Silently no-ops outside a stream context or on any emission failure —
    observability must never change behavior.
    """
    try:
        from langgraph.config import get_stream_writer  # type: ignore[import]

        writer = get_stream_writer()
        if callable(writer):
            writer(event)
    except Exception:  # noqa: BLE001 — observability only, never fatal
        pass


__all__ = ["stream_observability_event"]
