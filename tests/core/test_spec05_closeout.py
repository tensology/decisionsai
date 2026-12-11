"""Offline close-out checks for the shared run policy and durable stop evidence."""
import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from distr.core.project_cli_backends.progress_watch import ProgressStopped, ProgressWatch
from distr.core.workflow.run_limits import RunLimits, resolve_run_limits


def test_cli_round_cap_refuses_call_41_but_allows_completion_at_40():
    watch = ProgressWatch(resolve_run_limits(), 0, {})
    for number in range(40):
        call = {"toolName": "read", "toolCallId": str(number), "args": {"number": number}}
        watch.observe({"type": "tool_execution_start", **call}, number)
        watch.observe({"type": "tool_execution_end", **call}, number + .1)
    assert watch.stop(40) is None
    watch.observe({"type": "tool_execution_start", "toolCallId": "extra", "toolName": "read"}, 41)
    report = watch.stop(41)
    assert report["outcome"] == "INCOMPLETE"
    assert report["run_status"] == "round_limit"
    assert report["round_count"] == {"used": 40, "max": 40}
    assert not watch.inflight


@pytest.mark.parametrize("state", ["stale", "wedged_tool"])
def test_provider_supervision_cancels_await_and_records_full_stop(state, monkeypatch):
    saved, cancelled = [], []
    monkeypatch.setattr("distr.core.agent.loop_guard.record_provider_stop", lambda chat, report: saved.append(report))

    async def worker():
        try:
            await asyncio.sleep(5)
        finally:
            cancelled.append(True)

    async def run():
        watch = ProgressWatch(RunLimits(.02, 40, .02), time.monotonic(), {})
        calls = [{"function": {"name": "shell", "arguments": {"authHeader": "fixture-secret"}}}] if state == "wedged_tool" else None
        with pytest.raises(ProgressStopped) as failure:
            await watch.wait(worker(), calls=calls, chat_id=None)
        report = failure.value.report
        assert report["run_status"] == state
        assert all(key in report for key in ("last_tool", "last_file", "last_test", "round_count", "elapsed_seconds"))
        assert "fixture-secret" not in json.dumps(report)

    asyncio.run(run())
    assert len(saved) == 1 and cancelled == [True]


def test_provider_round_is_one_batch_and_natural_response_at_cap_runs():
    async def result():
        return "Finished"

    async def run():
        watch = ProgressWatch(RunLimits(300, 1, 1800), time.monotonic(), {})
        calls = [{"function": {"name": name, "arguments": {}}} for name in ("first", "second")]
        assert await watch.wait(result(), calls=calls) == "Finished"
        assert watch.rounds == 1
        assert await watch.wait(result()) == "Finished"
        assert watch.stop(time.monotonic()) is None
    asyncio.run(run())


@pytest.mark.parametrize("outstanding", [False, True])
def test_threaded_workflow_uses_policy_and_preserves_completion_at_cap(outstanding):
    from distr.core.workflow_agent import WorkflowAgent

    agent = object.__new__(WorkflowAgent)
    agent._shutdown = False
    agent._messages = []
    agent._computer_use_mode = False
    agent._run_limits = RunLimits(300, 1, 1800)
    agent._append_assistant_with_tool_calls = Mock()
    agent._append_tool_result = Mock()
    agent._execute_tool_call = Mock(return_value="tool result")
    responses = iter([("", [{"name": "read", "arguments": {}}]),
                      ("", [{"name": "read", "arguments": {}}]) if outstanding else ("Finished", [])])

    async def reply():
        return next(responses)

    agent._call_llm_with_tools = reply
    result = asyncio.run(agent.execute("Synthetic instruction"))
    assert result == "Finished" if not outstanding else "INCOMPLETE" in result
    assert agent._execute_tool_call.call_count == 1
    assert agent.progress_watch.rounds == 1


def test_provider_files_use_existing_generated_tree_exclusions(tmp_path):
    from distr.core.project_cli_backends.registry import _workspace_state_snapshot

    watch = ProgressWatch(RunLimits(300, 40, 1800), 0, _workspace_state_snapshot(str(tmp_path)))
    for directory in ("node_modules", ".venv", "__pycache__"):
        (tmp_path / directory).mkdir()
        (tmp_path / directory / "ignored.py").write_text("generated")
    watch.observe_files(_workspace_state_snapshot(str(tmp_path)), 200)
    assert watch.last_progress_at == 0
    (tmp_path / "module.py").write_text("source")
    watch.observe_files(_workspace_state_snapshot(str(tmp_path)), 250)
    assert watch.last_progress_at == 250
    assert watch.last_file["path"] == "module.py"


