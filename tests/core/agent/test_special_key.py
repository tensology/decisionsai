from unittest.mock import patch

import pytest

from distr.core.agent.tools.input.special_keys import SpecialKeyTool


@pytest.mark.parametrize("request_text", ["No, no, it's fine. Can you press enter?", "Can you press enter?", "Hit Enter!"])
def test_text_only_enter_request_dispatches_enter_once(request_text):
    with patch("distr.core.actions.keyboard.press_keys") as press:
        result = SpecialKeyTool().invoke({"text": request_text})
    press.assert_called_once_with(["enter"])
    assert result == "Pressed enter key"


def test_explicit_punctuation_key_is_preserved():
    with patch("distr.core.actions.keyboard.press_keys") as press:
        SpecialKeyTool().invoke({"text": "press ?"})
    press.assert_called_once_with(["?"])
