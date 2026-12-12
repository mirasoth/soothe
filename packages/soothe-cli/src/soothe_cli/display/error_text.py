"""Stack-trace stripping for terminal display.

Error payloads reaching the TUI may carry full ``traceback.format_exc()``
output (step failures, fatal loop errors, tool errors). The TUI never
renders a stack: every display boundary runs the text through
:func:`condense_error_text`, which keeps the leading prose plus the final
exception line and drops frames, source-context lines, caret markers, and
exception-chain separators. The uncondensed trace stays in the daemon log.
"""

from __future__ import annotations

import re

_TRACEBACK_HEADER_RE = re.compile(r"Traceback \(most recent call last\):")
# Tolerant on purpose: payloads are often truncated mid-frame
# (``File "/x/openai.py", line 1240, i``) or wrapped onto one line.
_FRAME_LINE_RE = re.compile(r'^\s*File "[^"]*", line \d+.*$')
_OMITTED_LINES_RE = re.compile(r"^\s*\.\.\.<.*>\.\.\.\s*$")
_CARET_LINE_RE = re.compile(r"^\s*[~^][\s~^]*$")
_CHAIN_MARKERS = (
    "During handling of the above exception, another exception occurred:",
    "The above exception was the direct cause of the following exception:",
)


def _is_stack_line(line: str) -> bool:
    """Whether a single line is stack-trace scaffolding rather than content."""
    stripped = line.strip()
    if not stripped:
        return False
    if stripped in _CHAIN_MARKERS:
        return True
    return bool(
        _FRAME_LINE_RE.match(line) or _OMITTED_LINES_RE.match(line) or _CARET_LINE_RE.match(line)
    )


def _has_stack_content(text: str) -> bool:
    """Whether the text carries a traceback header or a frame line."""
    if _TRACEBACK_HEADER_RE.search(text):
        return True
    return any(_FRAME_LINE_RE.match(line) for line in text.splitlines())


def _final_exception_line(tail: list[str | None]) -> str:
    """Final exception line of the last chained traceback block.

    `None` entries mark exception-chain boundaries. Each block yields its
    first unindented line (the exception line); blocks that only carry
    indented text fall back to their last non-empty line.
    """
    blocks: list[list[str]] = [[]]
    for line in tail:
        if line is None:
            blocks.append([])
            continue
        if line.strip():
            blocks[-1].append(line)
    for block in reversed(blocks):
        if not block:
            continue
        for line in block:
            if not line[:1].isspace():
                return line.strip()
        return block[-1].strip()
    return ""


def condense_error_text(text: object) -> str:
    """Strip embedded stack traces, keeping prose plus the final exception.

    Args:
        text: Source text; non-strings are coerced for display.

    Returns:
        The original text when it carries no stack content; otherwise the
        leading prose followed by the final exception line. Frame lines,
        source context, caret markers, and chain separators are always
        dropped, so no stack frame can reach a widget.
    """
    raw = str(text or "").strip()
    if not raw:
        return ""
    if not _has_stack_content(raw):
        return raw

    prose: list[str] = []
    tail: list[str | None] = []
    in_tail = False
    for line in raw.splitlines():
        header = _TRACEBACK_HEADER_RE.search(line)
        if header is not None:
            # A header may be glued to prose or to an inline frame; keep the
            # text before it and drop the rest of the line.
            head = line[: header.start()].rstrip()
            if head and not _is_stack_line(head):
                (tail if in_tail else prose).append(head)
            in_tail = True
            continue
        if line.strip() in _CHAIN_MARKERS:
            if in_tail:
                tail.append(None)
            continue
        if _is_stack_line(line):
            continue
        (tail if in_tail else prose).append(line)

    parts = [part for part in ("\n".join(prose).strip(), _final_exception_line(tail)) if part]
    return "\n".join(parts)


__all__ = ["condense_error_text"]
