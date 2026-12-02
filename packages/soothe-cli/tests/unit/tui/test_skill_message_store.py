"""SkillMessage serialization for message virtualization.

Regression: the skill-card simplification removed the `args` row (and the
widget's `_args` attribute), but `message_from_widget` still read
`widget._args` — every `/skill:…` invocation crashed with
``AttributeError: 'SkillMessage' object has no attribute '_args'`` during
message mounting. `__init__` also lost the `_stripped_body` assignment that
five call sites depend on.
"""

from __future__ import annotations

from soothe_client.display.transcript_types import MessageType

from soothe_cli.commands.binding import message_from_widget, message_to_widget
from soothe_cli.tui.widgets.messages import SkillMessage


def test_skill_message_round_trip_without_args_row() -> None:
    """message_from_widget must not touch the removed `_args` attribute."""
    w = SkillMessage(
        skill_name="platonic-coding",
        description="Intelligent orchestrator",
        source="user",
        body="---\nname: platonic-coding\n---\nBody text",
        id="msg-skill",
    )
    md = message_from_widget(w)
    assert md.type == MessageType.SKILL
    assert md.skill_name == "platonic-coding"
    assert md.skill_description == "Intelligent orchestrator"
    assert md.skill_source == "user"
    # The args row was removed from the card; the store field stays optional
    # and simply round-trips as empty.
    assert not md.skill_args


def test_skill_message_rehydrates_from_store() -> None:
    md = message_from_widget(
        SkillMessage(
            skill_name="platonic-coding",
            description="d",
            source="user",
            body="---\nname: platonic-coding\n---\nBody",
            id="msg-skill",
        )
    )
    md.skill_expanded = True
    w2 = message_to_widget(md)
    assert isinstance(w2, SkillMessage)
    assert w2._skill_name == "platonic-coding"
    assert w2._deferred_expanded is True


def test_skill_message_init_keeps_stripped_body() -> None:
    """`_stripped_body` must stay initialized — five call sites consume it."""
    w = SkillMessage(
        skill_name="s",
        body="---\nname: s\n---\nBody text",
    )
    assert w._stripped_body == "Body text"
    assert w._has_expandable_content() is True
