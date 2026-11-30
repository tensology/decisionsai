"""Round policy and provider-loop boundary regressions."""

import asyncio
from types import SimpleNamespace

import pytest

from distr.core.agent.services.llm.background_chain import BackgroundChainRunner
from distr.core.workflow.run_limits import resolve_run_limits


def test_limits_match_the_work_contract():
    ordinary = resolve_run_limits()
    verification = resolve_run_limits(verification=True)
    deploy = resolve_run_limits(deploy=True)
    assert (ordinary.stale_seconds, ordinary.tool_rounds, ordinary.hard_seconds) == (300, 40, 1800)
    assert (verification.tool_rounds, verification.hard_seconds) == (80, 1800)
    assert (deploy.tool_rounds, deploy.hard_seconds) == (80, 3600)
    override = resolve_run_limits(verification=True,
                                  ticket={"TOOL_ROUNDS_MAX_VERIFY_DEPLOY": 72},
                                  run={"RUN_STALE_WINDOW_S": 420})
    assert (override.tool_rounds, override.stale_seconds) == (72, 420)


def test_conflicting_explicit_overrides_choose_run():
    # Spec 05 section 3: the owner's decided per-run > per-ticket > default rule.
    assert resolve_run_limits(ticket={"TOOL_ROUNDS_MAX": 41}, run={"TOOL_ROUNDS_MAX": 42}).tool_rounds == 42


@pytest.mark.parametrize("invalid", [0, -1, True, "40"])
def test_invalid_overrides_are_rejected(invalid):
    with pytest.raises(ValueError, match="positive integer"):
        resolve_run_limits(run={"RUN_STALE_WINDOW_S": invalid})


@pytest.mark.parametrize("next_response, expected_tool_batches, expected",
                         [("below", 0, "Finished"),
                          ("at", 1, "Finished"),
                          ("outstanding", 1, "INCOMPLETE"),
                          ("cancelled", 1, None)])
def test_background_ceiling_allows_completion_without_dispatching_an_extra_batch(
        next_response, expected_tool_batches, expected, monkeypatch):
    runner = BackgroundChainRunner(SimpleNamespace(), [], [], max_tool_rounds=2)
    messages, calls = [], []
    pending = [{"function": {"name": "read_file"}}]

    async def followup():
        if not calls and next_response == "below":
            return "Finished", []
        if not calls:
            return "", pending
        if next_response == "cancelled":
            runner.cancelled = True
        return ("Finished", []) if next_response == "at" else ("", pending)

    async def execute(tools, _content):
        calls.append(tools)

    async def save(message):
        messages.append(message)

    async def do_not_deliver():
        pass

    monkeypatch.setattr(runner, "_process_follow_up", followup)
    monkeypatch.setattr(runner, "_execute_tools", execute)
    monkeypatch.setattr(runner, "_announce_result", save)
    monkeypatch.setattr(runner, "_auto_send_file_to_telegram", do_not_deliver)
    asyncio.run(runner.run(initial_content="", initial_tool_results=[]))
    assert len(calls) == expected_tool_batches
    if expected is None:
        assert messages == []
    else:
        assert len(messages) == 1 and expected in messages[0]


def test_round_limit_persists_incomplete_before_returning_notice(monkeypatch):
    from distr.core.agent.loop_guard import record_round_limit

    events = []
    monkeypatch.setattr("distr.core.chat_turns.create_event", lambda *args, **kw: events.append((args, kw)))
    notice = record_round_limit(2, 40, ["read_file"], turn_id=7)
    assert "INCOMPLETE" in notice
    assert len(events) == 1
    args, event = events[0]
    assert args == (2, "turn_failed")
    assert event["turn_id"] == 7 and event["status"] == "failed"
    assert event["metadata"]["run_status"] == "round_limit"
    assert event["metadata"]["round_count"] == {"used": 40, "max": 40}
    assert all(field in event["metadata"] for field in ("last_tool", "last_file", "last_test", "elapsed_seconds"))


