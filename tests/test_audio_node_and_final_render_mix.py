"""Tests for generative Audio node catalog/execution and FFmpeg audio-layer mixing in final_render."""

from __future__ import annotations

import io
import json
import math
import shutil
import struct
import subprocess
import wave
from pathlib import Path

import pytest

from distr.core.planning import final_render, gen_models


def _make_wav_bytes(duration_s: float = 1.0, freq_hz: float = 440.0, rate: int = 24000) -> bytes:
    buf = io.BytesIO()
    n_frames = int(rate * duration_s)
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        frames = bytearray()
        for i in range(n_frames):
            val = int(12000 * math.sin(2.0 * math.pi * freq_hz * i / rate))
            frames += struct.pack("<h", val)
        wf.writeframes(bytes(frames))
    return buf.getvalue()


def _make_test_mp4(path: Path, duration_s: float = 3.0) -> None:
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg, "ffmpeg is required for this test"
    subprocess.run(
        [
            ffmpeg, "-y", "-v", "error",
            "-f", "lavfi", "-i", f"color=c=0x1e293b:s=320x180:d={duration_s:.2f}:r=24",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path),
        ],
        check=True, capture_output=True, timeout=30,
    )


def _probe_streams(path: Path) -> dict:
    ffprobe = shutil.which("ffprobe")
    assert ffprobe, "ffprobe is required for this test"
    proc = subprocess.run(
        [ffprobe, "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
        check=True, capture_output=True, text=True, timeout=15,
    )
    return json.loads(proc.stdout)


def test_audio_models_in_catalog():
    models_off = gen_models.list_generative_models(settings={})
    audio_off = [m for m in models_off if m["kind"] == "audio"]
    assert {m["id"] for m in audio_off} >= {"pixazo:voxcpm", "pixazo:elevenlabs-tts", "pixazo:vibevoice"}
    assert all(m["available"] is False for m in audio_off)

    models_on = gen_models.list_generative_models(settings={"pixazo_key": "test-key"})
    audio_on = [m for m in models_on if m["kind"] == "audio"]
    assert all(m["available"] is True for m in audio_on)


def test_run_generative_audio_node_dry_run_and_write(tmp_path: Path, monkeypatch):
    dry = gen_models.run_generative_node(
        tmp_path,
        screen_key="gen-55-n10",
        model_id="pixazo:voxcpm",
        prompt="Welcome to Decisions AI.",
        dry_run=True,
        settings={"pixazo_key": "test-key"},
    )
    assert dry["dry_run"] is True
    assert dry["available"] is True
    assert dry["kind"] == "audio"
    assert not (tmp_path / "gen-55-n10.wav").exists()

    wav_bytes = _make_wav_bytes(duration_s=1.2, freq_hz=520.0)
    monkeypatch.setattr(gen_models, "_pixazo_audio", lambda spec, prompt, api_key, cfg: wav_bytes)

    res = gen_models.run_generative_node(
        tmp_path,
        screen_key="gen-55-n10",
        model_id="pixazo:voxcpm",
        prompt="Welcome to Decisions AI.",
        dry_run=False,
        settings={"pixazo_key": "test-key"},
    )
    assert res["ok"] is True
    assert res["kind"] == "audio"
    assert res["ext"] == ".wav"
    assert res["duration_s"] == pytest.approx(1.2, abs=0.1)

    saved = gen_models.audio_path(tmp_path, "gen-55-n10")
    assert saved.is_file()
    assert saved.suffix == ".wav"
    meta = json.loads((tmp_path / "gen-55-n10.audio.json").read_text(encoding="utf-8"))
    assert meta["model"] == "pixazo:voxcpm"
    assert meta["duration_s"] == pytest.approx(1.2, abs=0.1)


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="ffmpeg/ffprobe not installed")
def test_final_render_assemble_mixes_soundtrack_and_audio_layers(tmp_path: Path):
    raw_mp4 = tmp_path / "raw.mp4"
    _make_test_mp4(raw_mp4, duration_s=3.0)

    soundtrack = tmp_path / "soundtrack.wav"
    soundtrack.write_bytes(_make_wav_bytes(duration_s=3.0, freq_hz=220.0))

    layer1 = tmp_path / "layer1.wav"
    layer1.write_bytes(_make_wav_bytes(duration_s=1.0, freq_hz=660.0))

    # Case 1: Main soundtrack + delayed generative audio layer
    out_mixed = tmp_path / "out_mixed.mp4"
    final_render._assemble(
        raw_mp4, out_mixed, duration=3.0, audio=soundtrack, closing=None, closing_at=None,
        audio_layers=[{"path": layer1, "start_s": 1.0, "duration_s": 1.0}],
    )
    info = _probe_streams(out_mixed)
    codec_types = {s["codec_type"] for s in info["streams"]}
    assert codec_types == {"video", "audio"}
    audio_stream = next(s for s in info["streams"] if s["codec_type"] == "audio")
    assert audio_stream["codec_name"] == "aac"
    assert int(audio_stream["sample_rate"]) == 48000
    assert float(info["format"]["duration"]) == pytest.approx(3.0, abs=0.2)

    # Case 2: Generative audio layer only (no main soundtrack), delayed by 0.5s
    out_layer_only = tmp_path / "out_layer_only.mp4"
    final_render._assemble(
        raw_mp4, out_layer_only, duration=3.0, audio=None, closing=None, closing_at=None,
        audio_layers=[{"path": layer1, "start_s": 0.5, "duration_s": 1.0}],
    )
    info2 = _probe_streams(out_layer_only)
    assert {s["codec_type"] for s in info2["streams"]} == {"video", "audio"}
    assert float(info2["format"]["duration"]) == pytest.approx(3.0, abs=0.2)
