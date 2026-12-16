"""Tests for Blender storyboard previz: spec validation, choreography, API routes, and headless Blender renders."""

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
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from distr.core.planning import blender_previz as bp
from distr.gui.web.routes.development.planning import register_routes


def _make_wav(path: Path, duration_s: float = 2.0, freq_hz: float = 440.0, rate: int = 24000) -> None:
    buf = io.BytesIO()
    n_frames = int(rate * duration_s)
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        frames = bytearray()
        for i in range(n_frames):
            val = int(10000 * math.sin(2.0 * math.pi * freq_hz * i / rate))
            frames += struct.pack("<h", val)
        wf.writeframes(bytes(frames))
    path.write_bytes(buf.getvalue())


def _make_ref_png(path: Path, *, color: tuple[int, int, int] = (24, 92, 168)) -> None:
    img = Image.new("RGB", (640, 360), color)
    draw = ImageDraw.Draw(img)
    draw.ellipse([210, 70, 430, 290], fill=(56, 189, 248), outline=(255, 255, 255), width=4)
    draw.text((24, 24), "DECISIONS SHOT REF", fill=(255, 255, 255))
    img.save(path, format="PNG")


def _probe(path: Path) -> dict:
    ffprobe = shutil.which("ffprobe")
    assert ffprobe, "ffprobe is required for media assertions"
    proc = subprocess.run(
        [ffprobe, "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    )
    return json.loads(proc.stdout)


def test_validate_and_deterministic_spec_generated3d_and_blend(tmp_path: Path):
    shots = [
        {"shot_key": "shot_1", "caption": "Pinpoint Oracle orb ignite", "start_s": 0.0, "end_s": 1.2, "note": "Push in close to the glowing Oracle orb"},
        {"shot_key": "shot_2", "caption": "Shatter into llama mascot", "start_s": 1.2, "end_s": 2.4, "note": "Glass shards burst revealing golden llama mascot with copper headphones and aviators"},
        {"shot_key": "shot_3", "caption": "Energy waveform and Decisions AI logo", "start_s": 2.4, "end_s": 3.6, "note": "Pull out wide to show waveform ribbon, lightning bolt, and Decisions AI title lockup"},
    ]
    gen_manifest = bp.inspect_blend_scene(tmp_path, 55, None)
    assert gen_manifest["mode"] == "generated_3d"

    spec_gen = bp.build_deterministic_spec(shots, gen_manifest, 3.6, "eevee", True, tmp_path)
    assert spec_gen["scene_mode"] == "generated_3d"
    assert len(spec_gen["shots"]) == 3
    assert spec_gen["shots"][0]["camera_move"] == "push_in"
    assert spec_gen["shots"][2]["camera_move"] == "pull_out"
    entities = {e["name"]: e for e in spec_gen["scene_blueprint"]["entities"]}
    assert not any(name.startswith(("ShotCard", "ShotBezel")) for name in entities)
    assert entities["OracleOrb"]["kind"] == "glass_orb"
    assert entities["HeroCharacter"]["kind"] == "character"
    assert entities["HeroCharacter"]["ears"] == "tall"
    assert entities["HeroCharacter"]["headphones"] is True
    assert entities["HeroCharacter"]["glasses"] is True
    assert entities["EnergyWaveform"]["kind"] == "waveform"
    assert entities["LightningBolt"]["kind"] == "lightning"
    assert entities["TitleLogo"]["kind"] == "text_3d"

    blend_manifest = {
        "mode": "blend",
        "blend_name": "DecisionsAI_Intro.blend",
        "object_count": 4,
        "active_camera": "MainCamera",
        "active_camera_animated": True,
        "objects": [
            {"name": "HeroOrb", "type": "MESH", "center": [0.0, 0.0, 1.5], "size": [1.2, 1.2, 1.2]},
            {"name": "Floor", "type": "MESH", "center": [0.0, 0.0, 0.0], "size": [10.0, 10.0, 0.1]},
        ],
        "cameras": [{"name": "MainCamera", "location": [0.0, -6.0, 2.0], "lens": 35.0, "has_animation": True}],
        "bounds": {"min": [-5.0, -5.0, 0.0], "max": [5.0, 5.0, 3.0], "center": [0.0, 0.0, 1.5], "radius": 6.0},
    }
    raw_ai = {
        "shots": [
            {"shot_key": "shot_1", "camera_move": "orbit_left", "lens_mm": 999, "target_object": "HeroOrb"},
            {"shot_key": "shot_2", "camera_move": "invalid_move_name", "lens_mm": 4},
            {"shot_key": "shot_3", "camera_move": "pull_out", "lens_mm": 28},
        ]
    }
    validated = bp.validate_and_clamp_spec(raw_ai, shots, blend_manifest, 3.6, "eevee", False, tmp_path)
    assert validated["scene_mode"] == "blend"
    assert validated["shots"][0]["camera_move"] == "orbit_left"
    assert validated["shots"][0]["lens_mm"] == 200.0
    assert validated["shots"][0]["target_object"] == "HeroOrb"
    assert validated["shots"][1]["lens_mm"] == 14.0

    # Native animated camera fast path in blend mode
    native_spec, native_mode, _ = bp.plan_previz_spec_with_ai(shots, blend_manifest, 3.6, "eevee", True, tmp_path, use_ai=True)
    assert native_mode == "blend_native"
    assert native_spec.get("preserve_blend_camera") is True

    ctx = bp.format_camera_map_context(validated)
    assert "orbit left, 200mm lens targeting HeroOrb" in ctx
    assert "Shot 2" in ctx


def test_ai_vision_fallback_samples_evenly_and_builds_3d_blueprint(tmp_path: Path, monkeypatch):
    pdir = tmp_path / "planning"
    pdir.mkdir(parents=True, exist_ok=True)
    shots = []
    for i in range(8):
        key = f"shot_{i + 1}"
        _make_ref_png(pdir / f"{key}.png")
        shots.append({"shot_key": key, "caption": f"Shot {i + 1}", "start_s": i * 0.5, "end_s": (i + 1) * 0.5, "note": "Action"})

    captured: dict = {}

    from distr.core import llm_factory, settings as settings_mod
    from distr.core.agent.services.llm import image_utils

    monkeypatch.setattr(settings_mod, "load_settings_from_db", lambda: {"openai_key": "sk-test"})
    monkeypatch.setattr(llm_factory, "resolve_settings_keys", lambda s: ("OpenRouter", "deepseek/deepseek-v4.1-flash"))
    monkeypatch.setattr(image_utils, "check_vision_model_support", lambda model, provider: "gpt-" in model.lower())
    monkeypatch.setattr(image_utils, "resolve_vision_model", lambda s: ("openai", "gpt-5.6-sol"))

    def fake_stream(provider, model, messages, settings):
        captured["provider"] = provider
        captured["model"] = model
        captured["messages"] = messages
        payload = {
            "scene_blueprint": {
                "stage": {"floor_style": "reflective_wet", "lighting_preset": "neon_cyan"},
                "entities": [
                    {"name": "HeroCrystal", "kind": "glass_orb", "location": [0, 0, 1.5], "color": [0.2, 0.85, 1.0], "material": "glass", "emission_strength": 6.0}
                ],
            },
            "shots": [
                {"shot_key": s["shot_key"], "camera_move": "push_in", "lens_mm": 40, "target_object": "HeroCrystal"}
                for s in shots
            ],
        }
        yield json.dumps(payload)

    monkeypatch.setattr(llm_factory, "create_stream", fake_stream)
    manifest = bp.inspect_blend_scene(pdir, 55, None)
    spec, mode, note = bp.plan_previz_spec_with_ai(shots, manifest, 4.0, "eevee", True, pdir, use_ai=True)
    assert mode == "ai_vision"
    assert captured["provider"] == "OpenAI"
    assert captured["model"] == "gpt-5.6-sol"
    content_blocks = captured["messages"][1]["content"]
    img_blocks = [b for b in content_blocks if isinstance(b, dict) and b.get("type") == "image_url"]
    assert len(img_blocks) == 6
    assert spec["scene_blueprint"]["entities"][0]["name"] == "HeroCrystal"
    assert "gpt-5.6-sol" in note


def test_blender_previz_routes_contract(tmp_path: Path, monkeypatch):
    app = FastAPI()
    router = APIRouter(prefix="/api")
    register_routes(router, None)
    app.include_router(router)

    pdir = tmp_path / "planning"
    pdir.mkdir(parents=True, exist_ok=True)
    media_dir = tmp_path / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    discovered_blend = media_dir / "SampleStage.blend"
    discovered_blend.write_bytes(b"BLENDER-FILE")

    vdir = pdir / "blender-previz" / "board-55" / "v001"
    vdir.mkdir(parents=True, exist_ok=True)
    (vdir / "previz.mp4").write_bytes(b"mp4-bytes")
    (vdir / "flow-diagram.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (vdir / "scene.blend").write_bytes(b"BLENDER")
    sample_meta = {
        "version": "v001",
        "board_id": 55,
        "engine": "eevee",
        "hud": True,
        "scene_mode": "generated_3d",
        "duration_s": 2.0,
        "camera_map_context": "Shot 1 (0.00s-2.00s, Intro): push in, 50mm lens",
        "spec": {"shots": []},
    }
    (vdir / "meta.json").write_text(json.dumps(sample_meta), encoding="utf-8")

    from distr.core.planning import iface_shots, service, stencil_ops

    monkeypatch.setattr(iface_shots, "_workspace_dirs", lambda wid: (str(tmp_path), str(tmp_path)))
    monkeypatch.setattr(iface_shots, "_planning_dir", lambda folder, root: pdir)
    monkeypatch.setattr(service, "get_workspace", lambda wid: {"id": wid, "items": [{"id": 55, "content_format": "wire", "content": 'screen "S1" id=shot_1\n'}]})
    monkeypatch.setattr(stencil_ops, "load_plan_setup", lambda d: {"assets": {}})
    monkeypatch.setattr(bp, "inspect_blend_scene", lambda pd, bid, bpath: {"mode": "blend" if bpath else "generated_3d", "blend_name": bpath.name if bpath else None, "object_count": 3 if bpath else 0, "objects": [], "cameras": []})

    seen_blend_paths: list[Path | None] = []

    def fake_render(*args, **kwargs):
        seen_blend_paths.append(kwargs.get("blend_path"))
        return {**sample_meta, "version": f"v00{len(seen_blend_paths) + 1}"}

    monkeypatch.setattr(bp, "render_blender_previz", fake_render)
    monkeypatch.setattr(bp, "rerender_from_blend", lambda *a, **kw: {**sample_meta, "version": "v004"})
    monkeypatch.setattr(bp, "export_previz_keyframes", lambda *a, **kw: {"ok": True, "version": "v001", "exported": ["shot_1"], "skipped": [], "total": 1})

    with TestClient(app) as client:
        r_state = client.get("/api/workflows/studio/plan-workspaces/1/blender-previz/55")
        assert r_state.status_code == 200
        body = r_state.json()
        assert body["latest"]["version"] == "v001"
        assert body["scene_source"]["mode"] == "blend"
        assert any(b["name"] == "SampleStage.blend" and b["source"] == "project" for b in body["available_blends"])

        r_state_ai = client.get("/api/workflows/studio/plan-workspaces/1/blender-previz/55?scene_source=ai_3d")
        assert r_state_ai.status_code == 200
        assert r_state_ai.json()["scene_source"]["mode"] == "generated_3d"

        r_post_auto = client.post(
            "/api/workflows/studio/plan-workspaces/1/blender-previz/55",
            json={"engine": "eevee", "hud": True, "use_ai": False, "scene_source": "auto", "duration_s": 2.0, "shots": [{"shot_key": "shot_1", "caption": "Intro", "start_s": 0.0, "end_s": 2.0}]},
        )
        assert r_post_auto.status_code == 200
        assert seen_blend_paths[-1] == discovered_blend.resolve()

        r_post_ai3d = client.post(
            "/api/workflows/studio/plan-workspaces/1/blender-previz/55",
            json={"engine": "eevee", "hud": True, "use_ai": False, "scene_source": "ai_3d", "duration_s": 2.0, "shots": [{"shot_key": "shot_1", "caption": "Intro", "start_s": 0.0, "end_s": 2.0}]},
        )
        assert r_post_ai3d.status_code == 200
        assert seen_blend_paths[-1] is None

        r_rerender = client.post("/api/workflows/studio/plan-workspaces/1/blender-previz/55/v001/rerender", json={"engine": "eevee"})
        assert r_rerender.status_code == 200
        assert r_rerender.json()["version"] == "v004"

        r_kf = client.post("/api/workflows/studio/plan-workspaces/1/blender-previz/55/v001/export-keyframes", json={"overwrite": False})
        assert r_kf.status_code == 200
        assert r_kf.json()["exported"] == ["shot_1"]

        assert client.get("/api/workflows/studio/plan-workspaces/1/blender-previz/55/v001/media/video").status_code == 200
        assert client.get("/api/workflows/studio/plan-workspaces/1/blender-previz/55/v001/media/diagram").status_code == 200
        assert client.get("/api/workflows/studio/plan-workspaces/1/blender-previz/55/v001/media/blend").status_code == 200
        assert client.get("/api/workflows/studio/plan-workspaces/1/blender-previz/55/badver/media/video").status_code == 422
        assert client.get("/api/workflows/studio/plan-workspaces/1/blender-previz/55/v001/media/secret").status_code == 404


_HAS_BLENDER = bool(bp.find_blender()[0]) and bool(shutil.which("ffmpeg")) and bool(shutil.which("ffprobe"))


@pytest.mark.skipif(not _HAS_BLENDER, reason="Blender or FFmpeg not installed")
def test_headless_blender_proxy_blend_eevee_rerender_and_keyframes(tmp_path: Path):
    pdir = tmp_path / "planning"
    pdir.mkdir(parents=True, exist_ok=True)
    _make_ref_png(pdir / "shot_1.png")
    audio = tmp_path / "soundtrack.wav"
    _make_wav(audio, duration_s=1.2)

    shots = [
        {"shot_key": "shot_1", "caption": "Oracle orb glow", "start_s": 0.0, "end_s": 0.6, "note": "Push in gently on glowing cyan Oracle orb"},
        {"shot_key": "shot_2", "caption": "Llama mascot reveal", "start_s": 0.6, "end_s": 1.2, "note": "Orbit right around golden llama mascot wearing headphones and aviators"},
    ]

    # 1. Generated 3D scene (no .blend, ZERO TV cards!) + EEVEE + HUD + soundtrack
    v1 = bp.render_blender_previz(
        pdir,
        board_id=55,
        shots=shots,
        duration_s=1.2,
        blend_path=None,
        audio=audio,
        engine="eevee",
        hud=True,
        use_ai=False,
    )
    assert v1["version"] == "v001"
    assert v1["scene_mode"] == "generated_3d"
    v1_dir = pdir / "blender-previz" / "board-55" / "v001"
    mp4_1 = v1_dir / "previz.mp4"
    diag_1 = v1_dir / "flow-diagram.png"
    blend_1 = v1_dir / "scene.blend"
    assert mp4_1.is_file() and diag_1.is_file() and blend_1.is_file()

    # Inspect the saved .blend to prove ZERO ShotCard/ShotBezel billboards and real 3D objects exist
    manifest = bp.inspect_blend_scene(pdir, 55, blend_1)
    assert manifest["mode"] == "blend"
    assert manifest["object_count"] >= 6
    obj_names = [o["name"] for o in manifest["objects"]]
    assert not any(n.startswith(("ShotCard", "ShotBezel", "ShotPlinth")) for n in obj_names)
    assert any("OracleOrb" in n for n in obj_names)
    assert any("HeroCharacter" in n for n in obj_names)

    probed = _probe(mp4_1)
    codecs = {s["codec_type"]: s for s in probed["streams"]}
    assert codecs["video"]["width"] == 1280 and codecs["video"]["height"] == 720
    assert codecs["video"]["codec_name"] == "h264"
    assert codecs["audio"]["codec_name"] == "aac"
    assert float(probed["format"]["duration"]) == pytest.approx(1.2, abs=0.25)

    with Image.open(diag_1) as im:
        assert im.size == (1280, 720)

    # 2. Mode A (attached .blend) + EEVEE engine
    v2 = bp.render_blender_previz(
        pdir,
        board_id=55,
        shots=shots,
        duration_s=1.2,
        blend_path=blend_1,
        audio=None,
        engine="eevee",
        hud=True,
        parent_version="v001",
        spec_overrides=[{"shot_key": "shot_1", "camera_move": "orbit_left", "lens_mm": 28}],
        use_ai=False,
    )
    assert v2["version"] == "v002"
    assert v2["scene_mode"] == "blend"
    assert v2["engine"] == "eevee"
    assert (pdir / "blender-previz" / "board-55" / "v002" / "previz.mp4").is_file()

    # 3. Re-render from edited .blend
    v3 = bp.rerender_from_blend(pdir, board_id=55, version="v002", audio=audio, engine="workbench", hud=False)
    assert v3["version"] == "v003"
    assert v3["planner_mode"] == "blend_edit"
    assert (pdir / "blender-previz" / "board-55" / "v003" / "previz.mp4").is_file()

    # 4. Export keyframes (preserve existing shot_1.png when overwrite=False; create shot_2.png)
    kf_keep = bp.export_previz_keyframes(pdir, board_id=55, version="v001", overwrite=False)
    assert kf_keep["exported"] == ["shot_2"]
    assert kf_keep["skipped"] == ["shot_1"]
    assert (pdir / "shot_2.png").is_file() and (pdir / "shot_2.thumb.jpg").is_file()

    kf_over = bp.export_previz_keyframes(pdir, board_id=55, version="v001", overwrite=True)
    assert set(kf_over["exported"]) == {"shot_1", "shot_2"}

    # 5. AI-driven scene_edits + object_animations inside Blender 5.1.1
    raw_ai_edits = {
        "scene_edits": {
            "lighting": {"preset": "dark_cinematic", "energy_scale": 0.75},
            "objects": [{"name": "AI_StageOrb", "action": "add_primitive", "primitive": "sphere", "location": [0.0, 0.0, 1.4], "color": [0.2, 0.8, 1.0]}],
        },
        "shots": [
            {
                "shot_key": "shot_1",
                "camera_move": "push_in",
                "lens_mm": 40,
                "target_object": "AI_StageOrb",
                "object_animations": [{"object": "AI_StageOrb", "start_scale": [0.4, 0.4, 0.4], "end_scale": [1.2, 1.2, 1.2]}],
            },
            {"shot_key": "shot_2", "camera_move": "orbit_right", "lens_mm": 35, "target_object": "AI_StageOrb"},
        ],
    }
    validated = bp.validate_and_clamp_spec(raw_ai_edits, shots, bp.inspect_blend_scene(pdir, 55, None), 1.0, "workbench", True, pdir)
    assert validated["scene_edits"]["lighting"]["preset"] == "dark_cinematic"
    assert validated["shots"][0]["object_animations"][0]["end_scale"] == [1.2, 1.2, 1.2]

    # Render deterministically with AI scene edits fallback check
    v4 = bp.render_blender_previz(
        pdir,
        board_id=55,
        shots=shots,
        duration_s=1.0,
        blend_path=None,
        audio=None,
        engine="workbench",
        hud=True,
        feedback="Make lighting darker dramatic",
        use_ai=False,
    )
    assert v4["spec"]["scene_edits"]["lighting"]["preset"] == "dark_cinematic"
    assert (pdir / "blender-previz" / "board-55" / "v004" / "previz.mp4").is_file()