@pytest.mark.parametrize("accepted", [True, False])
def test_strict_presence_then_telegram_and_canonical_packet_before_delivery(tmp_path, monkeypatch, accepted):
    from distr.core.workflow import run_control

    monkeypatch.setenv("DECISIONS_EVIDENCE_DIR", str(tmp_path))
    monkeypatch.setattr(run_control, "_write_stop_notice", lambda *args: None)
    route = Mock(return_value=SimpleNamespace(surface="remote"))
    monkeypatch.setattr("distr.core.notification_routing.choose_notification_route", route)
    report = dict(outcome="INCOMPLETE", run_status="stale", state="stale", ticket_id=7,
                  reason="No progress", chat_id=8, last_tool={"name": "shell", "arguments": {"authHeader": "fixture-secret"}},
                  last_file={"path": "source.py", "mtime_ns": 1}, last_test=None,
                  elapsed_seconds=300, round_count={"used": 1, "max": 40})

    def send(**kwargs):
        packet = list((tmp_path / "7").glob("run-stop-*.json"))
        assert len(packet) == 1
        assert json.loads(packet[0].read_text())["outcome"] == "INCOMPLETE"
        assert "fixture-secret" not in kwargs["text"]
        return accepted

    monkeypatch.setattr("distr.core.kanban.ticket_workflow_engagement._telegram_manager_from_app",
                        lambda: SimpleNamespace(telegram_user_id=123, send_to_telegram=send))
    board = Mock()
    monkeypatch.setattr(run_control, "_mark_board_incomplete", board)
    monkeypatch.setattr("distr.core.kanban.realtime.publish_kanban_changed", Mock())
    monkeypatch.setattr("distr.core.orchestration_events.emit_orchestration_event", Mock())
    delivery = run_control.publish_incomplete(report)
    assert route.call_args.kwargs["strict_presence"] is True
    assert delivery["state"] == ("queued" if accepted else "unrouted")
    assert board.call_count == (0 if accepted else 1)
    packet = json.loads(next((tmp_path / "7").glob("run-stop-*.json")).read_text())
    assert packet["delivery"] == delivery
    assert packet["source"] == "background:run_control"
    assert packet["delivery"]["failures"][0] == "remote unavailable"
    assert "fixture-secret" not in json.dumps(packet)


def test_run_id_without_chat_resolves_its_overrides(monkeypatch):
    import contextlib
    from distr.core.db.workflow import AutoWorkflowRun
    from distr.core.workflow.run_limits import run_limits_for_scope

    run = SimpleNamespace(ticket_id=None, run_data=json.dumps({"run_limits": {"RUN_STALE_WINDOW_S": 77}}))
    db = SimpleNamespace(get=lambda model, identifier: run if model is AutoWorkflowRun else None, commit=lambda: None)
    @contextlib.contextmanager
    def session():
        yield db
    monkeypatch.setattr("distr.core.db.get_session", session)
    assert run_limits_for_scope(run_id=4).stale_seconds == 77
    assert json.loads(run.run_data)["resolved_run_limits"]["sources"]["RUN_STALE_WINDOW_S"] == "run"


def test_run_limits_reuse_owner_transaction_without_nested_commit(monkeypatch):
    from distr.core.db.workflow import AutoWorkflowRun
    from distr.core.workflow.run_limits import run_limits_for_scope

    run = SimpleNamespace(ticket_id=None, run_data=json.dumps({"run_limits": {"TOOL_ROUNDS_MAX": 51}}))
    db = SimpleNamespace(get=lambda model, identifier: run if model is AutoWorkflowRun else None, commit=Mock())
    opening = Mock(side_effect=AssertionError("A second session can deadlock the owner transaction"))
    monkeypatch.setattr("distr.core.db.get_session", opening)
    assert run_limits_for_scope(run_id=4, session=db).tool_rounds == 51
    assert json.loads(run.run_data)["resolved_run_limits"]["sources"]["TOOL_ROUNDS_MAX"] == "run"
    db.commit.assert_not_called()
    opening.assert_not_called()


