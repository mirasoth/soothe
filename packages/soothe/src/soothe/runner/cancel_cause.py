"""Classify leaked ``CancelledError`` origins: user cancel vs deterministic abort.

CPython's asyncio task machinery converts a ``SystemExit``/``KeyboardInterrupt``
escaping a task into a task cancellation, so an agent stream can surface a bare
``CancelledError`` even though the cooperative cancel flag was never set (real
case: model code called ``sys.exit`` inside ``run_python``, which under
in-process execution raised ``SystemExit`` in the daemon worker's event loop).
The original exception stays reachable through the ``__context__``/``__cause__``
chain of the raised ``CancelledError``; this module walks that chain so callers
can distinguish a cooperative cancel from a deterministic abort — and skip
pointless retries for the latter.
"""

from __future__ import annotations

USER_CANCELLED = "user_cancelled"
STREAM_ABORTED = "stream_aborted"

_DETERMINISTIC_ABORT_TYPES: tuple[type[BaseException], ...] = (
    SystemExit,
    KeyboardInterrupt,
)

__all__ = ["STREAM_ABORTED", "USER_CANCELLED", "classify_cancellation"]


def classify_cancellation(exc: BaseException) -> str:
    """Classify a ``CancelledError`` by walking its exception context chain.

    Args:
        exc: The ``CancelledError`` caught at the leak site. A cooperative
            cancel raises it with no meaningful context; an abort leaked from
            ``SystemExit``/``KeyboardInterrupt`` carries the original in
            ``__context__``/``__cause__`` (set implicitly at raise time).

    Returns:
        :data:`USER_CANCELLED` or :data:`STREAM_ABORTED`.
    """
    seen: set[int] = set()
    cause: BaseException | None = exc.__cause__ or exc.__context__
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        if isinstance(cause, _DETERMINISTIC_ABORT_TYPES):
            return STREAM_ABORTED
        cause = cause.__cause__ or cause.__context__
    return USER_CANCELLED
