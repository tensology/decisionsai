"""Chat execute_code uses a short killable bound and escalates long jobs."""
from __future__ import annotations

import time
from types import SimpleNamespace

from hypothesis import given, strategies as st

from distr.core.agent.bulk_job_escalation import looks_like_long_execute_code
from distr.core.agent.tools.system.execute_code import ExecuteCodeTool
from distr.core.agent.tools.system.execute_code_runner import (
    DEFAULT_CHAT_EXECUTE_CODE_TIMEOUT_S,
    chat_execute_code_timeout_s,
)


def test_default_chat_timeout_is_short_and_configurable(monkeypatch):
    monkeypatch.delenv("DECISIONS_EXECUTE_CODE_CHAT_TIMEOUT_S", raising=False)
    assert chat_execute_code_timeout_s() == DEFAULT_CHAT_EXECUTE_CODE_TIMEOUT_S
    assert 10.0 <= DEFAULT_CHAT_EXECUTE_CODE_TIMEOUT_S <= 15.0
    monkeypatch.setenv("DECISIONS_EXECUTE_CODE_CHAT_TIMEOUT_S", "1.5")
    assert chat_execute_code_timeout_s() == 1.5


def test_hanging_chat_code_is_killed_and_reports_timeout(monkeypatch):
    monkeypatch.setenv("DECISIONS_EXECUTE_CODE_CHAT_TIMEOUT_S", "0.4")
    started = time.monotonic()
    out = ExecuteCodeTool()._run(
        code="import time\ndeadline = time.time() + 8\nwhile time.time() < deadline:\n    pass\n"
    )
    elapsed = time.monotonic() - started
    assert "timed out" in out.lower()
    assert elapsed < 5.0


def test_declared_long_sleep_is_escalated_instead_of_blocking(monkeypatch):
    monkeypatch.setenv("DECISIONS_EXECUTE_CODE_CHAT_TIMEOUT_S", "12")
    queued = {}

    class _FakeQueue:
        def enqueue(self, title, fn, **kwargs):
            queued["title"] = title
            queued["fn"] = fn
            return SimpleNamespace(job_id="job42")

    monkeypatch.setattr(
        "distr.core.agent.job_queue.get_agent_job_queue",
        lambda: _FakeQueue(),
    )
    started = time.monotonic()
    out = ExecuteCodeTool()._run(code="import time\ntime.sleep(30)\n")
    elapsed = time.monotonic() - started
    assert "queued background code job" in out.lower()
    assert "#job42" in out
    assert elapsed < 3.0
    assert queued["fn"] is not None


@given(seconds=st.floats(min_value=12.0, max_value=120.0, allow_nan=False, allow_infinity=False))
def test_sleep_at_or_above_chat_bound_is_a_long_job(seconds):
    code = f"import time\ntime.sleep({seconds})\n"
    assert looks_like_long_execute_code(code, chat_timeout_s=12.0) is True


@given(seconds=st.floats(min_value=0.0, max_value=1.0, allow_nan=False, allow_infinity=False))
def test_short_sleep_stays_on_the_chat_path(seconds):
    code = f"import time\ntime.sleep({seconds})\n"
    assert looks_like_long_execute_code(code, chat_timeout_s=12.0) is False
