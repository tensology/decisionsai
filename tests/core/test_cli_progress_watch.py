"""Progress deadlines and cleanup for tracked CLI workers."""

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from distr.core.project_cli_backends import registry
from distr.core.project_cli_backends.base import ProjectTask
from distr.core.project_cli_backends.progress_watch import ProgressWatch
from distr.core.workflow.run_limits import RunLimits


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
