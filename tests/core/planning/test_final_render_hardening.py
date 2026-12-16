"""Tests for hardened Final Render: multi-segment shot chaining, durable resume, $0 re-assemble, audio/overlays, and catalog keys."""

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
from PIL import Image

from distr.core import third_party_keys
from distr.core.planning import final_render as fr, gen_models as gm


def _make_wav(path: Path, duration_s: float = 2.0, freq_hz: float = 330.0, rate: int = 24000) -> None:
    buf = io.BytesIO()
    n_frames = int(rate * duration_s)
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        frames = bytearray()
        for i in range(n_frames):
            frames += struct.pack("<h", int(9000 * math.sin(2.0 * math.pi * freq_hz * i / rate)))
        wf.writeframes(bytes(frames))
    path.write_bytes(buf.getvalue())


def _make_mp4_bytes(tmp_path: Path, name: str, *, duration_s: float = 5.0, color: str = "0x1d4ed8") -> bytes:
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg, "ffmpeg is required"
    out = tmp_path / name
    subprocess.run(
        [
            ffmpeg, "-y", "-v", "error",
            "-f", "lavfi", "-i", f"color=c={color}:s=640x360:d={duration_s:.2f}:r=24",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(out),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    return out.read_bytes()


def _make_png(path: Path, color: tuple[int, int, int] = (30, 64, 175)) -> None:
    Image.new("RGB", (640, 360), color).save(path, format="PNG")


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
    return json.loads(proc.stdout)


def test_list_generative_models_uses_third_party_keys_when_settings_omitted(monkeypatch):
    monkeypatch.setattr(gm, "_load_settings", lambda: {})
    monkeypatch.setattr(third_party_keys, "kie_api_key", lambda: "kie-from-keychain")
    monkeypatch.setattr(third_party_keys, "pixazo_api_key", lambda: "")
    rows = gm.list_generative_models()
    kie_video = [r for r in rows if r["provider"] == "kie" and r["kind"] == "video"]
    pix_video = [r for r in rows if r["provider"] == "pixazo" and r["kind"] == "video"]
    assert kie_video and all(r["available"] is True for r in kie_video)
    assert pix_video and all(r["available"] is False for r in pix_video)


def test_plan_render_segments_splits_over_8s_on_shot_boundaries(tmp_path: Path):
    shots = [
        {"shot_key": "s1", "caption": "Intro", "start_s": 0.0, "end_s": 3.0, "note": "Empty wet stage", "start_frame": "s1"},
        {"shot_key": "s2", "caption": "Orb", "start_s": 3.0, "end_s": 6.5, "note": "Cyan glass orb", "start_frame": "s2", "end_frame": "s2_end"},
        {"shot_key": "s3", "caption": "Mascot", "start_s": 6.5, "end_s": 9.0, "note": "Hero reveal", "start_frame": "s3"},
        {"shot_key": "s4", "caption": "Lockup", "start_s": 9.0, "end_s": 10.08, "note": "Logo hold", "end_frame": "s4_end"},
    ]
    previz_spec = {
        "shots": [
            {"shot_key": "s1", "camera_move": "push_in", "lens_mm": 35, "target_object": "Stage"},
            {"shot_key": "s2", "camera_move": "orbit_right", "lens_mm": 50, "target_object": "Orb"},
        ]
    }
    plan = fr.plan_render_segments(
        tmp_path,
        board_id=55,
        model_id="kie:veo-3-1:veo3_lite",
        shots=shots,
        duration_s=10.08,
        closing_frame="s4_end",
        closing_at_s=9.6,
        chain_frames=True,
        burn_overlays=True,
        film_bible_text="## Style\nMoody dark cyan and warm amber rim light.\n## References\nignored",
        previz_spec=previz_spec,
    )
    assert plan["segment_count"] == 2
    assert plan["segments"][0]["end_s"] == 6.5
    assert plan["segments"][1]["start_s"] == 6.5
    assert plan["segments"][1]["end_s"] == 9.6
    assert plan["segments"][1]["reference_screens"][0] == "__chain_prev__"
    assert plan["estimated_cost_usd"] == 0.30
    assert "orbit right, 50mm" in plan["segments"][0]["prompt"]
    assert "ignored" not in plan["segments"][0]["prompt"]


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="ffmpeg/ffprobe required")
def test_durable_job_chain_resume_tolerance_overlays_and_segment_regen(tmp_path: Path, monkeypatch):
    pdir = tmp_path / "planning"
    pdir.mkdir(parents=True, exist_ok=True)
    _make_png(pdir / "s1.png", (20, 40, 120))
    _make_png(pdir / "s4_end.png", (15, 23, 42))
    audio = tmp_path / "music.wav"
    _make_wav(audio, 6.0, 220.0)
    layer_wav = tmp_path / "vo.wav"
    _make_wav(layer_wav, 1.5, 550.0)

    seg_bytes_a = _make_mp4_bytes(tmp_path, "src_a.mp4", duration_s=3.0, color="0x1e40af")
    # Intentionally slightly short (2.6s for a 3.0s slot) to test SHORT_TOLERANCE_S cloning instead of failure
    seg_bytes_b = _make_mp4_bytes(tmp_path, "src_b.mp4", duration_s=2.6, color="0x0f766e")

    submitted_calls: list[dict] = []
    poll_state = {"fail_once": True}

    def fake_submit(*, model_id, prompt, image_paths, settings=None):
        submitted_calls.append({"model_id": model_id, "images": [p.name for p in image_paths]})
        return {"provider": "kie", "task_id": f"task-{len(submitted_calls)}"}

    def fake_poll(*, model_id, task_id, settings=None):
        if task_id == "task-2" and poll_state["fail_once"]:
            poll_state["fail_once"] = False
            return {"state": "failed", "urls": [], "error": "temporary transient glitch"}
        return {"state": "completed", "urls": [f"https://cdn.example/{task_id}.mp4"], "error": ""}

    def fake_dl(url: str) -> bytes:
        return seg_bytes_a if "task-1" in url else seg_bytes_b

    monkeypatch.setattr(fr, "submit_video_task", fake_submit)
    monkeypatch.setattr(fr, "poll_video_task_once", fake_poll)
    monkeypatch.setattr(fr, "download_video_url", fake_dl)

    shots = [
        {"shot_key": "s1", "caption": "Opening", "start_s": 0.0, "end_s": 3.0, "note": "Start", "start_frame": "s1"},
        {"shot_key": "s2", "caption": "Climax", "start_s": 3.0, "end_s": 6.0, "note": "Finish", "end_frame": "s4_end"},
    ]
    plan = fr.plan_render_segments(
        pdir,
        board_id=55,
        model_id="pixazo:seedance-2-5-flash/first-last-frame-to-video",
        shots=shots,
        duration_s=6.8,
        closing_frame="s4_end",
        closing_at_s=6.0,
        chain_frames=True,
        burn_overlays=True,
        duck_audio=True,
    )
    assert plan["segment_count"] == 2

    # 1. Start job -> segment 1 completes, segment 2 persists task-2 then fails transiently
    job_failed = fr.start_final_render_job(
        pdir,
        board_id=55,
        plan=plan,
        audio=audio,
        audio_layers=[{"path": layer_wav, "start_s": 1.0, "duration_s": 1.5}],
        text_layers=[{"start": 0.2, "duration": 2.0, "text": "DECISIONS AI"}],
        background=False,
    )
    assert job_failed["status"] == "failed"
    assert len(submitted_calls) == 2
    assert submitted_calls[1]["images"][0] == "seg-00-last.png"
    assert job_failed["segments"][0]["status"] == "completed"
    assert job_failed["segments"][1]["provider_task_id"] == "task-2"

    # 2. Resume must poll existing task-2 without re-submitting either segment!
    job_done = fr.resume_final_render_job(
        pdir,
        board_id=55,
        version="v001",
        audio=audio,
        audio_layers=[{"path": layer_wav, "start_s": 1.0, "duration_s": 1.5}],
        text_layers=[{"start": 0.2, "duration": 2.0, "text": "DECISIONS AI"}],
        background=False,
    )
    assert len(submitted_calls) == 2  # Zero duplicate submits!
    assert job_done["status"] == "completed"
    assert job_done["has_video"] is True
    assert job_done["warnings"] and "extended final frame smoothly" in job_done["warnings"][0]

    final_mp4 = pdir / "final-renders" / "board-55" / "v001" / "final.mp4"
    probed = _probe(final_mp4)
    codecs = {s["codec_type"]: s for s in probed["streams"]}
    assert codecs["video"]["width"] == 1280 and codecs["video"]["height"] == 720
    assert codecs["audio"]["codec_name"] == "aac"
    assert float(probed["format"]["duration"]) == pytest.approx(6.8, abs=0.25)

    # 3. $0 Re-assemble produces v002 without touching submit_video_task
    v2 = fr.reassemble_final_render(
        pdir, board_id=55, version="v001", audio=audio, audio_layers=[], burn_overlays=False, duck_audio=False
    )
    assert v2["version"] == "v002"
    assert v2["estimated_cost_usd"] == 0.0
    assert len(submitted_calls) == 2

    # 4. Single-segment regeneration copies passing Seg 0 for $0 and only submits Seg 1
    v3 = fr.regenerate_final_segment(
        pdir,
        board_id=55,
        version="v001",
        segment_index=1,
        prompt_override="Tighter push-in on mascot",
        audio=audio,
        audio_layers=[],
        background=False,
    )
    assert v3["version"] == "v003"
    assert v3["status"] == "completed"
    assert v3["segments"][1]["prompt"] == "Tighter push-in on mascot"
    assert len(submitted_calls) == 3  # Only 1 new segment submit!


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="ffmpeg/ffprobe required")
def test_export_mp4_route_preserves_and_clamps_1280x800_dimensions(tmp_path: Path, monkeypatch):
    from fastapi import APIRouter, FastAPI
    from fastapi.testclient import TestClient

    from distr.core.planning import timeline_export
    from distr.gui.web.routes.development.planning import register_routes

    proj = tmp_path / "proj"
    (proj / ".planning").mkdir(parents=True, exist_ok=True)
    captured: list[tuple[int, int]] = []

    def fake_export(*args, width: int = 1280, height: int = 720, **kwargs):
        captured.append(("sync", width, height))
        return {"ok": True, "filename": "out.mp4", "width": width, "height": height}

    def fake_job(*args, width: int = 1280, height: int = 720, **kwargs):
        captured.append(("job", width, height))
        return {"job_id": "job123", "status": "running", "width": width, "height": height}

    monkeypatch.setattr(timeline_export, "export_storyboard_mp4", fake_export)
    monkeypatch.setattr(timeline_export, "start_export_job", fake_job)
    monkeypatch.setattr(
        "distr.core.planning.iface_shots._workspace_dirs",
        lambda ws_id: (str(proj), None),
    )
    app = FastAPI()
    router = APIRouter()
    register_routes(router, None)
    app.include_router(router, prefix="/api")
    client = TestClient(app)

    r1 = client.post(
        "/api/workflows/studio/plan-workspaces/1/export-mp4",
        json={"clips": [{"caption": "Shot 1", "duration": 1.0}], "width": 1280, "height": 800},
    )
    assert r1.status_code == 200
    r2 = client.post(
        "/api/workflows/studio/plan-workspaces/1/export-mp4",
        json={"clips": [{"caption": "Shot 1", "duration": 1.0}], "width": 1281, "height": 100},
    )
    assert r2.status_code == 200
    r3 = client.post(
        "/api/workflows/studio/plan-workspaces/1/export-mp4/jobs",
        json={"clips": [{"caption": "Shot 1", "duration": 1.0}], "width": 1280, "height": 800},
    )
    assert r3.status_code == 202
    assert captured == [("sync", 1280, 800), ("sync", 1280, 320), ("job", 1280, 800)]


