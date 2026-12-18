"""Shared middleware system-message addendum helper.

Both `LookupGuidanceMiddleware` and the westworld fan-out middleware append
guidance text to the system message; the str/list content handling and the
idempotency rule previously lived as two drifting copies (one idempotent,
one not). One helper, idempotency explicit.
"""

from __future__ import annotations

from typing import Any

from langchain_core.messages import SystemMessage


def append_system_addendum(
    request: Any,
    addendum: str,
    *,
    idempotent: bool = False,
) -> Any:
    """Append `addendum` to the system message, keeping str and list content.

    `idempotent=True` skips the append when the exact text is already
    present (the westworld fan-out middleware re-runs its hook on replayed
    turns); non-idempotent callers rebuild the request per invocation.
    """
    system = getattr(request, "system_message", None)
    if system is None or not hasattr(system, "content"):
        return request
    content = system.content
    if isinstance(content, str):
        if idempotent and addendum in content:
            return request
        return request.override(system_message=SystemMessage(content=f"{content}\n\n{addendum}"))
    if isinstance(content, list):
        if idempotent:
            existing_text = "\n".join(
                block.get("text", "")
                for block in content
                if isinstance(block, dict) and "text" in block
            )
            if addendum in existing_text:
                return request
        return request.override(
            system_message=SystemMessage(
                content=[*content, {"type": "text", "text": f"\n\n{addendum}"}]
            )
        )
    return request


__all__ = ["append_system_addendum"]
