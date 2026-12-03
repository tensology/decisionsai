"""One macOS helper switches the actual playback and capture paths live."""

from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest

from distr.core.agent.session import AgentSession


class _Stub:
    """Minimal carrier for _resolve_audio_backend."""

    _resolve_audio_backend = AgentSession._resolve_audio_backend

    def __init__(self, settings: dict) -> None:
        self.settings = settings


def _backend(settings: dict, hands_free: bool, monkeypatch, env: str = "") -> str:
    if env:
        monkeypatch.setenv("DECISIONS_AUDIO_BACKEND", env)
    else:
        monkeypatch.delenv("DECISIONS_AUDIO_BACKEND", raising=False)
    stub = _Stub(settings)
    stub.is_hands_free = hands_free
    return stub._resolve_audio_backend()


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS backend policy")
def test_auto_uses_one_backend_so_the_aec_switch_can_toggle_live(monkeypatch):
    assert _backend({"audio_backend": "auto"}, False, monkeypatch) == "vpio"
    assert _backend({"audio_backend": "auto"}, True, monkeypatch) == "vpio"


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS backend policy")
def test_explicit_backend_setting_still_wins(monkeypatch):
    assert _backend({"audio_backend": "vpio"}, False, monkeypatch) == "vpio"
    assert _backend({"audio_backend": "sdapm"}, True, monkeypatch) == "sdapm"


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS backend policy")
def test_env_override_wins_over_everything(monkeypatch):
    assert _backend({"audio_backend": "sdapm"}, True, monkeypatch, env="vpio") == "vpio"


def test_legacy_mediadevices_setting_maps_to_auto(monkeypatch):
    monkeypatch.delenv("DECISIONS_AUDIO_BACKEND", raising=False)
    stub = _Stub({"audio_backend": "mediadevices"})
    stub.is_hands_free = False
    assert stub._resolve_audio_backend() in ("sdapm", "vpio", "portaudio")


def test_backend_setting_is_validated():
    """The exposed setting must reject nonsense instead of writing it."""
    from distr.core.services.settings_service import save_audio_settings

    data = SimpleNamespace(
        input_device="System Default",
        output_device="System Default",
        remember_audio_settings=False,
        audio_backend="nonsense",
    )
    with pytest.raises(ValueError):
        save_audio_settings(data)
