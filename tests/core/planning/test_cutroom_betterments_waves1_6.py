"""Regression tests for Cutroom Betterments Waves 1 through 6."""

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

from distr.core.planning import (
    blender_3d_layer,
    chat_tools,
    cutroom_audio,
    cutroom_edit,
    cutroom_elements,
    cutroom_ops,
    cutroom_sidecar,
    final_render,
    interface_conventions,
    plan_tools,
    stencil_ops,
    timeline_export,
)


def _make_wav_bytes(duration_s: float = 1.0, freq_hz: float = 440.0, sample_rate: int = 16000) -> bytes:
    n = int(duration_s * sample_rate)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        frames = bytearray()
        for i in range(n):
            v = int(12000 * math.sin(2.0 * math.pi * freq_hz * i / sample_rate))
            frames.extend(struct.pack("<h", v))
        wf.writeframes(bytes(frames))
    return buf.getvalue()


def test_wave1_security_annotation_carry_pinned_notes_and_sidecar(tmp_path: Path):
    # 1. Playwright export URL isolation blocks file:///etc/passwd and localhost SSRF
    media_dir = tmp_path / "media" / "hyperframes" / "intro"
    media_dir.mkdir(parents=True)
    idx_html = media_dir / "index.html"
    idx_html.write_text("<html></html>", encoding="utf-8")

    assert timeline_export._is_allowed_export_url("data:text/html,hi", tmp_path) is True
    assert timeline_export._is_allowed_export_url(idx_html.as_uri(), tmp_path) is True
    assert timeline_export._is_allowed_export_url("file:///etc/passwd", tmp_path) is False
    assert timeline_export._is_allowed_export_url("http://127.0.0.1:8765/api/settings", tmp_path) is False

    # 2. carry_annotations preserves Cutroom # decisions-board-* headers when LLM omits them
    prev = (
        '# decisions-board-layers: [{"id":"c1","kind":"card","title":"Hello","start":0,"duration":3}]\n'
        '# decisions-board-markers: [{"id":"m1","time":1.5,"title":"Beat 1"}]\n'
        "# decisions-board-duration: 12.00\n"
        'screen "Shot 1" id=shot1 route="/shot/shot1"\n'
        '  header "Shot 1"\n'
        '# decisions-flow: {"nodes":{"shot1":{"start_s":0,"end_s":12}}}\n'
    )
    edited_without_headers = (
        'screen "Shot 1 Updated" id=shot1 route="/shot/shot1"\n'
        '  header "Shot 1 Updated"\n'
    )
    repaired, warnings = interface_conventions.carry_annotations(prev, edited_without_headers, "wire")
    assert "# decisions-board-layers:" in repaired
    assert "# decisions-board-markers:" in repaired
    assert "# decisions-board-duration: 12.00" in repaired
    assert any("Preserved Cutroom" in w for w in warnings)

    # 3. save_plan_setup preserves pinned_notes
    setup = stencil_ops.save_plan_setup(tmp_path, {"plan_type": "video", "pinned_notes": [{"id": "n1", "text": "Keep pace snappy"}]})
    assert setup["pinned_notes"] == [{"id": "n1", "text": "Keep pace snappy"}]
    reloaded = stencil_ops.load_plan_setup(tmp_path)
    assert reloaded["pinned_notes"] == [{"id": "n1", "text": "Keep pace snappy"}]

    # 4. Companion sidecar offloads >24 KB inline blobs and rehydrates cleanly
    huge_html = "<div>" + ("A" * 30_000) + "</div>"
    layers = [{"id": "w1", "kind": "widget", "start": 0, "duration": 3, "html": huge_html}]
    slim, offloaded = cutroom_sidecar.offload_heavy_layers(layers, planning_dir=tmp_path, board_id=64)
    assert offloaded is True
    assert "html" not in slim[0]
    assert slim[0]["_sidecar_ref"] == "w1"
    restored = cutroom_sidecar.hydrate_layers(slim, planning_dir=tmp_path, board_id=64)
    assert restored[0]["html"] == huge_html


def test_wave3_elements_font_and_lufs_audio_mix(tmp_path: Path):
    doc, _ = cutroom_elements.build_element_doc(
        {"kind": "card", "title": "Local AI", "subtitle": "Zero key", "font_family": "Inter"},
        width=1280,
    )
    assert "Space Grotesk" not in doc
    assert "Quicksand" in doc
    assert "font-family:Inter" in doc

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg not installed")
    wav_in = tmp_path / "voice.wav"
    wav_in.write_bytes(_make_wav_bytes(1.0, 440.0))
    mixed = timeline_export._build_audio_mix(
        ffmpeg,
        tmp_dir=tmp_path,
        audio_tracks=[{"path": wav_in, "start": 0.0, "source_start": 0.0, "duration": 1.0, "volume": 1.0, "muted": False, "is_music": False}],
        total_duration=1.0,
        normalize_lufs=True,
    )
    assert mixed is not None and mixed.is_file() and mixed.stat().st_size > 1000


