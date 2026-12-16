"""Tests for Cutroom 3D, Hybrid Production Mode, Hardening, and AI Chatbot 3D/Voice Control."""

from __future__ import annotations

import contextlib
import io
import json
import math
import shutil
import struct
import subprocess
import wave
from pathlib import Path

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from distr.core.db import Base
from distr.core.db.workflow import PlanWorkspace
from distr.core.planning import chat_tools, cutroom_edit, iface_shots, preflight, service, stencil_ops, timeline_export
from distr.core.planning.blender_3d_layer import render_blender_3d_layer
from distr.core.planning.cutroom_3d_templates import THREE_D_TEMPLATES, scaffold_3d_hyperframe
from distr.gui.web.routes.development.planning import register_routes
from distr.gui.web.server import create_app


def _make_wav(path: Path, duration_s: float = 1.4, freq_hz: float = 440.0, rate: int = 24000) -> bytes:
    buf = io.BytesIO()
    n_frames = int(rate * duration_s)
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        frames = bytearray()
        for i in range(n_frames):
            val = int(9000 * math.sin(2.0 * math.pi * freq_hz * i / rate))
            frames += struct.pack("<h", val)
        wf.writeframes(bytes(frames))
    raw = buf.getvalue()
    path.write_bytes(raw)
    return raw


