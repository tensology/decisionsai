"""Regression tests for instant-boot startup optimizations."""

from __future__ import annotations

import os
import pickle
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from distr.core.ipc_shared_dict import SharedFileDict


def test_shared_file_dict_roundtrip_and_pickle(tmp_path):
    store_path = tmp_path / "ipc_test.state"
    d1 = SharedFileDict(path=str(store_path))
    d1["screens"] = [{"screen_number": 1, "geometry": {"x": 0, "y": 0, "width": 1920, "height": 1080}}]
    assert "screens" in d1
    assert len(d1) == 1

    # Simulate passing across multiprocessing spawn via pickle
    d2 = pickle.loads(pickle.dumps(d1))
    assert d2.get("screens") == d1["screens"]

    # Mutate from second handle and verify first handle invalidates stat cache
    d2["confirm_1"] = {"confirmed": True}
    assert d1["confirm_1"] == {"confirmed": True}
    assert d1.pop("confirm_1") == {"confirmed": True}
    assert "confirm_1" not in d2

    # Non-JSON value falls back to pickle cleanly
    d1["set_val"] = {1, 2, 3}
    assert d2["set_val"] == {1, 2, 3}

    d1.shutdown()
    assert not store_path.exists()


def test_main_module_defers_heavy_imports():
    """Importing distr.app.main must not eagerly pull pyautogui, cv2, sounddevice, or telegram manager."""
    code = (
        "import sys, distr.app.main; "
        "loaded = [m for m in ('pyautogui', 'cv2', 'sounddevice', 'distr.core.integrations.telegram.manager') if m in sys.modules]; "
        "assert not loaded, f'Eagerly imported on boot: {loaded}'"
    )
    res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr or res.stdout


def test_fetch_all_models_does_not_clear_openrouter_cache(monkeypatch):
    from distr.core import fetch_all_models as fam

    cleared = []
    monkeypatch.setattr(
        "distr.gui.utils.get_openrouter_models.clear_openrouter_cache",
        lambda: cleared.append(True),
        raising=False,
    )
    monkeypatch.setattr(
        "distr.gui.utils.get_ollama_models.fetch_and_cache_ollama_models",
        lambda: ["qwen3"],
    )
    monkeypatch.setattr(fam, "load_settings_from_db", lambda: {"openrouter_enabled": False})

    result = fam.fetch_all_models()
    assert result["ollama"]["success"] is True
    assert cleared == []


def test_decisions_sh_has_fastpath_and_preserves_pycache():
    script = Path("bin/decisions.sh").read_text(encoding="utf-8")
    assert "_compute_boot_fingerprint" in script
    assert "FASTPATH_STAMP_FILE" in script
    assert 'if [ "$CLEAN_PYCACHE" = "1" ]' in script
    res = subprocess.run(["bash", "-n", "bin/decisions.sh"], capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr


def test_agent_session_create_services_runs_parallel_waves(monkeypatch):
    from distr.core.agent.session import AgentSession
    from distr.core.agent import service_factory

    order = []
    session = object.__new__(AgentSession)
    session.logger = MagicMock()
    session.config = {
        "tts": {"engine": "kokoro", "voice_name": "af_heart"},
        "llm": {"engine": "ollama", "model_name": "qwen3"},
        "stt": {"engine": "whisper"},
    }
    session.settings = {}
    session.chat_manager = MagicMock()
    session.event_queue = MagicMock()
    session.command_queue = MagicMock()
    session.confirmation_results_dict = {}
    session.stt_service = None
    session.llm_service = None
    session.tts_service = None
    session.s2s_service = None

    def fake_stt():
        session.stt_service = SimpleNamespace(name="stt")
        order.append("stt")

    def fake_llm():
        session.llm_service = MagicMock()
        order.append("llm")

    def fake_tts():
        assert session.stt_service is not None
        session.tts_service = SimpleNamespace(name="tts")
        order.append("tts")

    session._create_stt_service = fake_stt
    session._create_llm_service_only = fake_llm
    session._create_tts_service_only = fake_tts
    session._create_s2s_service = lambda: order.append("s2s")
    session._load_custom_voice_personality = lambda *a: None
    session._load_agent_role = lambda: "assistant"

    monkeypatch.setattr(service_factory, "resolve_agent_name_from_tts_config", lambda *a: "Heart")
    monkeypatch.setattr(service_factory, "update_agent_name_on_llm", lambda *a: None)
    monkeypatch.setattr("distr.core.agent.tools.loader.warm_tool_cache", lambda **kw: order.append("tools"))
    monkeypatch.setattr("distr.core.mcp.runtime.init_mcp_stack", lambda: order.append("mcp"))

    AgentSession._create_services(session)

    assert set(order[:3]) == {"stt", "tools", "mcp"}
    assert set(order[3:5]) == {"llm", "tts"}
    assert order[-1] == "s2s"
    session.llm_service.set_tts_service.assert_called_once_with(session.tts_service)