def test_threaded_fallback_finishes_progress_after_legacy_step_deadline(monkeypatch):
    from distr.core.workflow.dispatcher import StepDispatcher
    from distr.core.workflow_agent import WorkflowAgent

    agent = object.__new__(WorkflowAgent)
    agent._shutdown = False
    agent._messages = []
    agent._computer_use_mode = False
    agent._append_assistant_with_tool_calls = Mock()
    agent._append_tool_result = Mock()
    agent._execute_tool_call = Mock(return_value="result")
    agent.shutdown = Mock()
    responses = iter([("", [{"name": "first", "arguments": {}}]),
                      ("", [{"name": "second", "arguments": {}}]), ("Finished", [])])

    async def reply():
        await asyncio.sleep(.02)
        return next(responses)

    agent._call_llm_with_tools = reply
    monkeypatch.setattr("distr.core.workflow_agent.WorkflowAgent", lambda: agent)
    dispatcher = StepDispatcher()
    monkeypatch.setattr(dispatcher, "_get_run_context", lambda *args: None)
    monkeypatch.setattr(dispatcher, "_build_agent_prompt", lambda *args: "Synthetic task")
    record = Mock()
    monkeypatch.setattr(dispatcher, "_record_result_and_route", record)
    result = dispatcher._run_agent({"id": 4, "timeout_seconds": .01, "instruction": "Synthetic task"}, None)
    assert result == {"output": "Finished", "passed": True}
    assert agent.progress_watch.rounds == 2
    agent.shutdown.assert_called_once()


def test_workflow_incomplete_result_never_passes():
    from distr.core.workflow.step_executor import _agent_result_passed

    assert not _agent_result_passed("Run INCOMPLETE (stale).")
    assert not _agent_result_passed("Status: INCOMPLETE. Tool round limit reached.")


def test_background_handoff_preserves_inline_progress_evidence(monkeypatch):
    from distr.core.agent.services.llm.background_chain import BackgroundChainRunner

    watch = ProgressWatch(RunLimits(300, 40, 1800), time.monotonic() - 10, {})
    watch.last_file = {"path": "source.py", "mtime_ns": 123}
    runner = BackgroundChainRunner(SimpleNamespace(), [], [], progress_watch=watch)

    async def reply():
        return "Finished", []

    async def announce(message):
        assert message == "Finished"

    monkeypatch.setattr(runner, "_process_follow_up", reply)
    monkeypatch.setattr(runner, "_announce_result", announce)
    asyncio.run(runner.run("", []))
    assert runner._progress_watch is watch
    assert watch.last_file == {"path": "source.py", "mtime_ns": 123}
    assert watch.incomplete("interrupted", time.monotonic())["elapsed_seconds"] >= 10


@pytest.mark.parametrize("cancel_flag", [False, True])
def test_openai_initial_stream_is_supervised_before_any_tool_round(monkeypatch, cancel_flag):
    from distr.core.agent.services.llm.openai_compat import OpenAICompatibleLLMService

    stops, cancelled = [], []
    monkeypatch.setattr("distr.core.workflow.run_limits.run_limits_for_chat", lambda _: RunLimits(.02, 40, 1800))
    monkeypatch.setattr("distr.core.agent.loop_guard.record_provider_stop", lambda chat, report: stops.append(report))

    async def ignore(*args):
        pass

    async def consume(*args):
        if cancel_flag:
            service._cancelled = True
            return "Partial response", []
        try:
            await asyncio.sleep(5)
        finally:
            cancelled.append(True)

    service = SimpleNamespace(
        SERVICE_NAME="Synthetic", _response_generation=1, _speaker_enabled=False, event_queue=None,
        _messages=[{"role": "user", "content": "Synthetic request"}],
        _propagate_telegram_flags=lambda: None, _refresh_system_prompt_for_generation=ignore,
        _check_fast_actions=lambda: None, _push_pipeline_frame=ignore,
        _resolve_stream_chat_id=lambda: None, _prepare_api_messages=list,
        _tools_list_for_message=lambda message: [], _iter_stream_with_retry=lambda *args: object(),
        _consume_stream=consume, _emit_telegram_response=lambda *args: None,
        _cleanup_generation=lambda *args: False,
    )
    asyncio.run(OpenAICompatibleLLMService._generate_response(service))
    assert len(stops) == 1
    assert stops[0]["run_status"] == ("interrupted" if cancel_flag else "stale")
    assert stops[0]["round_count"]["used"] == 0
    assert cancelled == ([] if cancel_flag else [True])


