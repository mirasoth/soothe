"""Condensing of traceback-laden error text for terminal display."""

from __future__ import annotations

import re

_TRACEBACK_HEADER = "Traceback (most recent call last):"
_CHAIN_MARKERS = (
    "During handling of the above exception, another exception occurred:",
    "The above exception was the direct cause of the following exception:",
)
_FRAME_LINE_RE = re.compile(r'^\s+File "(?P<file>[^"]+)", line (?P<line>\d+), in (?P<func>.+)$')


def condense_error_text(text: object) -> str:
    """Collapse an embedded traceback into a short crash summary.

    Step-failure summaries and tool outputs may carry a full traceback so
    the crash site survives in the event payload. Rendering that verbatim
    floods the card, so the traceback is replaced with the final exception
    line plus its deepest frame.

    Args:
        text: Source text; non-strings are coerced for display.

    Returns:
        The original text when it carries no traceback; otherwise the
        leading prose followed by the final exception line and an
        `at file:line in func` frame line.
    """
    raw = str(text or "").strip()
    if not raw or _TRACEBACK_HEADER not in raw:
        return raw
    lines = raw.splitlines()
    header_idx = lines.index(_TRACEBACK_HEADER)
    prose = "\n".join(lines[:header_idx]).rstrip()
    tail = lines[header_idx + 1 :]

    exception_line = ""
    anchor = -1
    for i in range(len(tail) - 1, -1, -1):
        stripped = tail[i].strip()
        if stripped.startswith("Traceback (") or stripped in _CHAIN_MARKERS:
            anchor = i
            break
    for ln in tail[anchor + 1 :]:
        stripped = ln.strip()
        if not stripped or stripped in _CHAIN_MARKERS or stripped.startswith("Traceback ("):
            continue
        if ln[:1].isspace():
            continue
        exception_line = stripped
        break
    if not exception_line:
        for ln in reversed(tail[anchor + 1 :]):
            stripped = ln.strip()
            if not stripped or stripped in _CHAIN_MARKERS or stripped.startswith("Traceback ("):
                continue
            exception_line = stripped
            break

    frame_line = ""
    for ln in reversed(tail):
        match = _FRAME_LINE_RE.match(ln)
        if match:
            file_name = match.group("file").replace("\\", "/").rsplit("/", 1)[-1]
            frame_line = f"at {file_name}:{match.group('line')} in {match.group('func').strip()}"
            break

    parts = [part for part in (prose, exception_line, frame_line) if part]
    return "\n".join(parts) if parts else raw


__all__ = ["condense_error_text"]
