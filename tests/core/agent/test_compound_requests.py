"""Regression tests for compound / multi-action requests and atomic type+enter."""
from __future__ import annotations

import pytest

from distr.core.agent.services.llm.fast_action_detector import (
    ActionType,
    detect_fast_action,
    has_multiple_imperative_actions,
)
from distr.core.agent.services.llm.text_utils import humanize_tool_completion
from distr.core.agent.services.llm.tool_routing import should_inject_clipboard
from distr.core.agent.tool_intents import forced_tool_names_for_text
from distr.core.agent.tools.base import fast_tool_matcher
from distr.core.agent.tools.input.type_text import TypeTextTool


@pytest.mark.parametrize(
    "utterance,expected_args",
    [
        ('Type "yes" and press enter', {"text": "yes", "press_enter": True}),
        ("type yes and press enter", {"text": "yes", "press_enter": True}),
        ("type 'ok' and hit return", {"text": "ok", "press_enter": True}),
        ("Please type hello world, then press the enter key.", {"text": "hello world", "press_enter": True}),
        ("type from clipboard and press enter", {"source": "clipboard", "press_enter": True}),
    ],
)
def test_atomic_type_and_press_enter_fast_action(utterance, expected_args):
    detected = detect_fast_action(utterance)

    assert detected.action_type == ActionType.TYPE_TEXT
    assert detected.tool_name == "type_text"
    assert detected.tool_args == expected_args
    assert detected.response_type == "done"


def test_type_text_tool_press_enter_executes_both_and_humanizes(monkeypatch):
    typed = []
    pressed = []

    monkeypatch.setattr(
        "distr.core.agent.tools.input.type_text.type_text",
        lambda text: typed.append(text) or True,
    )
    monkeypatch.setattr(
        "distr.core.agent.tools.input.type_text.should_paste_text",
        lambda text: False,
    )
    monkeypatch.setattr(
        "distr.core.actions.keyboard.press_keys",
        lambda keys: pressed.append(list(keys)) or True,
    )

    result = TypeTextTool()._run(text="yes", press_enter=True)

    assert typed == ["yes"]
    assert pressed == [["enter"]]
    assert result == "Typed 3 characters and pressed Enter."
    assert humanize_tool_completion("type_text", result) == "I've typed that and pressed Enter."


def test_type_text_tool_press_enter_long_paste_path(monkeypatch):
    inserted = []

    monkeypatch.setattr(
        "distr.core.agent.tools.input.type_text.should_paste_text",
        lambda text: True,
    )
    monkeypatch.setattr(
        "distr.core.agent.tools.input.type_text.insert_text",
        lambda text, **kwargs: inserted.append((text, kwargs)) or True,
    )

    result = TypeTextTool()._run(text="hello", press_enter=True)

    assert inserted == [("hello", {"press_enter": True})]
    assert result == "Pasted 5 characters and pressed Enter."


@pytest.mark.parametrize(
    "utterance,expected_forced",
    [
        ('Focus Terminal and type "yes" and press enter', {"launch_app", "type_text", "special_key"}),
        ('Type "hello" and press tab and type "world"', {"type_text", "special_key"}),
        ("Ingest my clipboard and write a prompt and type it out", {"clipboard_action", "type_text"}),
        ("Play Spotify and turn the volume down", {"media_control"}),
        ("Take a screenshot and click submit", {"screenshot_analyzer"}),
        ("Copy this and open Notes and paste", {"text_editing", "launch_app"}),
    ],
)
def test_multi_action_requests_bypass_fast_paths_and_pin_tools(utterance, expected_forced):
    assert has_multiple_imperative_actions(utterance) is True
    detected = detect_fast_action(utterance)
    assert detected.action_type == ActionType.UNKNOWN
    assert detected.tool_name == ""
    assert detected.response_type == "llm_response"

    tool = TypeTextTool()
    assert fast_tool_matcher(utterance, [tool], {tool.name: tool}) is None

    forced = set(forced_tool_names_for_text(utterance))
    assert expected_forced.issubset(forced), (utterance, forced)


def test_clipboard_ingest_and_type_prompt_injects_clipboard_directly():
    prompt = "Ingest my clipboard and write a prompt and type it out"
    assert should_inject_clipboard(prompt) is True


def test_single_action_fast_paths_and_discussions_remain_intact():
    # Quoted compound words inside single typing command still stay a single TYPE_TEXT
    quoted = detect_fast_action('type "copy and paste"')
    assert quoted.action_type == ActionType.TYPE_TEXT
    assert quoted.tool_args == {"text": "copy and paste"}

    assert detect_fast_action("type hello world").tool_args == {"text": "hello world"}
    assert detect_fast_action("Press enter").action_type == ActionType.SPECIAL_KEY
    assert detect_fast_action("Play Spotify").action_type == ActionType.MEDIA_CONTROL
    assert detect_fast_action("take a screenshot").action_type == ActionType.SCREENSHOT_ANALYZE

    discuss1 = detect_fast_action("go and read the clipboard and let's talk about it")
    assert discuss1.action_type == ActionType.CLIPBOARD_GET
    assert discuss1.response_type == "llm_response"

    discuss2 = detect_fast_action("check the clipboard and tell me what you think")
    assert discuss2.action_type == ActionType.CLIPBOARD_GET
    assert discuss2.response_type == "llm_response"

    tts_clip = detect_fast_action("can you read from clipboard")
    assert tts_clip.action_type == ActionType.CLIPBOARD_READ
    assert tts_clip.response_type == "tts_clipboard"