@pytest.mark.parametrize("origin, superseded", [("remote", False), ("remote", True), ("telegram", False)])
def test_openai_watchdog_notifies_only_the_active_remote_request(monkeypatch, origin, superseded):
    from queue import Queue

    from distr.core.agent.services.llm.mixins.telegram import TelegramMixin
    from distr.core.agent.services.llm.openai_compat import OpenAICompatibleLLMService

    stops = []
    monkeypatch.setattr(
        "distr.core.workflow.run_limits.run_limits_for_chat", lambda _: RunLimits(.02, 40, 1800)
    )
    monkeypatch.setattr(
        "distr.core.agent.loop_guard.record_provider_stop", lambda chat, report: stops.append(report)
    )

    async def ignore(*args):
        pass

    async def consume(*args):
        try:
            await asyncio.sleep(5)
        finally:
            if superseded:
                service._response_generation += 1
                service._external_request_id = "newer-request"

    service = SimpleNamespace(
        SERVICE_NAME="Synthetic", _response_generation=1, _speaker_enabled=False,
        event_queue=Queue(), _messages=[{"role": "user", "content": "Find the synthetic file"}],
        _is_telegram_request=True, _external_surface=origin, _external_request_id="original-request",
        _propagate_telegram_flags=lambda: None, _refresh_system_prompt_for_generation=ignore,
        _check_fast_actions=lambda: None, _push_pipeline_frame=ignore,
        _resolve_stream_chat_id=lambda: None, _prepare_api_messages=list,
        _tools_list_for_message=lambda message: [], _iter_stream_with_retry=lambda *args: object(),
        _consume_stream=consume, _cleanup_generation=lambda *args: False,
        _voice_delivery_provider_for_event=lambda: None,
    )
    service._emit_telegram_response = TelegramMixin._emit_telegram_response.__get__(service)
    asyncio.run(OpenAICompatibleLLMService._generate_response(service))
    assert [stop["run_status"] for stop in stops] == ["stale"]
    remote_replies = [data for event, data in service.event_queue.queue if event == "send_to_telegram"]
    if origin == "remote" and not superseded:
        assert len(remote_replies) == 1
        assert remote_replies[0]["origin_request_id"] == "original-request"
        assert "stopped before I could verify a result" in remote_replies[0]["text"]
        assert not remote_replies[0]["is_done"]
    else:
        assert remote_replies == []


@pytest.mark.parametrize("stage", ["chat", "stream", "cancel_flag"])
def test_ollama_initial_followup_is_supervised_before_stream_completion(monkeypatch, stage):
    from distr.core.agent.services.llm.mixins.ollama_response import OllamaResponseMixin

    stops, cancelled = [], []
    monkeypatch.setattr("distr.core.workflow.run_limits.run_limits_for_chat", lambda _: RunLimits(.02, 40, 1800))
    monkeypatch.setattr("distr.core.agent.loop_guard.record_provider_stop", lambda chat, report: stops.append(report))

    async def stream():
        if stage == "cancel_flag":
            service._cancelled = True
            yield {"message": {"content": "Partial response"}}
        else:
            try:
                await asyncio.sleep(5)
            finally:
                cancelled.append(True)
            yield {}

    async def chat(**kwargs):
        if stage == "chat":
            try:
                await asyncio.sleep(5)
            finally:
                cancelled.append(True)
        return stream()

    service = SimpleNamespace(
        _messages=[], _cancelled=False, _speaker_enabled=False,
        _resolve_current_model=lambda: "synthetic", _get_filtered_tools=lambda *_: [],
        _convert_tools_to_ollama_format=list, _validate_messages_for_ollama=list,
        _ollama_client=SimpleNamespace(chat=chat), _save_and_signal=Mock(),
    )
    if stage == "cancel_flag":
        assert asyncio.run(OllamaResponseMixin._inline_llm_followup(service, None)) == ""
    else:
        with pytest.raises(ProgressStopped):
            asyncio.run(OllamaResponseMixin._inline_llm_followup(service, None))
    assert len(stops) == 1
    assert stops[0]["run_status"] == ("interrupted" if stage == "cancel_flag" else "stale")
    assert cancelled == ([] if stage == "cancel_flag" else [True])
    service._save_and_signal.assert_not_called()