def test_wave4_kokoro_tts_routing_and_parakeet_vtt_transcription(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    wav_bytes = _make_wav_bytes(0.8, 520.0, sample_rate=24000)
    monkeypatch.setattr(cutroom_edit, "load_settings_from_db", lambda: {})
    monkeypatch.setattr(cutroom_edit, "_synthesize_kokoro_wav", lambda text, settings, **kw: wav_bytes)

    out_wav, actual_s, delta_s, used_provider = cutroom_edit.voice_preview_with_provider(
        "Welcome to DecisionsAI Cutroom.", 2.0, provider="auto"
    )
    assert used_provider == "kokoro"
    assert len(out_wav) == len(wav_bytes)
    assert 0.75 <= actual_s <= 0.85
    assert delta_s < 0

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg not installed")

    # Build a WAV with 0.6s tone + 0.7s silence + 0.6s tone to test silence detection + VTT transcription
    sr = 16000
    tone = [int(14000 * math.sin(2.0 * math.pi * 440.0 * i / sr)) for i in range(int(0.6 * sr))]
    silence = [0] * int(0.7 * sr)
    samples = tone + silence + tone
    src_wav = tmp_path / "narration.wav"
    with wave.open(str(src_wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(struct.pack(f"<{len(samples)}h", *samples))

    silences = cutroom_audio.detect_silence_ranges(src_wav, noise_db=-38.0, min_silence_s=0.4)
    assert len(silences) >= 1

    class _FakeOnnxEngine:
        def __init__(self) -> None:
            self.calls = 0

        def transcribe_float32(self, arr, *, sample_rate: int = 16000) -> str:
            self.calls += 1
            return f"Spoken segment {self.calls}"

    vtt_out = tmp_path / "captions" / "narration.vtt"
    res = cutroom_audio.transcribe_media_to_vtt(src_wav, output_vtt_path=vtt_out, engine=_FakeOnnxEngine())
    assert res["ok"] is True
    assert res["cue_count"] >= 2
    assert vtt_out.is_file()
    vtt_txt = vtt_out.read_text(encoding="utf-8")
    assert vtt_txt.startswith("WEBVTT")
    assert "Spoken segment 1" in vtt_txt and "Spoken segment 2" in vtt_txt


def test_wave5_blender_schema_unification_and_trimmed_seam_extraction(tmp_path: Path):
    spec, _ = blender_3d_layer._overlay_spec_dict(
        {"entity_kind": "device", "camera_move": "orbit", "accent_color": "#f97316", "duration": 3.0},
        project_folder=tmp_path,
    )
    hero = spec["scene_blueprint"]["entities"][0]
    assert hero["kind"] == "device"
    assert isinstance(hero["color"], list) and len(hero["color"]) == 4
    assert hero["color"][0] > 0.9 and hero["material"] == "metallic"
    assert hero["rotation_deg"] == [0.0, 0.0, 0.0]
    assert hero["rotation_end_deg"] == [0.0, 0.0, 28.0]

    # Verify trimmed seam extraction on a real 3-second synthetic MP4
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg not installed")
    vid = tmp_path / "seg-00.mp4"
    subprocess.run(
        [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=blue:s=320x180:r=25:d=3.0", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(vid)],
        check=True,
        capture_output=True,
    )
    seam_png = final_render.extract_last_frame(vid, tmp_path / "seg-00-last.png", at_seconds=1.2)
    assert seam_png.is_file() and seam_png.stat().st_size > 200


def test_wave6_multi_step_agentic_cutroom_ops_and_plan_tools():
    base_wire = (
        "# decisions-board-duration: 10.00\n"
        '# decisions-board-layers: [{"id":"v1","kind":"audio","stem":"voice","start":0,"duration":4.0}]\n'
        'screen "Intro (0s-10s)" id=shot1 route="/shot/shot1"\n'
        '  header "Intro"\n'
        '# decisions-flow: {"nodes":{"shot1":{"start_s":0,"end_s":10,"order":0,"media_path":"videos/intro.mp4","source_start":1.5,"volume":0.9}}}\n'
    )
    ops = [
        {"op": "split_shot", "shot_key": "shot1", "split_at_s": 4.0},
        {"op": "trim_shot", "shot_key": "shot1", "end_s": 3.0, "ripple": True},
        {"op": "add_marker", "time_s": 3.0, "title": "Drop"},
        {"op": "add_layer", "layer": {"id": "logo1", "kind": "svg", "svg": "<svg/>", "start": 0.5, "duration": 2.0, "x": 50, "y": 20, "width_pct": 24}},
        {"op": "update_layer", "layer_id": "v1", "fields": {"fade_in": 0.25, "stem": "voice"}},
    ]
    diff = cutroom_ops.plan_cutroom_diff(base_wire, ops)
    assert diff["ok"] is True
    assert diff["before_shots"] == 1 and diff["after_shots"] == 2
    assert diff["after_layers"] == 2
    assert diff["after_markers"] == 1
    assert diff["after_duration_s"] == 9.0

    inspected = cutroom_ops.inspect_timeline(diff["next_content"])
    shot_b = next(s for s in inspected["shots"] if s["key"] == "shot1_b")
    assert shot_b["media_path"] == "videos/intro.mp4"
    # Orig source_start 1.5 + (4.0 - 0.0) = 5.5
    assert shot_b["source_start"] == 5.5
    # Rippled -1.0s when shot1 trimmed from 4.0 -> 3.0
    assert shot_b["start_s"] == 3.0 and shot_b["end_s"] == 9.0

    logo = next(l for l in inspected["layers"] if l["id"] == "logo1")
    assert logo["kind"] == "image"

    assert "cutroom_inspect" in plan_tools.TOOL_SCHEMAS
    assert "cutroom_edit_ops" in plan_tools.DISPATCH
