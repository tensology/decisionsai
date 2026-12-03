"""Progress deadlines and cleanup for tracked CLI workers."""

import asyncio
import json
import os
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from distr.core.project_cli_backends import registry
from distr.core.project_cli_backends.base import ProjectTask
from distr.core.project_cli_backends.progress_watch import ProgressWatch
from distr.core.workflow.run_limits import RunLimits


@pytest.mark.parametrize("project_id", [None, 7])
def test_chat_progress_watch_resolves_the_project_model(monkeypatch, tmp_path, project_id):
    from distr.core.db.projects import Project

    db = Mock()
    db.query.return_value.filter_by.return_value.first.return_value = (
        SimpleNamespace(project_id=project_id) if project_id else None
    )
    db.get.return_value = SimpleNamespace(folder_location=str(tmp_path))
    monkeypatch.setattr("distr.core.db.get_session", lambda: nullcontext(db))
    (tmp_path / "tracked.txt").write_text("work", encoding="utf-8")

    watch = ProgressWatch.for_chat(RunLimits(300, 40, 1800), 42)

    if project_id:
        db.get.assert_called_once_with(Project, project_id)
        assert watch.folder == str(tmp_path)
        assert "tracked.txt" in watch.snapshot
    else:
        db.get.assert_not_called()
        assert watch.folder is None
        assert watch.snapshot == {}


def test_openrouter_reaches_provider_for_an_existing_chat(monkeypatch):
    from distr.core.agent.services.llm.providers.openrouter import OpenRouterLLMService

    db = Mock()
    db.query.return_value.filter_by.return_value.first.return_value = None
    limits = RunLimits(300, 40, 1800)
    monkeypatch.setattr("distr.core.db.get_session", lambda: nullcontext(db))
    monkeypatch.setattr("distr.core.workflow.run_limits.run_limits_for_chat", lambda _: limits)
    provider_stream = Mock()
    service = SimpleNamespace(
        SERVICE_NAME="OpenRouterLLMService",
        _response_generation=1,
        _speaker_enabled=False,
        event_queue=None,
        _messages=[{"role": "user", "content": "Hello"}],
        _propagate_telegram_flags=Mock(),
        _refresh_system_prompt_for_generation=AsyncMock(),
        _check_fast_actions=Mock(return_value=None),
        _push_pipeline_frame=AsyncMock(),
        _resolve_stream_chat_id=lambda: 42,
        _prepare_api_messages=lambda: [{"role": "user", "content": "Hello"}],
        _tools_list_for_message=lambda _: [],
        _iter_stream_with_retry=provider_stream,
        _consume_stream=AsyncMock(return_value=("Hello back", [])),
        _save_assistant_message=Mock(),
        _handle_generation_error=AsyncMock(),
        _emit_telegram_response=Mock(),
        _cleanup_generation=lambda *args: False,
    )

    asyncio.run(OpenRouterLLMService._generate_response(service))

    provider_stream.assert_called_once_with(service._messages, [])
    service._save_assistant_message.assert_called_once_with("Hello back")
    service._handle_generation_error.assert_not_called()


def test_liveness_and_identical_tool_calls_do_not_reset_progress():
    watch = ProgressWatch(RunLimits(300, 40, 1800), 0, {})
    call = {"toolName": "read", "toolCallId": "first", "args": {"path": "fixture"}}
    watch.observe({"type": "tool_execution_start", **call}, 10)
    watch.observe({"type": "tool_execution_end", **call}, 11)
    repeat = {**call, "toolCallId": "second"}
    watch.observe({"type": "tool_execution_start", **repeat}, 250)
    watch.observe({"type": "tool_execution_end", **repeat}, 251)
    watch.observe({"type": "heartbeat", "message": "still running"}, 280)
    watch.observe({"type": "message_update", "content": "still thinking"}, 290)
    assert watch.stop(309) is None
    stopped = watch.stop(310)
    assert stopped["run_status"] == "stale"
    assert stopped["last_tool"]["arguments"] == "[REDACTED]"


