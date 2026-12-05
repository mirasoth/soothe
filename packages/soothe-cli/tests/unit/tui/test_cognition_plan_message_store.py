"""Round-trip tests for CognitionReasonMessage in the message store."""

from soothe_cli.commands.binding import message_from_widget, message_to_widget
from soothe_cli.tui.widgets.message_store import MessageType
from soothe_cli.tui.widgets.messages import CognitionReasonMessage


def test_cognition_plan_message_store_round_trip() -> None:
    """Serialize and restore a cognition plan card."""
    w = CognitionReasonMessage(
        status="continue",
        iteration=2,
        plan_action="new",
        assessment_reasoning="Progress looks good.",
        plan_reasoning="Need to verify imports.",
        id="msg-plan-01",
    )
    md = message_from_widget(w)
    assert md.type == MessageType.COGNITION_REASON
    assert md.cognition_plan_status == "continue"
    assert md.cognition_plan_iteration == 2
    assert md.cognition_plan_action == "new"
    assert md.cognition_plan_assessment == "Progress looks good."
    assert md.cognition_plan_strategy == "Need to verify imports."

    restored = message_to_widget(md)
    assert isinstance(restored, CognitionReasonMessage)
    assert restored._assessment_reasoning == "Progress looks good."
    assert restored._plan_reasoning == "Need to verify imports."


def test_assess_only_card_round_trip() -> None:
    """Assess-only card stores and restores assessment_reasoning."""
    w = CognitionReasonMessage(
        status="",
        iteration=1,
        plan_action="",
        assessment_reasoning="Evidence is accumulating.",
        plan_reasoning="",
        id="msg-assess-01",
    )
    md = message_from_widget(w)
    assert md.type == MessageType.COGNITION_REASON
    assert md.cognition_plan_assessment == "Evidence is accumulating."
    assert md.cognition_plan_action == ""

    restored = message_to_widget(md)
    assert isinstance(restored, CognitionReasonMessage)
    assert restored._assessment_reasoning == "Evidence is accumulating."
    assert restored._plan_action == ""


def test_intent_only_card_round_trip() -> None:
    """Intent card stores and restores goal_description via assessment_reasoning."""
    w = CognitionReasonMessage(
        status="",
        iteration=0,
        plan_action="",
        assessment_reasoning="I'll help you refactor the module.",
        plan_reasoning="",
        id="msg-intent-01",
    )
    md = message_from_widget(w)
    assert md.type == MessageType.COGNITION_REASON
    assert md.cognition_plan_assessment == "I'll help you refactor the module."
    assert md.cognition_plan_action == ""

    restored = message_to_widget(md)
    assert isinstance(restored, CognitionReasonMessage)
    assert restored._assessment_reasoning == "I'll help you refactor the module."
    assert restored._plan_action == ""


def test_cognition_strategy_card_round_trip() -> None:
    """Strategy/summary line is stored on plan_reasoning and restored for replay."""
    w = CognitionReasonMessage(
        status="continue",
        iteration=0,
        plan_action="new",
        assessment_reasoning="",
        plan_reasoning="I will first read the log file to extract loop entries.",
        id="msg-plan-strategy-01",
    )
    md = message_from_widget(w)
    assert md.type == MessageType.COGNITION_REASON
    assert md.cognition_plan_assessment == ""
    assert md.cognition_plan_strategy == "I will first read the log file to extract loop entries."

    restored = message_to_widget(md)
    assert isinstance(restored, CognitionReasonMessage)
    assert restored._assessment_reasoning == ""
    assert restored._plan_reasoning == "I will first read the log file to extract loop entries."


def test_step_completion_card_round_trip_last_agent_message() -> None:
    """Step-completion cards store and restore the last agent message."""
    w = CognitionReasonMessage(
        status="",
        iteration=3,
        plan_action="",
        assessment_reasoning="",
        plan_reasoning="I finished the first step.",
        last_agent_message="The grep found 3 matches in binding.py.",
        id="msg-step-report-01",
    )
    md = message_from_widget(w)
    assert md.type == MessageType.COGNITION_REASON
    assert md.cognition_plan_last_message == "The grep found 3 matches in binding.py."

    restored = message_to_widget(md)
    assert isinstance(restored, CognitionReasonMessage)
    assert restored._last_agent_message == "The grep found 3 matches in binding.py."


def test_card_without_last_agent_message_round_trips_none() -> None:
    """Cards without a last agent message keep the field empty/None."""
    w = CognitionReasonMessage(
        status="continue",
        iteration=1,
        plan_action="new",
        assessment_reasoning="Progress looks good.",
        plan_reasoning="",
        id="msg-assess-only-02",
    )
    md = message_from_widget(w)
    assert md.cognition_plan_last_message is None

    restored = message_to_widget(md)
    assert isinstance(restored, CognitionReasonMessage)
    assert restored._last_agent_message == ""
