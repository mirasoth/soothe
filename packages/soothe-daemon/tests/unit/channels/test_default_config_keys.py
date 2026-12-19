"""Nails for channel default-config keys matching their config contracts."""

from __future__ import annotations

from soothe_daemon.channels.slack import SlackChannel, SlackConfig


def test_slack_default_config_has_no_dead_keys() -> None:
    unknown = set(SlackChannel.default_config()) - set(dir(SlackConfig))
    assert unknown == set()
