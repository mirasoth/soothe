"""Completed step footers show a total-tokens segment after the tool count.

Covers every completed-footer repaint path: `set_complete`, the collapse
refresh (`_refresh_collapse_state`), and result preview rendering
(`set_result_preview`). The footer reads e.g. `7 tools · 12,345 tokens`.
"""

from __future__ import annotations

from unittest.mock import MagicMock

from soothe_cli.tui.widgets.messages import CognitionStepMessage


def _footer_plain(card: CognitionStepMessage) -> str:
    """Plain text of the last footer content pushed to the status widget."""
    content = card._status_widget.update.call_args.args[0]
    return content.plain if hasattr(content, "plain") else str(content)


def _completed_card(step_id: str) -> CognitionStepMessage:
    """Step card with mocked surface widgets, ready for terminal repaint."""
    card = CognitionStepMessage(step_id, "Run analysis", id=f"stp-{step_id.lower()}")
    card._status_widget = MagicMock()
    card._detail_widget = MagicMock()
    return card


# ── _total_tokens_suffix formatting ─────────────────────────────────────


def test_total_tokens_suffix_empty_when_no_tokens() -> None:
    card = _completed_card("TTS-01")
    assert card._total_tokens_suffix() == ""


def test_total_tokens_suffix_formats_combined_total() -> None:
    card = _completed_card("TTS-02")
    card.record_token_usage(10_000, 2_345)
    assert card._total_tokens_suffix() == " · 12.3K tokens"


def test_total_tokens_suffix_small_counts_stay_raw() -> None:
    card = _completed_card("TTS-03")
    card.record_token_usage(7, 5)
    assert card._total_tokens_suffix() == " · 12 tokens"


def test_total_tokens_suffix_promotes_million_scale() -> None:
    card = _completed_card("TTS-04")
    card.record_token_usage(2_500_000, 100_000)
    assert card._total_tokens_suffix() == " · 2.6M tokens"


# ── set_complete path ────────────────────────────────────────────────────


def test_set_complete_success_footer_includes_total_tokens() -> None:
    card = _completed_card("TTS-05")
    card.record_token_usage(10_000, 2_345)

    card.set_complete(True, 1200, 7, "Done")

    plain = _footer_plain(card)
    assert "7 tools" in plain
    assert "12.3K tokens" in plain
    assert plain.index("7 tools") < plain.index("12.3K tokens")
    assert "↑" not in plain
    assert "↓" not in plain


def test_set_complete_success_without_tokens_omits_segment() -> None:
    card = _completed_card("TTS-06")

    card.set_complete(True, 1200, 2, "Done")

    plain = _footer_plain(card)
    assert "2 tools" in plain
    assert "tokens" not in plain


def test_set_complete_failure_keeps_directional_budget_suffix() -> None:
    card = _completed_card("TTS-07")
    card.record_token_usage(500, 120)

    card.set_complete(False, 1200, 1, "TypeError: boom")

    plain = _footer_plain(card)
    assert "↑500" in plain
    assert "↓120" in plain
    assert "tokens" not in plain


# ── collapse refresh path ────────────────────────────────────────────────


def test_collapse_refresh_footer_includes_total_tokens() -> None:
    card = _completed_card("TTS-08")
    card.record_token_usage(10_000, 2_345)
    card.set_complete(True, 1200, 7, "Done")
    card._status_widget.reset_mock()

    card._card_collapsed = True
    card._refresh_collapse_state()

    plain = _footer_plain(card)
    assert "7 tools" in plain
    assert "12.3K tokens" in plain
    assert plain.index("7 tools") < plain.index("12.3K tokens")


def test_collapse_refresh_expanded_footer_includes_total_tokens() -> None:
    card = _completed_card("TTS-09")
    card.record_token_usage(10_000, 2_345)
    card.set_complete(True, 1200, 7, "Done")
    card._status_widget.reset_mock()

    card._card_collapsed = False
    card._refresh_collapse_state()

    plain = _footer_plain(card)
    assert "7 tools" in plain
    assert "12.3K tokens" in plain