def _make_mp4(path: Path, duration_s: float = 2.0, color: str = "#0f172a") -> None:
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg, "ffmpeg is required"
    wav_tmp = path.with_suffix(".tmp.wav")
    _make_wav(wav_tmp, duration_s=duration_s, freq_hz=330.0)
    try:
        subprocess.run(
            [
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", f"color=c={color}:s=640x360:r=25:d={duration_s}",
                "-i", str(wav_tmp),
                "-shortest",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                str(path),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
    finally:
        wav_tmp.unlink(missing_ok=True)


def _probe(path: Path) -> dict:
    ffprobe = shutil.which("ffprobe")
    assert ffprobe, "ffprobe is required"
    proc = subprocess.run(
        [ffprobe, "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    )
    return json.loads(proc.stdout or "{}")


@pytest.fixture()
def isolated_db(tmp_path: Path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'cutroom_3d.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    @contextlib.contextmanager
    def _session():
        db = factory()
        try:
            yield db
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    import distr.core.db as core_db

    monkeypatch.setattr(core_db, "get_session", _session)
    monkeypatch.setattr(service, "get_session", _session)
    monkeypatch.setattr(iface_shots, "_workspace_dirs", lambda ws_id: (str(tmp_path / "proj"), str(tmp_path / "proj" / ".planning")))
    return _session


def _client() -> TestClient:
    app = FastAPI()
    router = APIRouter(prefix="/api")
    register_routes(router, None)
    app.include_router(router)
    return TestClient(app)


def test_nocache_middleware_forces_revalidation_on_planning_static():
    client = TestClient(create_app())

    for rel in (
        "/static/development/planning/styles.css?v=20261215-3d1",
        "/static/development/planning/shot-timeline.js?v=20261215-3d1",
        "/static/development/styles.css?v=20261215-3d1",
    ):
        resp = client.get(rel)
        assert resp.status_code == 200
        cc = resp.headers.get("cache-control", "").lower()
        assert "no-cache" in cc
        assert "immutable" not in cc


def test_production_mode_and_preflight_and_voice_ripple(isolated_db, tmp_path: Path, monkeypatch):
    proj_dir = tmp_path / "proj"
    (proj_dir / "media" / "audio").mkdir(parents=True, exist_ok=True)
    (proj_dir / "media" / "models").mkdir(parents=True, exist_ok=True)
    (proj_dir / "media" / "models" / "hero.blend").write_bytes(b"BLENDER-test")
    _make_wav(proj_dir / "media" / "audio" / "bed1.wav", duration_s=3.0)
    _make_wav(proj_dir / "media" / "audio" / "bed2.wav", duration_s=3.0)

    pdir = proj_dir / ".planning"
    pdir.mkdir(parents=True, exist_ok=True)

    with isolated_db() as db:
        ws = PlanWorkspace(board_key="decisions:99", root_path=str(pdir))
        db.add(ws)
        db.commit()
        ws_id = int(ws.id)

    layers = [
        {"id": "voice-1", "kind": "audio", "stem": "voice", "name": "Voice Line 1", "start": 0.0, "duration": 1.2, "media_path": "audio/bed1.wav", "lines": [[0.0, 1.2, "Original spoken line."]]},
        {"id": "music-1", "kind": "audio", "stem": "music", "name": "Bed A", "start": 0.0, "duration": 2.5, "media_path": "audio/bed1.wav"},
        {"id": "music-2", "kind": "audio", "stem": "music", "name": "Bed B", "start": 1.0, "duration": 2.0, "media_path": "audio/bed2.wav"},
        {"id": "hf-missing", "kind": "hyperframe", "name": "Missing HF", "start": 0.5, "duration": 2.0, "composition_slug": "does-not-exist"},
        {"id": "b3d-unrendered", "kind": "blender_3d", "name": "Orb", "entity_kind": "orb", "start": 1.5, "duration": 2.0, "blend_path": "models/missing.blend"},
    ]
    board_content = (
        f"# decisions-board-layers: {json.dumps(layers)}\n"
        "# decisions-board-markers: " + json.dumps([{"id": "m1", "time": 2.0, "title": "Beat"}]) + "\n"
        "# decisions-board-duration: 3.00\n"
        '# decisions-flow: {"nodes":{"s1":{"screenKey":"s1","duration":1.2},"s2":{"screenKey":"s2","duration":1.8}}}\n'
        'screen "Intro (0s-1.2s)" {\n  id: "s1"\n}\n'
    )
    created = service.create_item(workspace_id=ws_id, item_type="wireframe", title="Ch1", content=board_content, content_format="wire", source="test")

    client = _client()
    r_bad = client.put(f"/api/workflows/studio/plan-workspaces/{ws_id}/production-mode", json={"production_mode": "invalid"})
    assert r_bad.status_code == 422

    r_mode = client.put(f"/api/workflows/studio/plan-workspaces/{ws_id}/production-mode", json={"production_mode": "hybrid"})
    assert r_mode.status_code == 200
    assert r_mode.json()["production_mode"] == "hybrid"

    loaded_setup = stencil_ops.load_plan_setup(pdir)
    assert loaded_setup["production_mode"] == "hybrid"
    loaded_setup["plan_type"] = "video"
    assert "Production mode is HYBRID" in stencil_ops.setup_prompt_block(loaded_setup)

    r_pf = client.get(f"/api/workflows/studio/plan-workspaces/{ws_id}/preflight")
    assert r_pf.status_code == 200
    pf = r_pf.json()
    codes = {i["code"] for i in pf["issues"]}
    assert {"missing_hyperframe", "unrendered_blender_3d", "missing_blend_file", "overlapping_music"} <= codes
    assert "models/hero.blend" in pf["blend_files"]
    assert pf["production_mode"] == "hybrid"

    # Voice preview overflow metadata + auto-ripple
    wav_bytes = _make_wav(tmp_path / "synth_long.wav", duration_s=1.8, freq_hz=500.0)
    monkeypatch.setattr(cutroom_edit, "load_settings_from_db", lambda: {"fishaudio_key": "test-key"})
    import distr.core.agent.services.tts.fishaudio_client as fa_mod
    monkeypatch.setattr(fa_mod, "synthesize_audio", lambda *a, **kw: wav_bytes)

    out_wav, actual_s, delta_s = cutroom_edit.voice_preview_with_meta("Long spoken line", 1.2, allow_overflow=True)
    assert out_wav == wav_bytes
    assert actual_s == pytest.approx(1.8, abs=0.05)
    assert delta_s == pytest.approx(0.6, abs=0.05)

    rippled_content, applied_delta = cutroom_edit.ripple_voice_slot(board_content, "voice-1", actual_s)
    assert applied_delta == pytest.approx(0.6, abs=0.05)
    rippled_layers = chat_tools._read_board_layers(rippled_content)
    assert next(l for l in rippled_layers if l["id"] == "voice-1")["duration"] == pytest.approx(1.8, abs=0.05)
    assert next(l for l in rippled_layers if l["id"] == "b3d-unrendered")["start"] == pytest.approx(2.1, abs=0.05)

    # AI set_production_mode + update_voice_line
    expanded = chat_tools.expand_cutroom_patches(
        [
            {
                "tool": "patch_cutroom_layers",
                "id": created["id"],
                "layer_patches": [
                    {"op": "set_production_mode", "mode": "presentation"},
                    {"op": "update_voice_line", "layer_id": "voice-1", "line_index": 0, "text": "Updated narration cue."},
                ],
            }
        ],
        {created["id"]: created},
        project_dir=proj_dir,
        planning_dir=pdir,
    )
    assert len(expanded) == 1
    assert stencil_ops.load_plan_setup(pdir)["production_mode"] == "presentation"
    patched_voice = next(l for l in chat_tools._read_board_layers(expanded[0]["content"]) if l["id"] == "voice-1")
    assert patched_voice["lines"][0][2] == "Updated narration cue."


def test_real_blender_alpha_overlay_and_hybrid_mp4_1to1_export(tmp_path: Path):
    proj_dir = tmp_path / "proj"
    (proj_dir / "media" / "clips").mkdir(parents=True, exist_ok=True)
    (proj_dir / "media" / "audio").mkdir(parents=True, exist_ok=True)

    base_mp4 = proj_dir / "media" / "clips" / "bg.mp4"
    _make_mp4(base_mp4, duration_s=2.0, color="#102048")
    voice_wav = proj_dir / "media" / "audio" / "voice.wav"
    music_wav = proj_dir / "media" / "audio" / "music.wav"
    _make_wav(voice_wav, duration_s=1.8, freq_hz=520.0)
    _make_wav(music_wav, duration_s=2.0, freq_hz=220.0)

    # 1. Verify all three deterministic CSS-3D templates scaffold cleanly
    for tpl in THREE_D_TEMPLATES:
        slug = f"test-{tpl}"
        meta = scaffold_3d_hyperframe(
            proj_dir / "media" / "hyperframes" / slug,
            template=tpl,
            title="DecisionsAI 3D",
            subtitle="Deterministic timeline stage",
            badge="3D",
            accent_color="#f97316",
            duration_s=2.0,
        )
        idx_html = (proj_dir / "media" / "hyperframes" / slug / "index.html").read_text(encoding="utf-8")
        assert meta["template"] == tpl
        assert "__timelines" in idx_html
        assert "background: transparent !important" in idx_html

    # 2. AI chat patch auto-scaffolds 3d-camera-tilt + auto-renders real Blender 3D alpha overlay
    base_board = {"id": 10, "item_type": "wireframe", "title": "Hybrid Demo", "content_format": "wire", "content": 'screen "Shot 1 (0s-2s)" {\n  id: "s1"\n}\n'}
    patched = chat_tools.expand_cutroom_patches(
        [
            {
                "tool": "patch_cutroom_layers",
                "id": 10,
                "layer_patches": [
                    {
                        "op": "add_layer",
                        "layer": {
                            "id": "hf-tilt",
                            "kind": "hyperframe",
                            "name": "Tilt UI Card",
                            "template": "3d-camera-tilt",
                            "title": "Hybrid Card",
                            "subtitle": "3D Perspective",
                            "start": 0.0,
                            "duration": 1.6,
                            "x": 28,
                            "y": 50,
                            "width_pct": 44,
                        },
                    },
                    {
                        "op": "add_layer",
                        "layer": {
                            "id": "b3d-orb",
                            "kind": "blender_3d",
                            "name": "3D Glass Orb",
                            "entity_kind": "orb",
                            "camera_move": "orbit_right",
                            "accent_color": "#f97316",
                            "start": 0.0,
                            "duration": 1.2,
                            "fps": 12,
                            "canvas_width": 320,
                            "canvas_height": 180,
                            "x": 74,
                            "y": 50,
                            "width_pct": 38,
                            "transparent": True,
                        },
                    },
                ],
            }
        ],
        {10: base_board},
        project_dir=proj_dir,
    )
    layers_out = chat_tools._read_board_layers(patched[0]["content"])
    hf_layer = next(l for l in layers_out if l["id"] == "hf-tilt")
    b3d_layer = next(l for l in layers_out if l["id"] == "b3d-orb")
    assert hf_layer["composition_slug"] == "hf-tilt"
    assert (proj_dir / "media" / "hyperframes" / "hf-tilt" / "index.html").is_file()

    webm_file = proj_dir / "media" / b3d_layer["media_path"]
    mov_file = proj_dir / "media" / b3d_layer["export_media_path"]
    poster_file = proj_dir / "media" / b3d_layer["poster_path"]
    assert webm_file.is_file() and webm_file.stat().st_size > 1000
    assert mov_file.is_file() and mov_file.stat().st_size > 1000
    assert poster_file.is_file()

    # Check poster.png genuinely contains transparent background (alpha==0) and opaque 3D object (alpha>200)
    with Image.open(poster_file) as im:
        rgba = im.convert("RGBA")
        alphas = [px[3] for px in rgba.getdata()]
        assert min(alphas) == 0, "Blender overlay background must be transparent (alpha=0)"
        assert max(alphas) > 200, "Blender overlay object pixels must be visible (alpha>200)"

    # Cache hit check
    cached = render_blender_3d_layer(proj_dir, b3d_layer, force=False)
    assert cached["cached"] is True

    # 3. Export MP4 combining base shot + real Blender RGBA .mov + 3d-camera-tilt HyperFrame + card + Voice + Music + .vtt
    plan_dir = proj_dir / ".planning"
    plan_dir.mkdir(parents=True, exist_ok=True)
    (proj_dir / "media" / "captions").mkdir(parents=True, exist_ok=True)
    (proj_dir / "media" / "captions" / "hybrid.vtt").write_text(
        "WEBVTT\n\n00:00:00.100 --> 00:00:01.400\nTesting hybrid 3D export.\n",
        encoding="utf-8",
    )
    exported = timeline_export.export_storyboard_mp4(
        plan_dir,
        clips=[{"caption": "Hybrid Intro", "start": 0.0, "end": 1.6, "duration": 1.6, "media_path": "clips/bg.mp4", "source_start": 0.0}],
        board_name="hybrid-program",
        visual_layers=[
            hf_layer,
            b3d_layer,
            {"id": "card-1", "kind": "card", "title": "1:1 Parity", "subtitle": "Exported", "start": 0.2, "duration": 1.2, "x": 50, "y": 82, "width_pct": 30},
            {"id": "cc-1", "kind": "captions", "media_path": "captions/hybrid.vtt", "start": 0.0, "duration": 1.6},
        ],
        audio_layers=[
            {"id": "v1", "kind": "audio", "stem": "voice", "media_path": "audio/voice.wav", "start": 0.0, "duration": 1.6, "volume": 1.0},
            {"id": "m1", "kind": "audio", "stem": "music", "media_path": "audio/music.wav", "start": 0.0, "duration": 1.6, "volume": 0.4},
        ],
        width=640,
        height=360,
        fps=24,
        project_folder=proj_dir,
    )
    out_mp4 = plan_dir / "exports" / exported["filename"]
    assert out_mp4.is_file() and out_mp4.stat().st_size > 10_000
    assert exported.get("captions")
    assert (plan_dir / "exports" / exported["captions"]).is_file()

    info = _probe(out_mp4)
    codec_types = {s.get("codec_type") for s in info.get("streams", [])}
    assert {"video", "audio"} <= codec_types

    # Extract frame at t=0.6s and confirm left (3D HyperFrame) and right (Blender 3D orb) quadrants show distinct rendered visuals over #102048
    frame_png = tmp_path / "mid_frame.png"
    subprocess.run(
        [shutil.which("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error", "-ss", "0.6", "-i", str(out_mp4), "-vframes", "1", str(frame_png)],
        check=True, capture_output=True, timeout=20,
    )
    with Image.open(frame_png) as fim:
        rgb = fim.convert("RGB")
        # Compare brightness in left HyperFrame region and right Blender 3D orb region against pure #102048 background
        bg_ref = (16, 32, 72)
        left_diff = sum(abs(c - b) for x in range(120, 240, 8) for y in range(130, 220, 8) for c, b in zip(rgb.getpixel((x, y)), bg_ref))
        right_diff = sum(abs(c - b) for x in range(420, 540, 8) for y in range(130, 220, 8) for c, b in zip(rgb.getpixel((x, y)), bg_ref))
        assert left_diff > 1500, "3d-camera-tilt HyperFrame did not composite visibly onto MP4"
        assert right_diff > 1500, "Blender 3D orb overlay did not composite visibly onto MP4"
