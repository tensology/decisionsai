"""mode_control must switch in both directions.

Regression for 2026-11-23: the tool checked "push to talk" before "continuous",
so any phrasing mentioning both (\"swap over from continuous mode to push to
talk\", \"switch back from push to talk to continuous\") resolved to PTT. It also
errored (\"Please specify action\") when the model omitted action/text.
"""

import pytest

from distr.core.agent.tools.input.navigation import ModeControlTool


class _Queue:
    def __init__(self):
        self.events = []

    def put(self, item, block=False):
        event, data = item
        self.events.append((event, data.get("enabled")))


@pytest.mark.parametrize(
    "text,expected_enabled",
    [
        ("Can you swap over from continuous mode to push to talk?", False),
        ("can you switch back from continuous mode to push to talk", False),
        ("go to push to talk", False),
        ("enable PTT", False),
        ("Can you switch back from push to talk to continuous?", True),
        ("switch back to continuous mode please", True),
        ("switch to continuous", True),
        ("go hands free", True),
        # 2026-12-03: these phrasings used to fail with "Changing mode requires a
        # direct user request" because the parser demanded the word "from".
        ("Okay, can you switch continuous mode to push to talk?", False),
        ("can you switch continuous to push to talk", False),
        ("So, switch it over to continuous mode", True),
    ],
)
def test_mode_switch_resolves_the_target_direction(text, expected_enabled):
    queue = _Queue()
    tool = ModeControlTool(event_queue=queue)

    # The model often forwards only the user's message.
    tool._run(last_user_message=text)

    assert queue.events, "expected a hands_free_mode_changed event"
    event, enabled = queue.events[-1]
    assert event == "hands_free_mode_changed"
    assert enabled is expected_enabled


def test_explicit_action_still_wins():
    queue = _Queue()
    tool = ModeControlTool(event_queue=queue)
    tool._run(action="ptt", text="switch to continuous")
    assert queue.events[-1][1] is False


def test_spoken_request_with_filler_and_no_from_switches():
    """The exact utterance that failed seven times on 2026-12-03."""
    queue = _Queue()
    tool = ModeControlTool(event_queue=queue)

    result = tool._run(last_user_message="Okay, can you switch continuous mode to push to talk?")

    assert queue.events == [("hands_free_mode_changed", False)], result


@pytest.mark.parametrize(
    "report",
    [
        "Um, and then all of a sudden it actually just goes back to being continuous mode",
        "Push to talk mode instead of hands-on mode. Go check the conversational history",
        "Please don't switch to continuous mode",
        "Why does it switch to PTT mode?",
    ],
)
def test_mode_mentions_do_not_switch_even_if_model_supplies_an_action(report):
    from distr.core.agent.services.llm.fast_action_detector import detect_fast_action

    queue = _Queue()
    tool = ModeControlTool(event_queue=queue)
    tool._run(action="ptt", text="switch to PTT", last_user_message=report)

    assert not queue.events
    assert detect_fast_action(report).tool_name != "mode_control"


def test_user_target_beats_conflicting_model_action():
    queue = _Queue()
    tool = ModeControlTool(event_queue=queue)
    tool._run(action="ptt", last_user_message="Please keep it in continuous mode")

    assert queue.events == [("hands_free_mode_changed", True)]
