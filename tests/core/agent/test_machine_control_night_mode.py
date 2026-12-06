"""Tests for machine_control night/day/dark/light mode inference."""

from __future__ import annotations

import pytest

from distr.core.agent.tools.system.machine_control import MachineControlTool


@pytest.mark.parametrize(
    "utterance,expected_action",
    [
        ("Change my system settings to night mode", "dark_mode_on"),
        ("Switch my Mac to night mode", "dark_mode_on"),
        ("Turn off night mode", "dark_mode_off"),
        ("Switch to day mode", "dark_mode_off"),
        ("Turn on dark mode", "dark_mode_on"),
        ("Turn off dark mode", "dark_mode_off"),
        ("Switch to light mode", "dark_mode_off"),
        ("Toggle dark mode", "dark_mode_toggle"),
    ],
)
def test_machine_control_infers_night_and_dark_mode(utterance: str, expected_action: str) -> None:
    tool = MachineControlTool()
    action, _ = tool._infer_action("", utterance, None)
    assert action == expected_action