@pytest.mark.parametrize("next_has_tools", [False, True])
def test_anthropic_at_the_ceiling_reports_completion_or_incomplete(next_has_tools, monkeypatch):
    from distr.core.agent.services.llm.providers.anthropic import AnthropicLLMService

    sent, receipts, supplied = [], [], []
    tool = SimpleNamespace(type="content_block_start",
                           content_block=SimpleNamespace(type="tool_use", id="one", name="fetch"))
    complete = SimpleNamespace(type="content_block_delta",
                               delta=SimpleNamespace(type="text_delta", text="Finished"))

    async def create(**kwargs):
        supplied.append(list(kwargs["messages"]))
        event = tool if len(supplied) == 1 or next_has_tools else complete

        async def response():
            yield event

        return response()

    async def ignore(*args):
        pass

    async def surface_error(exc, **_kwargs):
        raise exc

    service = SimpleNamespace(
        _pipeline_direction=None, _model_name="synthetic", _messages=[], _tools_dict={},
        _cancelled=False, _speaker_enabled=False, event_queue=None, chat_manager=None,
        client=SimpleNamespace(messages=SimpleNamespace(create=create)),
        push_frame=ignore, _check_fast_actions=lambda: None,
        _build_system_message=lambda **kwargs: {"content": "Fixture"},
        _build_anthropic_messages=list, _get_anthropic_tools=lambda message: [],
        _surface_model_error=surface_error,
        _emit_telegram_response=lambda current, final: sent.append(final),
        _cleanup_telegram_flags=lambda: None,
    )
    monkeypatch.setattr("distr.core.workflow.run_limits.run_limits_for_chat", lambda _: resolve_run_limits(run={"TOOL_ROUNDS_MAX": 1}))

    def capture_stop(chat_id, rounds, names, **_kwargs):
        receipts.append((rounds, names))
        return "INCOMPLETE"

    monkeypatch.setattr("distr.core.agent.loop_guard.record_round_limit", capture_stop)
    asyncio.run(AnthropicLLMService._generate_response(service))
    assert len(supplied) == 2
    assert sent == (["INCOMPLETE"] if next_has_tools else ["Finished"])
    assert receipts == ([(1, ["fetch"])] if next_has_tools else [])


@pytest.mark.parametrize("next_has_tools", [False, True])
def test_ollama_followup_counts_the_initial_batch_at_the_ceiling(next_has_tools, monkeypatch):
    from distr.core.agent.services.llm.mixins.ollama_response import OllamaResponseMixin

    calls, saved, receipts = [], [], []

    async def stream(**_kwargs):
        async def reply():
            yield {"message": {"tool_calls": [{"function": {"name": "fetch"}}]}
                   if next_has_tools else {"content": "Finished"}}

        return reply()

    async def execute(*args, **kwargs):
        calls.append(args)

    service = SimpleNamespace(
        _messages=[], _cancelled=False, _speaker_enabled=False, _ollama_client=SimpleNamespace(chat=stream),
        _resolve_current_model=lambda: "synthetic", _get_filtered_tools=lambda *_: [],
        _convert_tools_to_ollama_format=list, _validate_messages_for_ollama=list,
        _execute_tool_calls=execute,
        _save_and_signal=lambda chat_id, message: saved.append(message),
    )
    monkeypatch.setattr("distr.core.workflow.run_limits.run_limits_for_chat", lambda _: resolve_run_limits(run={"TOOL_ROUNDS_MAX": 1}))

    def capture_stop(chat_id, rounds, names, **_kwargs):
        receipts.append((rounds, names))
        return "INCOMPLETE"

    monkeypatch.setattr("distr.core.agent.loop_guard.record_round_limit", capture_stop)
    result = asyncio.run(OllamaResponseMixin._inline_llm_followup(service, None))
    assert not calls
    assert result == ("INCOMPLETE" if next_has_tools else "Finished")
    assert saved == [result]
    assert receipts == ([(1, ["fetch"])] if next_has_tools else [])


def test_chat_policy_uses_its_own_ticket_and_active_run():
    import json

    from distr.core.db import Chat, get_session
    from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket
    from distr.core.db.workflow import AutoWorkflow, AutoWorkflowRun, DevelopmentWorkItem
    from distr.core.workflow.run_limits import run_limits_for_chat

    with get_session() as db:
        board = KanbanBoard(name="Run limits fixture board")
        chat = Chat(title="Run limits fixture")
        other = Chat(title="Unrelated fixture")
        workflow = AutoWorkflow(name="Run limits fixture workflow")
        db.add_all([board, chat, other, workflow])
        db.flush()
        lane = KanbanLane(board_id=board.id, name="Backlog", position=0)
        db.add(lane)
        db.flush()
        ticket = KanbanTicket(lane_id=lane.id, title="Run limits fixture ticket",
                              context_notes=json.dumps({"run_limits": {"TOOL_ROUNDS_MAX_VERIFY_DEPLOY": 55}}))
        db.add(ticket)
        db.flush()
        db.add(DevelopmentWorkItem(chat_id=chat.id, identity_key="fixture:limits", local_ticket_id=ticket.id))
        db.add(AutoWorkflowRun(workflow_id=workflow.id, chat_id=chat.id, status="running",
                               run_data=json.dumps({"run_contract": {"verification": True},
                                                    "run_limits": {"RUN_STALE_WINDOW_S": 75}})))
        chat_id, other_id = chat.id, other.id

    assert run_limits_for_chat(chat_id).tool_rounds == 55
    assert run_limits_for_chat(chat_id).stale_seconds == 75
    assert run_limits_for_chat(other_id) == resolve_run_limits()
