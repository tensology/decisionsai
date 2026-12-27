"""Phase 3 tests: IdleModelReaper auto-unload, lazy reload, and zero heavy ML in web control plane."""

from __future__ import annotations

import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

from distr.core.ml_lifecycle import IdleModelReaper


def test_idle_model_reaper_unloads_after_timeout_and_respects_touch(monkeypatch):
    monkeypatch.setenv("DECISIONS_ML_IDLE_UNLOAD_SECONDS", "10")
    reaper = IdleModelReaper()
    unloaded = []

    reaper.register("whisper_stt", lambda: unloaded.append("whisper_stt"))
    t0 = time.monotonic()

    # Not idle yet
    assert reaper.reap_idle(now=t0 + 5.0) == []
    assert unloaded == []

    # Touch refreshes last_used
    reaper.touch("whisper_stt")
    assert reaper.reap_idle(now=t0 + 9.0) == []

    # Idle past timeout -> unloads once
    assert reaper.reap_idle(now=t0 + 25.0) == ["whisper_stt"]
    assert unloaded == ["whisper_stt"]
    # Already unloaded -> does not call unload_fn again
    assert reaper.reap_idle(now=t0 + 50.0) == []
    assert unloaded == ["whisper_stt"]

    # Touch after lazy reload marks it loaded again
    reaper.touch("whisper_stt")
    stats = reaper.stats()
    assert stats["total_unloads"] == 1
    assert stats["models"]["whisper_stt"]["loaded"] is True


def test_idle_model_reaper_disabled_when_timeout_zero(monkeypatch):
    monkeypatch.setenv("DECISIONS_ML_IDLE_UNLOAD_SECONDS", "0")
    reaper = IdleModelReaper()
    unloaded = []
    reaper.register("sbert", lambda: unloaded.append("sbert"))
    assert reaper.reap_idle(now=time.monotonic() + 99999.0) == []
    assert unloaded == []


def test_whisper_idle_unload_and_lazy_reload(monkeypatch):
    import numpy as np
    from distr.core.agent.services.stt import whisper as whisper_mod

    created = []

    class _FakeModel:
        def __init__(self, path, **kwargs):
            created.append(path)

        def transcribe(self, audio_np, **kwargs):
            return ["ok"]

    monkeypatch.setattr(whisper_mod, "pwc", SimpleNamespace(Model=_FakeModel))
    svc = object.__new__(whisper_mod.WhisperSTTService)
    svc.model_path = "tiny.en"
    svc.model = _FakeModel("tiny.en")
    svc._model_transcribe_lock = None
    svc._reaper_key = "test_whisper"

    # Idle unload clears self.model
    svc._unload_idle_model()
    assert svc.model is None

    # Next transcription lazily reloads model and succeeds
    result = svc._transcribe_audio_np(np.zeros(160, dtype=np.float32))
    assert result == ["ok"]
    assert svc.model is not None
    assert created == ["tiny.en", "tiny.en"]


def test_web_server_control_plane_imports_no_heavy_ml_modules():
    code = (
        "import sys, distr.gui.web.server; "
        "heavy = [m for m in ('torch', 'transformers', 'sentence_transformers', 'cv2', 'scipy', 'onnxruntime', 'chromadb', 'pipecat') if m in sys.modules]; "
        "assert not heavy, f'Heavy ML modules imported in web control plane: {heavy}'"
    )
    res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr or res.stdout
