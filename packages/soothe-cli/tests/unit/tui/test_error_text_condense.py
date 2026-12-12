"""No stack trace ever reaches a TUI surface."""

from __future__ import annotations

from soothe_cli.display.error_text import condense_error_text
from soothe_cli.display.tool_display import abbreviate_tool_error_message
from soothe_cli.tui.widgets.messages.app import AppMessage
from soothe_cli.tui.widgets.messages.cognition_reason import CognitionReasonMessage
from soothe_cli.tui.widgets.messages.cognition_step import CognitionStepMessage
from soothe_cli.tui.widgets.messages.error import ErrorMessage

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

_FINAL_EXCEPTION = "litellm.llms.openai.common_utils.OpenAIError: Error code: 401"


def _assert_stack_free(text: str) -> None:
    assert "Traceback" not in text
    assert 'File "' not in text
    assert "line 1" not in text


def test_condense_error_text_keeps_plain_errors_untouched() -> None:
    assert condense_error_text("File not found: /tmp/x") == "File not found: /tmp/x"
    assert condense_error_text("") == ""
    assert condense_error_text(None) == ""


def test_condense_error_text_keeps_prose_and_final_exception_only() -> None:
    out = condense_error_text(_TRACEBACK)
    assert out.splitlines() == [_PROSE, _FINAL_EXCEPTION]
    _assert_stack_free(out)


def test_condense_error_text_without_prose_keeps_exception_only() -> None:
    raw = _TRACEBACK.split("\n", 2)[2]
    out = condense_error_text(raw)
    assert out == _FINAL_EXCEPTION
    _assert_stack_free(out)


def test_condense_error_text_tolerates_missing_frame() -> None:
    raw = "boom\n\nTraceback (most recent call last):\n  ValueError: bad input"
    assert condense_error_text(raw) == "boom\nValueError: bad input"


def test_condense_error_text_picks_final_chained_block() -> None:
    assert condense_error_text(_TRACEBACK).endswith(_FINAL_EXCEPTION)


def test_condense_error_text_handles_header_glued_to_frame() -> None:
    # Truncated / wrapped payloads put the header and a frame on one line.
    raw = (
        f"{_PROSE}\n"
        'Traceback (most recent call last): File "/venv/openai.py", line 1240, i\n'
        "litellm.AuthenticationError: Error code: 401"
    )
    out = condense_error_text(raw)
    assert out.splitlines() == [_PROSE, "litellm.AuthenticationError: Error code: 401"]
    _assert_stack_free(out)


def test_condense_error_text_drops_frames_without_header() -> None:
    raw = 'File "/venv/openai.py", line 1240, in async_streaming\nValueError: bad input'
    assert condense_error_text(raw) == "ValueError: bad input"


def test_condense_error_text_drops_indented_header() -> None:
    raw = "  Traceback (most recent call last):\n  ValueError: bad input"
    assert condense_error_text(raw) == "ValueError: bad input"


def test_condense_error_text_drops_stack_only_payload() -> None:
    raw = 'Traceback (most recent call last):\n  File "/venv/x.py", line 3, in main'
    assert condense_error_text(raw) == ""


def test_step_error_detail_renders_stack_free_body() -> None:
    card = CognitionStepMessage("S-1", "Do things", id="step-err")
    body = str(card._step_branched_error_detail(condense_error_text(_TRACEBACK)))
    _assert_stack_free(body)
    assert "Error code: 401" in body
    assert _PROSE in body


def test_set_complete_condenses_summary_for_footer_reason() -> None:
    card = CognitionStepMessage("S-2", "Do things", id="step-complete")
    card.set_complete(False, 1_500, 3, _TRACEBACK)
    assert card._last_summary == f"{_PROSE}\n{_FINAL_EXCEPTION}"
    assert card._failure_reason_suffix().startswith(f" · {_PROSE}")
    _assert_stack_free(card._last_summary)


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
    _assert_stack_free(condense_error_text(_TRACEBACK))


def test_set_retry_condenses_error_preview() -> None:
    card = CognitionStepMessage("S-3", "Do things", id="step-retry")
    card.set_retry(2, 5, error_preview=_TRACEBACK, next_backoff_ms=1_000)
    assert card._last_retry_error.startswith(_PROSE)
    _assert_stack_free(card._last_retry_error)


def test_set_interrupted_condenses_message() -> None:
    card = CognitionStepMessage("S-5", "Do things", id="step-interrupted")
    card.set_interrupted(_TRACEBACK)
    assert card._interrupt_message == f"{_PROSE}\n{_FINAL_EXCEPTION}"
    _assert_stack_free(card._interrupt_message)


def test_set_tool_error_stores_no_stack() -> None:
    card = CognitionStepMessage("S-6", "Do things", id="step-tool-error")
    card.add_tool_call("call-1", "run_python", {})
    card.set_tool_error("call-1", _TRACEBACK)
    row = card._row_index["call-1"]
    assert row.phase == "error"
    _assert_stack_free(str(row.output))


def test_error_message_widget_condenses_content() -> None:
    widget = ErrorMessage(_TRACEBACK)
    _assert_stack_free(str(widget._content))
    assert "Error code: 401" in str(widget._content)


def test_app_message_widget_condenses_string_content() -> None:
    widget = AppMessage(_TRACEBACK)
    _assert_stack_free(str(widget._content))
    assert _PROSE in str(widget._content)


def test_reason_card_condenses_plan_reasoning() -> None:
    card = CognitionReasonMessage(
        status="continue",
        iteration=1,
        plan_reasoning=f"Step failed: {_TRACEBACK}"[:200],
    )
    _assert_stack_free(card._plan_body_text())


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