@pytest.mark.parametrize("already_cancelled", [False, True])
def test_background_flag_only_cancel_records_full_interruption(monkeypatch, already_cancelled):
    from distr.core.agent.services.llm.background_chain import BackgroundChainRunner

    stops = []
    monkeypatch.setattr("distr.core.agent.loop_guard.record_provider_stop", lambda chat, report: stops.append(report))
    runner = BackgroundChainRunner(SimpleNamespace(), [], [], max_tool_rounds=40)
    runner.cancelled = already_cancelled

    async def reply():
        runner.cancelled = True
        return "Partial response", []

    monkeypatch.setattr(runner, "_process_follow_up", reply)
    asyncio.run(runner.run("", []))
    assert len(stops) == 1
    assert stops[0]["run_status"] == "interrupted"
    assert stops[0]["outcome"] == "INCOMPLETE"
    assert stops[0]["round_count"] == {"used": 1, "max": 40}
    assert all(key in stops[0] for key in ("last_tool", "last_file", "last_test", "elapsed_seconds"))


@pytest.mark.parametrize("outcome", [
    "active", "provider_interrupted", "superseded", "cancelled", "task_cancelled",
])
def test_anthropic_watchdog_reply_belongs_to_active_remote_request(monkeypatch, outcome):
    from queue import Queue

    from distr.core.agent.services.llm.mixins.telegram import TelegramMixin
    from distr.core.agent.services.llm.providers.anthropic import AnthropicLLMService

    stops = []
    monkeypatch.setattr("distr.core.workflow.run_limits.run_limits_for_chat", lambda _: RunLimits(.02, 40, 1800))
    monkeypatch.setattr("distr.core.agent.loop_guard.record_provider_stop", lambda chat, report: stops.append(report))
    provider_started = asyncio.Event()
    chat_manager = Mock()
    chat_manager.get_current_chat.return_value = 42

    async def ignore(*args):
        pass

    async def create(**kwargs):
        provider_started.set()
        if outcome == "cancelled":
            service._cancelled = True
            raise asyncio.CancelledError
        if outcome == "provider_interrupted":
            raise asyncio.CancelledError
        try:
            await asyncio.sleep(5)
        finally:
            if outcome == "superseded":
                service._external_request_id = "new-request"
                service._telegram_fallback_text = "Fallback for the new request"

    service = SimpleNamespace(
        _pipeline_direction=None, _model_name="synthetic", _messages=[],
        _cancelled=False, _speaker_enabled=False, event_queue=Queue(), chat_manager=chat_manager,
        _is_telegram_request=True, _external_surface="remote", _external_request_id="original-request",
        _telegram_fallback_text="Stale partial fallback",
        client=SimpleNamespace(messages=SimpleNamespace(create=create)),
        push_frame=ignore, _check_fast_actions=lambda: None,
        _build_system_message=lambda **kwargs: {"content": "Synthetic"},
        _build_anthropic_messages=list, _get_anthropic_tools=lambda message: [],
        _cleanup_telegram_flags=Mock(), _voice_delivery_provider_for_event=lambda: None,
    )
    service._emit_telegram_response = TelegramMixin._emit_telegram_response.__get__(service)
    async def generate():
        task = asyncio.create_task(AnthropicLLMService._generate_response(service))
        if outcome == "task_cancelled":
            await asyncio.wait_for(provider_started.wait(), timeout=2)
            task.cancel()
        await task

    asyncio.run(generate())

    expected_status = "stale" if outcome in {"active", "superseded"} else "interrupted"
    assert [stop["run_status"] for stop in stops] == [expected_status]
    replies = [data for event, data in service.event_queue.queue if event == "send_to_telegram"]
    if outcome in {"active", "provider_interrupted"}:
        assert len(replies) == 1
        assert replies[0]["origin_request_id"] == "original-request"
        assert "stopped before I could verify a result" in replies[0]["text"]
        assert not replies[0]["is_done"]
        chat_manager.add_assistant_message.assert_called_once_with(42, replies[0]["text"])
    else:
        assert not replies
        chat_manager.add_assistant_message.assert_not_called()
    if outcome == "superseded":
        service._cleanup_telegram_flags.assert_not_called()
        assert service._telegram_fallback_text == "Fallback for the new request"


