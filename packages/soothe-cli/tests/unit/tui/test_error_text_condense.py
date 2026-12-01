"""Error summaries with embedded tracebacks render as short crash summaries."""

from __future__ import annotations

from soothe_cli.display.error_text import condense_error_text
from soothe_cli.display.tool_display import abbreviate_tool_error_message
from soothe_cli.tui.widgets.messages.cognition_step import CognitionStepMessage

_PROSE = "Permission/authentication error"

_TRACEBACK = f"""{_PROSE}

Traceback (most recent call last):
  File "/venv/lib/python3.13/site-packages/litellm/llms/openai/openai.py", line 1240, in async_streaming
    headers, response = await self.make_openai_chat_completion_request(
  File "/venv/lib/python3.13/site-packages/openai/_base_client.py", line 1870, in request
    raise self._make_status_error_from_response(err.response) from None
openai.AuthenticationError: Error code: 401
During handling of the above exception, another exception occurred:
Traceback (most recent call last):
  File "/venv/lib/python3.13/site-packages/litellm/llms/openai/openai.py", line 1290, in async_streaming
    raise OpenAIError()
litellm.llms.openai.common_utils.OpenAIError: Error code: 401
"""


def test_condense_error_text_keeps_plain_errors_untouched() -> None:
    assert condense_error_text("File not found: /tmp/x") == "File not found: /tmp/x"
    assert condense_error_text("") == ""
    assert condense_error_text(None) == ""


def test_condense_error_text_extracts_final_exception_and_frame() -> None:
    out = condense_error_text(_TRACEBACK)
    lines = out.splitlines()
    assert lines[0] == _PROSE
    assert lines[1] == "litellm.llms.openai.common_utils.OpenAIError: Error code: 401"
    assert lines[2] == "at openai.py:1290 in async_streaming"
    assert "Traceback" not in out
    assert len(lines) == 3


def test_condense_error_text_without_prose_keeps_exception_only() -> None:
    raw = _TRACEBACK.split("\n", 2)[2]
    out = condense_error_text(raw)
    lines = out.splitlines()
    assert lines[0] == "litellm.llms.openai.common_utils.OpenAIError: Error code: 401"
    assert lines[1] == "at openai.py:1290 in async_streaming"


def test_condense_error_text_tolerates_missing_frame() -> None:
    raw = "boom\n\nTraceback (most recent call last):\n  ValueError: bad input"
    assert condense_error_text(raw) == "boom\nValueError: bad input"


def test_condense_error_text_picks_innermost_frame_of_final_block() -> None:
    out = condense_error_text(_TRACEBACK)
    assert out.endswith("at openai.py:1290 in async_streaming")


def test_step_error_detail_renders_condensed_body() -> None:
    card = CognitionStepMessage("S-1", "Do things", id="step-err")
    # set_complete condenses the summary before it reaches the renderer.
    body = str(card._step_branched_error_detail(condense_error_text(_TRACEBACK)))
    assert "Traceback" not in body
    assert "Error code: 401" in body
    assert "at openai.py:1290 in async_streaming" in body
    assert _PROSE in body


def test_set_complete_condenses_summary_for_footer_reason() -> None:
    card = CognitionStepMessage("S-2", "Do things", id="step-complete")
    card.set_complete(False, 1_500, 3, _TRACEBACK)
    # Stored summary (footer reason source) is condensed.
    assert "Traceback" not in card._last_summary
    assert card._last_summary.startswith(_PROSE)
    assert card._failure_reason_suffix().startswith(f" · {_PROSE}")
    assert card._last_summary.endswith("at openai.py:1290 in async_streaming")


def test_error_detail_renders_prose_quoting_traceback_verbatim() -> None:
    # set_complete composes the (already condensed) summary with the step's
    # final execute prose before rendering. The renderer must NOT re-condense:
    # prose quoting traceback-shaped text is the assistant's authored output.
    prose = (
        "The crash log shows:\n"
        "Traceback (most recent call last):\n"
        '  File "/tmp/app.py", line 7, in main\n'
        "ValueError: bad input\n"
        "I fixed the root cause above."
    )
    composed = condense_error_text(_TRACEBACK) + f"\n\n{prose}"
    body = str(CognitionStepMessage("S-4", "Do things")._step_branched_error_detail(composed))
    assert "I fixed the root cause above." in body
    assert "at openai.py:1290 in async_streaming" in body


def test_set_retry_condenses_error_preview() -> None:
    card = CognitionStepMessage("S-3", "Do things", id="step-retry")
    card.set_retry(2, 5, error_preview=_TRACEBACK, next_backoff_ms=1_000)
    assert "Traceback" not in card._last_retry_error
    assert card._last_retry_error.startswith(_PROSE)


def test_abbreviate_tool_error_message_extracts_final_exception() -> None:
    raw = (
        "Traceback (most recent call last):\n"
        '  File "/tmp/run_python.py", line 3, in <module>\n'
        "    1 / 0\n"
        "ZeroDivisionError: division by zero"
    )
    assert abbreviate_tool_error_message(raw) == "ZeroDivisionError: division by zero"


def test_abbreviate_tool_error_message_keeps_plain_errors() -> None:
    assert abbreviate_tool_error_message("Error: file not found") == "file not found"
    assert abbreviate_tool_error_message("") == ""