def test_collapse_refresh_failure_footer_keeps_reason_suffix() -> None:
    card = _completed_card("TTS-10")
    card.set_complete(False, 1200, 1, "TypeError: boom")
    card._status_widget.reset_mock()

    card._card_collapsed = True
    card._refresh_collapse_state()

    plain = _footer_plain(card)
    assert "Failed" in plain
    assert "TypeError: boom" in plain
    assert "tokens" not in plain


# ── result preview path ──────────────────────────────────────────────────


def test_set_result_preview_footer_includes_total_tokens() -> None:
    card = _completed_card("TTS-11")
    card.record_token_usage(10_000, 2_345)
    card.set_complete(True, 1200, 7, "Done")
    card._status_widget.reset_mock()

    card.set_result_preview("Result line 1\nResult line 2")

    plain = _footer_plain(card)
    assert "7 tools" in plain
    assert "12.3K tokens" in plain
    assert plain.index("7 tools") < plain.index("12.3K tokens")


def test_set_result_preview_without_tokens_omits_segment() -> None:
    card = _completed_card("TTS-12")
    card.set_complete(True, 1200, 3, "Done")
    card._status_widget.reset_mock()

    card.set_result_preview("Result line 1")

    plain = _footer_plain(card)
    assert "3 tools" in plain
    assert "tokens" not in plain


# ── exact completed-footer format ────────────────────────────────────────


def test_completed_footer_matches_expected_full_format() -> None:
    """The completed footer reads `Completed (…) · N tools · X tokens`."""
    card = _completed_card("TTS-13")
    card.record_token_usage(12_000, 345)

    card.set_complete(True, 1200, 7, "Done")

    plain = _footer_plain(card)
    assert plain.startswith("⎿ ✓ Completed (1.2s) · 7 tools · 12.3K tokens")


def test_completed_footer_segment_order_tools_before_tokens() -> None:
    """The tokens segment is dot-separated and follows the tool count."""
    card = _completed_card("TTS-14")
    card.record_token_usage(500, 300)
    card.add_tool_call("TTS_14:s:grep:0", "grep", {})
    card.add_tool_call("TTS_14:s:glob:1", "glob", {})

    card.set_complete(True, 800, 2, "Done")

    plain = _footer_plain(card)
    assert "2 tools · 800 tokens" in plain


# ── token-count formatting boundaries ────────────────────────────────────


def test_total_tokens_suffix_k_boundary_rounds_to_one_decimal() -> None:
    """1,000 and up render with the K suffix (e.g. 999+1 → 1.0K)."""
    card = _completed_card("TTS-15")
    card.record_token_usage(999, 1)
    assert card._total_tokens_suffix() == " · 1.0K tokens"


def test_total_tokens_suffix_promotes_k_rounding_to_million() -> None:
    """A K-rounded total that would hit 1000.0K promotes to 1.0M."""
    card = _completed_card("TTS-16")
    card.record_token_usage(999_500, 0)
    assert card._total_tokens_suffix() == " · 1.0M tokens"


def test_total_tokens_suffix_input_only() -> None:
    card = _completed_card("TTS-17")
    card.record_token_usage(500, 0)
    assert card._total_tokens_suffix() == " · 500 tokens"


def test_total_tokens_suffix_output_only() -> None:
    card = _completed_card("TTS-18")
    card.record_token_usage(0, 500)
    assert card._total_tokens_suffix() == " · 500 tokens"


# ── deferred mount path ──────────────────────────────────────────────────


def test_deferred_complete_mount_paints_total_tokens_footer() -> None:
    """A card completed before mount paints the tokens footer on flush."""
    card = CognitionStepMessage("TTS-19", "Deferred", id="stp-tts-deferred")
    card.record_token_usage(10_000, 2_345)
    # Widgets are None → deferred path stores the terminal state.
    card.set_complete(True, 1200, 7, "Done")
    assert card._deferred_complete is not None

    card._status_widget = MagicMock()
    card._detail_widget = MagicMock()
    card._flush_deferred_state_on_mount()

    plain = _footer_plain(card)
    assert "7 tools" in plain
    assert "12.3K tokens" in plain
    assert plain.index("7 tools") < plain.index("12.3K tokens")