def test_export_storyboard_mp4_renders_animated_cards_text_and_images(tmp_path: Path):
    import base64
    from distr.core.planning.timeline_export import export_storyboard_mp4

    planning_dir = tmp_path / "project" / ".planning"
    planning_dir.mkdir(parents=True, exist_ok=True)
    plate = planning_dir / "plate_test.png"
    logo_png = tmp_path / "project" / "media" / "logo.png"
    logo_png.parent.mkdir(parents=True, exist_ok=True)
    # 16x16 solid blue plate & 4x4 orange icon via ffmpeg or tiny PNG header
    import subprocess

    subprocess.run(
        ["ffmpeg", "-y", "-f", "lavfi", "-i", "color=c=#161e4e:s=1280x800", "-frames:v", "1", str(plate)],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["ffmpeg", "-y", "-f", "lavfi", "-i", "color=c=#f97316:s=120x120", "-frames:v", "1", str(logo_png)],
        check=True,
        capture_output=True,
    )

    out_info = export_storyboard_mp4(
        planning_dir,
        [{"screen_key": "plate_test", "caption": "Card Scene", "duration": 2.0}],
        board_name="Card Export Test",
        project_folder=str(tmp_path / "project"),
        visual_layers=[
            {
                "kind": "text",
                "id": "t1",
                "lane": "Title",
                "text": "Stop Tab Chaos",
                "bg_style": "transparent",
                "font_size": 52,
                "font_weight": 800,
                "color": "#ffffff",
                "x": 50,
                "y": 22,
                "width_pct": 80,
                "start": 0.0,
                "duration": 2.0,
                "animation": "slide-up",
                "exit_animation": "fade",
                "anim_in_s": 0.4,
            },
            {
                "kind": "card",
                "id": "c1",
                "lane": "Card 1",
                "title": "Scattered Terminals",
                "subtitle": "Too many tabs",
                "icon": "terminal",
                "accent_color": "#f87171",
                "card_style": "tile",
                "rotation": -1.5,
                "x": 28,
                "y": 56,
                "width_pct": 22,
                "start": 0.3,
                "duration": 1.6,
                "animation": "slide-left",
                "exit_animation": "fade",
                "anim_in_s": 0.4,
            },
            {
                "kind": "image",
                "id": "i1",
                "lane": "Logo",
                "media_path": "logo.png",
                "x": 72,
                "y": 56,
                "width_pct": 12,
                "start": 0.2,
                "duration": 1.6,
                "animation": "pop",
                "exit_animation": "fade",
            },
        ],
        width=1280,
        height=800,
        fps=25,
    )
    assert out_info["ok"] is True
    assert out_info["overlay_count"] == 3
    out_mp4 = Path(out_info["path"])
    assert out_mp4.is_file()
    probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height,nb_frames",
            "-of",
            "json",
            str(out_mp4),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    meta = json.loads(probe.stdout)["streams"][0]
    assert meta["width"] == 1280
    assert meta["height"] == 800
    assert int(meta.get("nb_frames") or 0) >= 40

