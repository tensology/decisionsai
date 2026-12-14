"""Tests for Cutroom P1-P4 features:
- P1: Browser alpha overlays (HTML widget & SVG) + async MP4 export job lifecycle & cancel
- P2: Blank head frame trimming, tailored per-chapter HyperFrames, audio waveform peaks + sidechain ducking
- P3: Storyboard Kanban ticket lane listing and status switching
- P4: Transcript-synced AI layer suggestions, stream continuity QA, and reusable Brand Kit apply-all
"""

from __future__ import annotations

import contextlib
import io
import json
import math
import shutil
import struct
import subprocess
import time
import wave
from pathlib import Path

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from distr.core.db import Base
from distr.core.db.workflow import PlanWorkspace
from distr.core.planning import iface_shots, service, timeline_export, tutorial_import
from distr.gui.web.routes.development.planning import register_routes


def _make_wav(path: Path, duration_s: float = 1.2, freq_hz: float = 440.0, rate: int = 24000) -> None:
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
    path.write_bytes(buf.getvalue())


def _make_mp4(path: Path, duration_s: float = 1.2, color: str = "#1e3a8a") -> None:
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg, "ffmpeg is required"
    wav_tmp = path.with_suffix(".tmp.wav")
    _make_wav(wav_tmp, duration_s=duration_s, freq_hz=520.0)
    try:
        subprocess.run(
            [
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", f"color=c={color}:s=320x180:r=24:d={duration_s}",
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


def _make_white_flash_then_blue_mp4(path: Path) -> None:
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg, "ffmpeg is required"
    subprocess.run(
        [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "color=c=white:s=320x180:r=24:d=0.6",
            "-f", "lavfi", "-i", "color=c=#0f172a:s=320x180:r=24:d=1.2",
            "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]",
            "-map", "[v]",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            str(path),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )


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
    engine = create_engine(f"sqlite:///{tmp_path / 'cutroom_p1_p4.db'}", connect_args={"check_same_thread": False})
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
    monkeypatch.setattr(tutorial_import, "get_session", _session)
    monkeypatch.setattr(service, "get_session", _session)
    return _session


def _resolve_ws_dirs(_session, workspace_id: int):
    from distr.core.db.kanban import KanbanBoard
    from distr.core.db.project import Project

    with _session() as db:
        ws = db.get(PlanWorkspace, int(workspace_id))
        if not ws:
            return None, None
        folder = None
        if ws.project_id:
            proj = db.get(Project, ws.project_id)
            folder = proj.folder_path if proj else None
        if not folder and ws.board_key and ":" in str(ws.board_key):
            try:
                bid = int(str(ws.board_key).split(":", 1)[1])
                b = db.get(KanbanBoard, bid)
                if b and b.default_project_id:
                    proj = db.get(Project, b.default_project_id)
                    folder = proj.folder_path if proj else None
            except ValueError:
                pass
        return folder, ws.root_path


def _seed_source(src_root: Path, proj_dir: Path) -> None:
    (src_root / "chapters").mkdir(parents=True, exist_ok=True)
    (proj_dir / "media" / "audio").mkdir(parents=True, exist_ok=True)
    _make_mp4(src_root / "chapters" / "01-welcome-intro.mp4", duration_s=2.0, color="#0f172a")
    _make_mp4(src_root / "chapters" / "02-agents-setup.mp4", duration_s=2.0, color="#1e3a8a")
    _make_wav(proj_dir / "media" / "audio" / "bg.wav", duration_s=4.0, freq_hz=220.0)
    (src_root / "chapters" / "01-welcome-intro.vtt").write_text(
        "WEBVTT\n\n00:00:00.200 --> 00:00:01.800\nWelcome to DecisionsAI workspace and agents.\n",
        encoding="utf-8",
    )
    (src_root / "chapters" / "02-agents-setup.vtt").write_text(
        "WEBVTT\n\n00:00:00.150 --> 00:00:01.700\nConfigure Ollama models and API keys.\n",
        encoding="utf-8",
    )


def _client() -> TestClient:
    app = FastAPI()
    router = APIRouter(prefix="/api")
    register_routes(router, None)
    app.include_router(router)
    return TestClient(app)


def test_p1_browser_alpha_overlays_and_async_export_job(tmp_path: Path, isolated_db):
    pdir = tmp_path / "proj"
    plan_dir = pdir / ".planning"
    (pdir / "media" / "videos").mkdir(parents=True, exist_ok=True)
    plan_dir.mkdir(parents=True, exist_ok=True)
    _make_mp4(pdir / "media" / "videos" / "clip.mp4", duration_s=1.4, color="#172554")
    _make_wav(pdir / "media" / "voice.wav", duration_s=1.2, freq_hz=480.0)
    _make_wav(pdir / "media" / "music.wav", duration_s=1.4, freq_hz=220.0)

    svg_markup = '<svg viewBox="0 0 120 40" xmlns="http://www.w3.org/2000/svg"><rect width="120" height="40" rx="8" fill="#f97316"/><text x="60" y="25" fill="#fff" text-anchor="middle">SVG</text></svg>'
    widget_html = '<div style="padding:8px 14px;border-radius:10px;background:rgba(15,23,42,.85);color:#fff;font:700 18px sans-serif;border:2px solid calc(var(--tl-progress,0.5) * 2px + 1px) solid #38bdf8;">Live Meter</div>'

    res = timeline_export.export_storyboard_mp4(
        plan_dir,
        clips=[{"caption": "Shot 1", "media_path": "videos/clip.mp4", "start": 0.0, "end": 1.4, "duration": 1.4}],
        board_name="alpha-test",
        project_folder=pdir,
        audio_layers=[
            {"id": "vo1", "kind": "audio", "media_path": "voice.wav", "start": 0.0, "duration": 1.2, "volume": 1.0},
            {"id": "mu1", "kind": "audio", "media_path": "music.wav", "start": 0.0, "duration": 1.4, "volume": 0.3, "lane": "music"},
        ],
        visual_layers=[
            {"id": "svg1", "kind": "image", "name": "Badge", "svg": svg_markup, "start": 0.1, "duration": 1.0, "x_pct": 18, "y_pct": 18, "width_pct": 22},
            {"id": "wid1", "kind": "widget", "name": "Meter", "html": widget_html, "start": 0.2, "duration": 0.9, "x_pct": 75, "y_pct": 80, "width_pct": 28},
        ],
        width=640,
        height=360,
        fps=12,
    )
    out_mp4 = plan_dir / "exports" / res["filename"]
    assert out_mp4.is_file() and out_mp4.stat().st_size > 8000
    probed = _probe(out_mp4)
    assert any(s.get("codec_type") == "video" for s in probed["streams"])
    assert any(s.get("codec_type") == "audio" for s in probed["streams"])


def test_p2_blank_head_trim_and_sidechain_mix(tmp_path: Path):
    mp4 = tmp_path / "white_head.mp4"
    _make_white_flash_then_blue_mp4(mp4)
    trim = tutorial_import.detect_leading_blank_seconds(mp4, max_scan_s=1.5, step_s=0.1)
    assert 0.35 <= trim <= 1.0

    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg
    vo = tmp_path / "vo.wav"
    bg = tmp_path / "bg.wav"
    _make_wav(vo, duration_s=1.0, freq_hz=440.0)
    _make_wav(bg, duration_s=1.2, freq_hz=196.0)
    mixed = timeline_export._build_audio_mix(
        ffmpeg,
        tmp_dir=tmp_path,
        audio_tracks=[
            {"path": str(vo), "start": 0.0, "source_start": 0.0, "duration": 1.0, "volume": 1.0, "is_music": False},
            {"path": str(bg), "start": 0.0, "source_start": 0.0, "duration": 1.2, "volume": 0.4, "is_music": True},
        ],
        total_duration=1.2,
    )
    assert mixed is not None and mixed.is_file() and mixed.stat().st_size > 10000


def test_p1_p4_routes_end_to_end(tmp_path: Path, isolated_db):
    src_root = tmp_path / "src"
    proj_dir = tmp_path / "tutorials_proj"
    _seed_source(src_root, proj_dir)
    summary = tutorial_import.import_tutorial_project(
        project_name="Cutroom E2E Tutorials",
        project_dir=proj_dir,
        description="Test tutorial project",
        videos_dir=src_root / "chapters",
        music_bed_name="bg.wav",
        accent_color="#f97316",
    )
    ws_id = summary["workspace_id"]
    first_item = summary["chapters"][0]["item_id"]

    # Tailored per-chapter HyperFrame cards should be scaffolded with hf_meta.json
    assert (proj_dir / "media" / "hyperframes" / "ch-01-welcome-intro" / "hf_meta.json").is_file()
    assert (proj_dir / "media" / "hyperframes" / "ch-02-agents-setup" / "index.html").is_file()

    client = _client()

    # P1: Async export job start + poll to done
    job_res = client.post(
        f"/api/workflows/studio/plan-workspaces/{ws_id}/export-mp4/jobs",
        json={
            "board_id": first_item,
            "board_name": "Ch 1",
            "clips": [{"caption": "Ch 1", "media_path": "videos/01-welcome-intro.mp4", "start": 0.0, "end": 1.5, "duration": 1.5}],
            "width": 480,
            "height": 270,
            "fps": 12,
        },
    )
    assert job_res.status_code == 202
    job_id = job_res.json()["job_id"]
    deadline = time.time() + 45.0
    final_job = None
    while time.time() < deadline:
        polled = client.get(f"/api/workflows/studio/plan-workspaces/{ws_id}/export-mp4/jobs/{job_id}")
        assert polled.status_code == 200
        final_job = polled.json()
        if final_job["status"] in ("completed", "failed", "cancelled"):
            break
        time.sleep(0.25)
    assert final_job and final_job["status"] == "completed", final_job
    assert final_job["download_url"]

    # P1: Async export job cancel contract
    job2 = client.post(
        f"/api/workflows/studio/plan-workspaces/{ws_id}/export-mp4/jobs",
        json={
            "board_id": first_item,
            "board_name": "Ch 1 Cancel",
            "clips": [{"caption": "Ch 1", "media_path": "videos/01-welcome-intro.mp4", "start": 0.0, "end": 1.5, "duration": 1.5}],
            "width": 480,
            "height": 270,
            "fps": 12,
        },
    )
    assert job2.status_code == 202
    cancel_res = client.post(f"/api/workflows/studio/plan-workspaces/{ws_id}/export-mp4/jobs/{job2.json()['job_id']}/cancel")
    assert cancel_res.status_code == 200
    assert cancel_res.json()["status"] in ("cancelled", "completed")

    # P2: Cached audio waveform peaks endpoint
    wf1 = client.get(f"/api/workflows/studio/plan-workspaces/{ws_id}/media-waveform?path=audio/bg.wav&peaks=64")
    assert wf1.status_code == 200
    assert len(wf1.json()["peaks"]) == 64
    wf2 = client.get(f"/api/workflows/studio/plan-workspaces/{ws_id}/media-waveform?path=audio/bg.wav&peaks=64")
    assert wf2.status_code == 200 and wf2.json() == wf1.json()

    # P3: Storyboard tickets + Kanban lane switch
    tkt_res = client.get(f"/api/workflows/studio/plan-workspaces/{ws_id}/storyboard-tickets")
    assert tkt_res.status_code == 200
    tkt_data = tkt_res.json()
    lanes = tkt_data["lanes"]
    assert len(lanes) >= 2
    target_lane = lanes[-1]
    move_res = client.put(
        f"/api/workflows/studio/plan-workspaces/{ws_id}/storyboards/{first_item}/ticket-lane",
        json={"lane_id": target_lane["id"]},
    )
    assert move_res.status_code == 200
    assert move_res.json()["lane_id"] == target_lane["id"]

    # P4: AI suggest layers, Stream Continuity QA, Brand Kit get/put/apply-all
    sug = client.post(
        f"/api/workflows/studio/plan-workspaces/{ws_id}/ai-suggest-layers",
        json={"vtt_path": "captions/02-agents-setup.vtt", "instruction": "Highlight Ollama and API keys", "duration_s": 2.0, "use_ai": False},
    )
    assert sug.status_code == 200
    assert len(sug.json()["layers"]) >= 1

    qa = client.post(f"/api/workflows/studio/plan-workspaces/{ws_id}/continuity-qa", json={"use_ai": False})
    assert qa.status_code == 200
    qa_body = qa.json()
    assert qa_body["chapter_count"] == 2
    assert 0 <= qa_body["overall_score"] <= 100

    bk_get = client.get(f"/api/workflows/studio/plan-workspaces/{ws_id}/brand-kit")
    assert bk_get.status_code == 200
    bk_apply = client.post(
        f"/api/workflows/studio/plan-workspaces/{ws_id}/brand-kit/apply-all",
        json={"accent_color": "#0ea5e9", "font_family": "Inter, sans-serif", "intro_duration_s": 3.5, "music_volume": 0.12},
    )
    assert bk_apply.status_code == 200
    assert bk_apply.json()["updated_hyperframes"] >= 2
    assert "#0ea5e9" in (proj_dir / "media" / "hyperframes" / "ch-01-welcome-intro" / "index.html").read_text(encoding="utf-8")
