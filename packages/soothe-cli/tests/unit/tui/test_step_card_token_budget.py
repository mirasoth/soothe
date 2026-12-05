"""Token budget tracking and display on step cards."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from soothe_cli.display import theme
from soothe_cli.tui.widgets.messages import CognitionStepMessage


def _mock_theme_colors() -> MagicMock:
    colors = MagicMock()
    colors.warning = "#ff0000"
    colors.cognition = "#00ff00"
    return colors


def _extract_content_text(content: object) -> str:
    if hasattr(content, "plain"):
        return content.plain
    return str(content)


def test_record_token_usage_accumulates() -> None:
    card = CognitionStepMessage("TKN-01", "Run analysis", id="stp-tkn")
    assert card._input_tokens == 0
    assert card._output_tokens == 0

    card.record_token_usage(100, 50)
    assert card._input_tokens == 100
    assert card._output_tokens == 50

    card.record_token_usage(200, 75)
    assert card._input_tokens == 300
    assert card._output_tokens == 125


def test_token_budget_suffix_empty_when_no_tokens() -> None:
    card = CognitionStepMessage("TKN-02", "Empty", id="stp-tkn-empty")
    assert card._token_budget_suffix() == ""


def test_token_budget_suffix_formats_counts() -> None:
    card = CognitionStepMessage("TKN-03", "Format", id="stp-tkn-fmt")
    card.record_token_usage(1500, 300)
    suffix = card._token_budget_suffix()
    assert suffix == " · ↑1.5K ↓300"


def test_token_budget_suffix_formats_large_counts() -> None:
    card = CognitionStepMessage("TKN-04", "Large", id="stp-tkn-large")
    card.record_token_usage(2_500_000, 100_000)
    suffix = card._token_budget_suffix()
    assert suffix == " · ↑2.5M ↓100.0K"


def test_token_budget_suffix_input_only() -> None:
    card = CognitionStepMessage("TKN-05", "InputOnly", id="stp-tkn-in")
    card.record_token_usage(500, 0)
    suffix = card._token_budget_suffix()
    assert "↑500" in suffix
    assert "↓0" in suffix


def test_token_budget_suffix_output_only() -> None:
    card = CognitionStepMessage("TKN-06", "OutputOnly", id="stp-tkn-out")
    card.record_token_usage(0, 200)
    suffix = card._token_budget_suffix()
    assert "↑0" in suffix
    assert "↓200" in suffix


def test_record_token_usage_refreshes_running_title_meta() -> None:
    """Token counts appear in compact title meta immediately."""
    card = CognitionStepMessage("TKN-07", "Token stats", id="stp-tkn-run")
    card._status = "running"
    card._start_time = 0.0
    mock_header = MagicMock()
    mock_status = MagicMock()
    card._header_widget = mock_header
    card._status_widget = mock_status

    with patch.object(theme, "get_theme_colors", return_value=_mock_theme_colors()):
        card.record_token_usage(1200, 340)

    assert mock_header.update.called
    text = _extract_content_text(mock_header.update.call_args[0][0])
    assert "↑1.2K" in text
    assert "↓340" in text
    assert "Running..." not in text
    assert mock_status.display is False


def test_subagent_completion_status_includes_token_suffix() -> None:
    """Task (SubAgent) cards show token usage on the completion footer."""
    from soothe_cli.tui.widgets.messages.cognition_step import create_subagent_card

    card = create_subagent_card(
        step_id="ZCH-01",
        description="Scan repo",
        subagent_type="deep_research",
        task_idx=0,
        id="subagent-tokens",
    )
    card.record_token_usage(900, 120)
    card._status_widget = MagicMock()
    card._detail_widget = MagicMock()
    card.set_complete(True, 5000, 2, "Done")
    text = _extract_content_text(card._status_widget.update.call_args[0][0])
    # Completed footers show the combined total (input + output).
    assert "1.0K tokens" in text


def test_set_context_pct_records_fraction() -> None:
    card = CognitionStepMessage("CTX-01", "Run analysis", id="stp-ctx")
    assert card._context_pct is None
    card.set_context_pct(0.42)
    assert card._context_pct == 0.42


def test_set_context_pct_ignores_non_positive_and_invalid() -> None:
    card = CognitionStepMessage("CTX-02", "Run analysis", id="stp-ctx-bad")
    card.set_context_pct(0.0)
    card.set_context_pct(-0.1)
    card.set_context_pct("0.3")  # type: ignore[arg-type]
    card.set_context_pct(True)  # type: ignore[arg-type]
    assert card._context_pct is None


def test_set_context_pct_clamps_fraction() -> None:
    card = CognitionStepMessage("CTX-03", "Run analysis", id="stp-ctx-clamp")
    card.set_context_pct(1.5)
    assert card._context_pct == 1.0


def test_context_pct_renders_in_running_title_meta() -> None:
    card = CognitionStepMessage("CTX-04", "Token stats", id="stp-ctx-run")
    card._status = "running"
    card._start_time = 0.0
    mock_header = MagicMock()
    mock_status = MagicMock()
    card._header_widget = mock_header
    card._status_widget = mock_status

    with patch.object(theme, "get_theme_colors", return_value=_mock_theme_colors()):
        card.set_context_pct(0.423)

    assert mock_header.update.called
    text = _extract_content_text(mock_header.update.call_args[0][0])
    assert "ctx 42%" in text


def test_compact_step_title_meta_context_segment() -> None:
    from soothe_cli.tui.widgets.messages.cognition_step_activity import compact_step_title_meta

    meta = compact_step_title_meta(
        elapsed_secs=45,
        tool_count=12,
        task_count=1,
        input_tokens=8100,
        output_tokens=2000,
        format_token=lambda n: f"{n}",
        context_pct=0.077,
    )
    assert " · 45s · 12/1 · ↑8100 ↓2000 · ctx 8%" == meta

    assert (
        compact_step_title_meta(
            elapsed_secs=45,
            tool_count=0,
            task_count=0,
            context_pct=None,
        )
        == " · 45s"
    )
    assert (
        compact_step_title_meta(
            elapsed_secs=45,
            tool_count=0,
            task_count=0,
            context_pct=0.0,
        )
        == " · 45s"
    )
    assert (
        compact_step_title_meta(
            elapsed_secs=45,
            tool_count=0,
            task_count=0,
            context_pct=1.0,
        )
        == " · 45s · ctx 100%"
    )
