"""Desktop spoken background updates about ticket/workflow runs are one short plain line."""
import pytest

START = (
    "Start work on Plan 30 · Phase 3 — Clean junk and duplicate sitemap nodes?. "
    "Yes — start with the first step using the current ticket brief and project route."
)
CONTINUE = (
    "Continue after Understand ticket and acceptance criteria (this phase)?. "
    "Stop and steer unless you want me to retry with your correction."
)
FAILED = (
    "the IDE session failed on DecisionsAI. Task: Plan 30 · Phase 3 - Clean junk and duplicate sitemap nodes. "
    "Reason: context packet: (Plan 30 · Phase 3), DecisionsAI, board 18. Goal: deduplicate true duplicate sitemap "
    "nodes by normalised route + identity, remap edges notes design-links to the survivor, and keep API endpoints "
    "partial templates unused includes..."
)
STOPPED = "I've stopped the workflow for Plan 30 · Phase 3 - Clean junk and duplicate sitemap nodes."
CANCELLED = "Development was cancelled."
WATCHDOG = (
    "DecisionsAI (Plan 30 · Phase 3 Clean junk and duplicate sitemap nodes) is still In Progress but its last run "
    "ended as 'failed'. Reply or tell me to retry, inspect it, or switch models."
)

BANNED = [
    "?.", "context packet", "task:", "reason:", "board 18", "yes —", "yes -", "stop and steer",
    "reply or tell me", "plan 30 ·", "goal:", "deduplicate", "recommendation",
]


def _deliver(text, source):
    """Run one background utterance through the real desktop delivery hop; return spoken texts."""
    from distr.app.agent_lifecycle import AgentLifecycleMixin

    sent = []

    class FakeQueue:
        def put(self, item, block=False):
            sent.append(item)

    class FakeProc:
        def is_alive(self):
            return True

    class App:
        agent_command_queue = FakeQueue()
        agent_process = FakeProc()
        _send_command_to_agent = AgentLifecycleMixin._send_command_to_agent

    App()._send_command_to_agent("speak_text_directly", {"text": text, "speech_source": source, "_turn_gate_released": True})
    return [p.get("text") for c, p in sent if c == "speak_text_directly"]


def _assert_plain(spoken):
    assert spoken, "expected a spoken line"
    low = spoken.lower()
    for frag in BANNED:
        assert frag not in low, f"banned fragment {frag!r} in {spoken!r}"
    assert len(spoken.split()) <= 20, spoken
    assert spoken.count(".") + spoken.count("!") + spoken.count("?") <= 2, spoken


@pytest.fixture(autouse=True)
def _reset():
    try:
        from distr.core.spoken_run_updates import reset_spoken_run_updates
        reset_spoken_run_updates()
    except ImportError:
        pass
    yield


def test_start_approval_is_plain():
    out = _deliver(START, "background:approval_notice")
    assert len(out) == 1
    _assert_plain(out[0])
    assert "phase 3" in out[0].lower()
    assert "start" in out[0].lower() or "go" in out[0].lower()


def test_continue_approval_is_plain():
    _deliver(START, "background:approval_notice")
    from distr.core.spoken_run_updates import reset_spoken_run_updates
    reset_spoken_run_updates(keep_context=True)
    out = _deliver(CONTINUE, "background:approval_notice")
    assert len(out) == 1
    _assert_plain(out[0])
    assert "continue" in out[0].lower()


def test_ide_failure_dump_is_plain():
    out = _deliver(FAILED, "background:outcome_flow")
    assert len(out) == 1
    _assert_plain(out[0])
    assert "phase 3" in out[0].lower()


def test_stopped_is_plain():
    out = _deliver(STOPPED, "background:ticket_workflow_engagement")
    assert len(out) == 1
    _assert_plain(out[0])


def test_cancelled_names_the_run():
    _deliver(STOPPED, "background:ticket_workflow_engagement")
    from distr.core.spoken_run_updates import reset_spoken_run_updates
    reset_spoken_run_updates(keep_context=True)
    out = _deliver(CANCELLED, "background:outcome_flow")
    for s in out:
        _assert_plain(s)


def test_watchdog_is_plain():
    out = _deliver(WATCHDOG, "background:service")
    assert len(out) == 1
    _assert_plain(out[0])


def test_stop_burst_for_one_run_yields_one_line():
    spoken = []
    spoken += _deliver(CONTINUE, "background:approval_notice")
    spoken += _deliver(FAILED, "background:outcome_flow")
    spoken += _deliver(STOPPED, "background:ticket_workflow_engagement")
    spoken += _deliver(CANCELLED, "background:outcome_flow")
    spoken += _deliver(WATCHDOG, "background:service")
    for s in spoken:
        _assert_plain(s)
    # the continue prompt is its own event; failed/stopped/cancelled/watchdog collapse to one line
    assert len(spoken) == 2, spoken


def test_watchdog_after_stop_is_silent():
    spoken = _deliver(STOPPED, "background:ticket_workflow_engagement")
    spoken += _deliver(WATCHDOG, "background:service")
    assert len(spoken) == 1, spoken


def test_user_requested_speech_untouched():
    out = _deliver(START, "user_requested")
    assert out == [START]


def test_unrelated_background_speech_untouched():
    text = "Your 3pm reminder: call the supplier."
    assert _deliver(text, "background:service") == [text]
