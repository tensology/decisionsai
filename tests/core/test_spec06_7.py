from unittest.mock import Mock
import pytest
from distr.core.agent.tools.clipboard import clipboard_actions as clipboard
from distr.core.agent.tools.system import agent_workspace_tools


@pytest.mark.parametrize("text", ["snippet from what's selected", "make this a snippet", "make that a snippet", "make the selection a snippet", "turn this into a snippet", "turn that into a snippet", "turn the selection into a snippet", "turn the clipboard into a snippet", "save this as a snippet", "save the selection as a snippet"])
def test_snippet_phrases(text):
    assert clipboard.is_selection_snippet_request(text)


@pytest.mark.parametrize("text", ["read this", "what is a snippet"])
def test_not_snippet_request(text):
    assert not clipboard.is_selection_snippet_request(text)


def test_save_selection(monkeypatch):
    text = "one two three four five six seven"
    monkeypatch.setattr(clipboard, "get_selected_text_for_reading", lambda: text)
    save = Mock(return_value="Created snippet 1: one two three four five six.")
    monkeypatch.setattr(agent_workspace_tools, "snippets_op", save)
    assert clipboard.ClipboardActionTool()._run(text="make this a snippet") == "Saved a snippet: one two three four five six."
    save.assert_called_once_with("create", title="one two three four five six", text=text)


def test_no_selection(monkeypatch):
    monkeypatch.setattr(clipboard, "get_selected_text_for_reading", lambda: "")
    save = Mock()
    monkeypatch.setattr(agent_workspace_tools, "snippets_op", save)
    assert clipboard.ClipboardActionTool()._run(text="save this as a snippet") == "There's no selected text to save."
    save.assert_not_called()


def test_fast_path_snippet_request():
    from distr.core.agent.services.llm.fast_action_detector import detect_fast_action
    action = detect_fast_action("make this a snippet")
    assert action.tool_name == "clipboard_action"
    assert action.tool_args["action"] == "snippet"
