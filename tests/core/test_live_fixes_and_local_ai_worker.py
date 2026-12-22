"""Verification tests for live dogfooding fixes and the resident Apple Silicon Local AI Worker."""

from __future__ import annotations

import inspect
import os
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from distr.core.agent.command_handler import _cmd_push_to_talk_start
from distr.core.agent.services.live import actuator as actuator_mod
from distr.core.agent.services.live import target_resolver as tr_mod
from distr.core.local_ai_worker import LocalAIWorkerClient


def test_actuator_navigate_uses_execute_live_desktop_tool_not_bg_keyboard():
    src = inspect.getsource(actuator_mod.BaseJumpActuator.act)
    assert "bg.keyboard" not in src
    assert 'execute_live_desktop_tool, "type_text"' in src


def test_openrouter_vision_disables_reasoning_effort_to_prevent_empty_retries():
    src = inspect.getsource(tr_mod._call_configured_vision_model_with_usage)
    assert '"effort": "none"' in src
    assert '"exclude": True' in src


def test_push_to_talk_start_is_threadsafe_and_survives_service_runtime_errors():
    scheduled = []

    class _FakeLoop:
        def is_running(self):
            return True

        def call_soon_threadsafe(self, fn, *args):
            scheduled.append((fn, args))

        def call_later(self, delay, cb):
            return None

    bad_tts = MagicMock()
    bad_tts.set_ptt_active.side_effect = RuntimeError("loop closed")
    session = SimpleNamespace(
        logger=MagicMock(),
        ptt_active=False,
        _ptt_for_dictation=False,
        _ptt_release_handle=None,
        llm_service=MagicMock(),
        tts_service=bad_tts,
        s2s_service=None,
        stt_service=MagicMock(),
        runner=SimpleNamespace(_loop=_FakeLoop()),
        transport=None,
    )
    # Must not raise even when tts_service.set_ptt_active raises RuntimeError
    _cmd_push_to_talk_start(session, {"for_dictation": False})
    assert session.ptt_active is True
    assert len(scheduled) == 1


def test_resident_local_ai_worker_uds_lifecycle_and_health():
    sock = f"/tmp/dai-local-ai-test-{os.getpid()}-{int(time.time() * 1000)}.sock"
    client = LocalAIWorkerClient(sock_path=sock)
    try:
        health = client.start(timeout_s=5.0)
        assert health["ok"] is True
        assert isinstance(health["pid"], int)
        assert "mlx_available" in health

        # Second health call over persistent socket is sub-millisecond
        t0 = time.perf_counter()
        h2 = client.health(timeout_s=1.0)
        rtt_ms = (time.perf_counter() - t0) * 1000.0
        assert h2["ok"] is True
        assert rtt_ms < 25.0
    finally:
        client.stop()

    assert not os.path.exists(sock)