def test_anthropic_flag_only_cancel_records_full_interruption(monkeypatch):
    from distr.core.agent.services.llm.providers.anthropic import AnthropicLLMService

    stops = []
    monkeypatch.setattr("distr.core.agent.loop_guard.record_provider_stop", lambda chat, report: stops.append(report))

    async def ignore(*args):
        pass

    async def create(**kwargs):
        service._cancelled = True
        async def response():
            if False:
                yield None
        return response()

    service = SimpleNamespace(
        _pipeline_direction=None, _model_name="synthetic", _messages=[], _tools_dict={},
        _cancelled=False, _speaker_enabled=False, event_queue=None, chat_manager=None,
        client=SimpleNamespace(messages=SimpleNamespace(create=create)),
        push_frame=ignore, _check_fast_actions=lambda: None,
        _build_system_message=lambda **kwargs: {"content": "Synthetic"},
        _build_anthropic_messages=list, _get_anthropic_tools=lambda message: [],
        _emit_telegram_response=lambda *args: None, _cleanup_telegram_flags=lambda: None,
    )
    asyncio.run(AnthropicLLMService._generate_response(service))
    assert len(stops) == 1
    assert stops[0]["run_status"] == "interrupted"
    assert stops[0]["outcome"] == "INCOMPLETE"
    assert stops[0]["round_count"] == {"used": 0, "max": 40}


def test_run_limit_precedence_records_each_selected_source():
    limits = resolve_run_limits(ticket={"TOOL_ROUNDS_MAX": 41, "RUN_STALE_WINDOW_S": 310},
                                run={"TOOL_ROUNDS_MAX": 42})
    assert (limits.tool_rounds, limits.stale_seconds, limits.hard_seconds) == (42, 310, 1800)
    assert limits.sources == {"TOOL_ROUNDS_MAX": "run", "RUN_STALE_WINDOW_S": "ticket", "RUN_HARD_CEILING_S": "default"}
    report = ProgressWatch(limits, 0, {}).incomplete("cancelled", 1)
    assert report["run_limit_sources"] == limits.sources


def test_successful_direct_cli_keeps_limit_source_evidence(tmp_path, monkeypatch):
    from tests.core.test_development_harness import _database
    from distr.core.db import Chat
    from distr.core.db.kanban import ProjectExecutionEvent, ProjectExecutionSession
    from distr.core.kanban import project_execution
    from distr.core.project_cli_backends.registry import _cli_progress_watch

    session, chat_id, _ = _database(tmp_path, monkeypatch)
    monkeypatch.setattr(project_execution, "get_session", session)
    monkeypatch.setattr(project_execution, "ensure_project_execution_tables", lambda: None)
    limits = resolve_run_limits(ticket={"RUN_STALE_WINDOW_S": 310})
    monkeypatch.setattr("distr.core.workflow.run_limits.run_limits_for_scope", lambda **kw: limits)
    with session() as db:
        row = ProjectExecutionSession(project_id=db.get(Chat, chat_id).project_id, origin="development", status="running")
        db.add(row)
        db.commit()
        session_id = row.id
    task = SimpleNamespace(ticket_id=None, origin="development", adapter_options={}, chat_id=chat_id,
                           run_id=None, execution_session_id=session_id, folder=str(tmp_path))
    watch = asyncio.run(_cli_progress_watch(task, time.monotonic()))
    assert watch.stop(time.monotonic()) is None
    with session() as db:
        db.get(ProjectExecutionSession, session_id).status = "completed"
        db.commit()
        event = db.query(ProjectExecutionEvent).filter_by(session_id=session_id, event_type="run_limits_resolved").one()
        recorded = json.loads(event.payload)["resolved_run_limits"]
        assert recorded["stale_seconds"] == 310
        assert recorded["sources"] == limits.sources


def test_native_direct_session_records_limit_sources_before_completion(monkeypatch):
    from distr.core.turn_runtime.service import _create_native_execution_session

    limits = resolve_run_limits(run={"TOOL_ROUNDS_MAX": 42})
    monkeypatch.setattr("distr.core.workflow.run_limits.run_limits_for_scope", lambda **kw: limits)
    create = Mock(return_value=9)
    monkeypatch.setattr("distr.core.kanban.project_execution.create_execution_session", create)
    request = SimpleNamespace(metadata={"source": "development"}, complexity="low", autonomy_level="full",
                              required_capabilities=[], route=SimpleNamespace(provider="fixture", model="fixture"),
                              scope=SimpleNamespace(project_id=1, ticket_id=None, chat_id=2, turn_id=3,
                                                    board_id=None, project_folder="/tmp/fixture"))
    assert _create_native_execution_session(request) == 9
    evidence = create.call_args.kwargs["input_packet"]["resolved_run_limits"]
    assert evidence["tool_rounds"] == 42
    assert evidence["sources"] == limits.sources
