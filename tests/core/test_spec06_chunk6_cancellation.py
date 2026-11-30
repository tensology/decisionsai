"""Offline thread deadlines must not claim that cancellation killed a worker."""
import asyncio
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from distr.core.workflow.run_limits import RunLimits


def agent_fixture():
    from distr.core.workflow_agent import WorkflowAgent

    agent = object.__new__(WorkflowAgent)
    agent._shutdown = False
    agent._messages = []
    agent._computer_use_mode = False
    agent._run_limits = RunLimits(.02, 40, .02)
    agent._append_assistant_with_tool_calls = Mock()
    agent._append_tool_result = Mock()
    return agent


@pytest.mark.parametrize("cooperative", [True, False])
def test_tool_thread_stop_is_incomplete_and_token_reaches_supported_tool(monkeypatch, cooperative):
    saved = []
    monkeypatch.setattr("distr.core.agent.loop_guard.record_provider_stop", lambda chat, report: saved.append(report.copy()))
    release, finished = threading.Event(), threading.Event()
    tokens = []

    def run(*, cancellation_event):
        tokens.append(cancellation_event)
        try:
            (cancellation_event if cooperative else release).wait(5)
            return "Finished successfully"
        finally:
            finished.set()

    agent = agent_fixture()
    agent._tools_dict = {"blocking": SimpleNamespace(_run=run)}

    async def reply():
        return "", [{"name": "blocking", "arguments": {}}]

    agent._call_llm_with_tools = reply
    started = time.monotonic()
    try:
        output = asyncio.run(agent.execute("Synthetic instruction"))
        assert time.monotonic() - started < 2
        assert "INCOMPLETE" in output
        assert saved[0]["outcome"] == "INCOMPLETE"
        assert saved[0]["thread_termination"] == "unconfirmed"
        assert "Python cannot kill" in saved[0]["reason"]
        assert tokens == [agent.progress_watch.cancellation_event]
        assert tokens[0].is_set()
        assert agent._append_tool_result.call_count == 0
        if cooperative:
            assert finished.wait(1)
        else:
            assert not finished.is_set()
    finally:
        release.set()
        assert finished.wait(1)


def test_blocking_provider_thread_returns_incomplete_without_waiting_for_thread(monkeypatch):
    saved = []
    monkeypatch.setattr("distr.core.agent.loop_guard.record_provider_stop", lambda chat, report: saved.append(report.copy()))
    release, finished = threading.Event(), threading.Event()
    agent = agent_fixture()

    def reply():
        try:
            release.wait(5)
            return "Finished successfully", []
        finally:
            finished.set()

    agent._call_llm_sync = reply
    try:
        started = time.monotonic()
        output = asyncio.run(agent.execute("Synthetic instruction"))
        assert time.monotonic() - started < 2
        assert "INCOMPLETE" in output
        assert saved[0]["thread_termination"] == "unconfirmed"
        assert not finished.is_set()
    finally:
        release.set()
        assert finished.wait(1)


def test_shutdown_signals_cooperative_worker_and_refuses_late_success(monkeypatch):
    monkeypatch.setattr("distr.core.agent.loop_guard.record_provider_stop", lambda *args: None)
    agent = agent_fixture()
    agent._tools = []
    agent._tools_dict = {}
    agent._provider = agent._model = "synthetic"

    def reply():
        agent.shutdown()
        return "Finished successfully", []

    agent._call_llm_sync = reply
    output = asyncio.run(agent.execute("Synthetic instruction"))
    assert agent.progress_watch.cancellation_event.is_set()
    assert "INCOMPLETE" in output
    assert agent.last_stop_report["run_status"] == "interrupted"