def test_pi_parallel_tools_share_one_round_and_each_tool_is_tracked():
    watch = ProgressWatch(RunLimits(300, 2, 1800), 0, {})
    watch.observe({"type": "turn_start"}, 1)
    for call_id in ("read", "grep", "ls"):
        watch.observe({"type": "tool_execution_start", "toolCallId": call_id, "toolName": call_id}, 2)
    assert watch.rounds == 1
    assert set(watch.inflight) == {"read", "grep", "ls"}
    assert watch.stop(3) is None
    for call_id in ("read", "grep", "ls"):
        watch.observe({"type": "tool_execution_end", "toolCallId": call_id}, 4)
    watch.observe({"type": "turn_end"}, 5)
    assert not watch.inflight

    # A model-only turn consumes no tool round.
    watch.observe({"type": "turn_start"}, 6)
    watch.observe({"type": "turn_end"}, 7)
    watch.observe({"type": "turn_start"}, 8)
    watch.observe({"type": "tool_execution_start", "toolCallId": "verify", "toolName": "exec"}, 9)
    assert watch.rounds == 2
    assert watch.stop(10) is None
    watch.observe({"type": "tool_execution_end", "toolCallId": "verify"}, 11)
    watch.observe({"type": "turn_end"}, 12)

    watch.observe({"type": "turn_start"}, 13)
    watch.observe({"type": "tool_execution_start", "toolCallId": "extra", "toolName": "read"}, 14)
    watch.observe({"type": "tool_execution_start", "toolCallId": "extra2", "toolName": "grep"}, 14)
    assert not watch.inflight
    assert watch.stop(15)["round_count"] == {"used": 2, "max": 2}
    assert watch.stop(15)["run_status"] == "round_limit"


def test_tool_events_without_turn_boundaries_still_consume_rounds_individually():
    watch = ProgressWatch(RunLimits(300, 1, 1800), 0, {})
    watch.observe({"type": "tool_execution_start", "toolCallId": "first", "toolName": "read"}, 1)
    watch.observe({"type": "tool_execution_end", "toolCallId": "first"}, 2)
    watch.observe({"type": "tool_execution_start", "toolCallId": "second", "toolName": "read"}, 3)
    assert watch.stop(4)["run_status"] == "round_limit"


def test_new_files_and_test_results_keep_work_alive_past_the_old_wall_clock():
    watch = ProgressWatch(RunLimits(300, 80, 1800), 0, {})
    for index in range(1, 6):
        watch.observe_files({"file.py": (20, index)}, 250 * index)
        assert watch.stop(250 * index + 245) is None
    result = {"type": "test_result", "name": "pytest", "status": "failed", "result": "one failure"}
    watch.observe(result, 1450)
    watch.observe(result, 1660)
    assert watch.stop(1749) is None
    stopped = watch.stop(1750)
    assert stopped["last_test"]["status"] == "failed"
    assert stopped["last_file"] == {"path": "file.py", "mtime_ns": 5}


def test_distinct_cursor_arguments_advance_progress_without_recording_values():
    watch = ProgressWatch(RunLimits(300, 40, 1800), 0, {})
    for now, call_id, path in ((10, "first", "secret path"), (300, "second", "different secret path")):
        event = {"type": "tool_call", "id": call_id, "toolCall": {"name": "read", "args": {"path": path}}}
        watch.observe({**event, "subtype": "started"}, now)
        watch.observe({**event, "subtype": "completed"}, now + 1)
    assert watch.stop(599) is None
    report = watch.stop(600)
    assert report["last_tool"]["arguments"] == "[REDACTED]"
    assert "secret path" not in str(report)


@pytest.mark.parametrize("tool_name, expected", [("command_execution", "wedged_tool"), ("", "run_cap")])
def test_hard_ceiling_is_measured_from_inflight_tool_start(tool_name, expected):
    watch = ProgressWatch(RunLimits(300, 40, 1800), 0, {})
    watch.observe({"type": "tool_execution_start", "toolName": tool_name,
                   "toolCallId": "one", "args": {"token": "synthetic-secret"}}, 200)
    assert watch.stop(1999) is None
    report = watch.stop(2000)
    assert report["run_status"] == expected
    assert report["outcome"] == "INCOMPLETE"
    assert report["last_tool"]["duration_seconds"] == 1800
    assert "synthetic-secret" not in str(report)


@pytest.mark.skipif(os.name != "posix", reason="POSIX worker process groups")
@pytest.mark.parametrize("backend_id", ["oneshot", "pi"])
@pytest.mark.parametrize("state", ["stale", "wedged_tool", "run_cap"])
def test_worker_watchdog_stops_its_subprocess_group(backend_id, state, tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    child_file = tmp_path / "child-pid.txt"
    script = tmp_path / "fake_worker.py"
    script.write_text(
        "import pathlib, subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(40)'])\n"
        "pathlib.Path(sys.argv[1]).write_text(str(child.pid))\n"
        "if sys.argv[2]: print(sys.argv[2], flush=True)\n"
        "for _ in range(200):\n"
        "    print('stdout noise without progress', flush=True)\n"
        "    time.sleep(0.1)\n"
    )
    event = "" if state == "stale" else json.dumps({
        "type": "tool_execution_start", "toolCallId": "fixture", "toolName": "shell" if state == "wedged_tool" else "",
        "args": {"token": "fixture-secret"},
    })
    command = [sys.executable, str(script), str(child_file), event]

    async def watch(task, start):
        return ProgressWatch(RunLimits(1, 40, 1), start, {})

    monkeypatch.setattr(registry, "_cli_progress_watch", watch)
    if backend_id == "pi":
        from distr.core.pi_rpc import PiRpcSession

        monkeypatch.setattr(PiRpcSession, "find_pi", staticmethod(lambda: sys.executable))
        monkeypatch.setattr(registry, "_pi_print_command", lambda *_: command)
        backend = registry.PiBackend()
    else:
        class SyntheticBackend(registry.OneShotCliBackend):
            id = "synthetic"
            name = "Fixture"
            structured_jsonl = True

            def setup_status(self):
                return SimpleNamespace(ready=True, path=sys.executable)

            def _build_command(self, path, task):
                return command

        backend = SyntheticBackend()
    events = []
    task = ProjectTask(project_id=99, project_name="Fixture", folder=str(work),
                       instruction="Synthetic worker", origin="development")
    result = asyncio.run(asyncio.wait_for(backend.send_task(task, events.append), timeout=8))
    assert not result.success
    assert result.diagnostics["incomplete_report"]["run_status"] == state
    assert "fixture-secret" not in str(result.to_dict())
    assert any(event["type"] == "backend_run_incomplete" for event in events)
    pid = int(child_file.read_text())
    try:
        os.kill(pid, 0)  # Existence probe for this fixture's child, not a signal.
    except ProcessLookupError:
        pass
    else:
        # Linux may briefly retain an already stopped orphan as a zombie.
        stat = Path(f"/proc/{pid}/stat")
        assert stat.exists() and stat.read_text().split(") ", 1)[1].startswith("Z")


def test_tracked_worker_can_finish_after_its_old_wall_clock(tmp_path, monkeypatch):
    script = tmp_path / "working.py"
    script.write_text(
        "import pathlib, time\n"
        "for tick in range(4):\n"
        "    pathlib.Path('progress.txt').write_text(str(tick))\n"
        "    time.sleep(0.45)\n"
        "print('Finished', flush=True)\n"
    )
    work = tmp_path / "checkout"
    work.mkdir()

    class SyntheticBackend(registry.OneShotCliBackend):
        id = "synthetic"
        name = "Fixture"

        def setup_status(self):
            return SimpleNamespace(ready=True, path=sys.executable)

        def _build_command(self, path, task):
            return [path, str(script)]

    async def watch(task, start):
        return ProgressWatch(RunLimits(1, 40, 1), start, {})

    monkeypatch.setattr(registry, "_cli_progress_watch", watch)
    task = ProjectTask(project_id=99, project_name="Fixture", folder=str(work),
                       instruction="Synthetic worker", origin="development",
                       adapter_options={"timeout_seconds": 1})
    result = asyncio.run(asyncio.wait_for(SyntheticBackend().send_task(task), timeout=8))
    assert result.success
    assert result.output == "Finished"
