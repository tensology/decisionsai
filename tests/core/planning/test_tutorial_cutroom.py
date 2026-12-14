"""Tests for tutorial project import, multi-layer Cutroom routes, HyperFrames scaffolding, and FFmpeg MP4 export."""

from __future__ import annotations

import contextlib
import io
import json
import math
import shutil
import struct
import subprocess
import wave
import zipfile
from pathlib import Path

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from distr.core.db import Base
from distr.core.db.kanban import KanbanBoard, KanbanTicket
from distr.core.db.workflow import PlanItem, PlanWorkspace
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
                ffmpeg,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                f"color=c={color}:s=320x180:r=24:d={duration_s}",
                "-i",
                str(wav_tmp),
                "-shortest",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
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
    engine = create_engine(f"sqlite:///{tmp_path / 'cutroom_test.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    @contextlib.contextmanager
    def _get_session():
        db = factory()
        try:
            yield db
        finally:
            db.close()

    import distr.core.db as db_mod

    monkeypatch.setattr(db_mod, "get_session", _get_session)
    monkeypatch.setattr(tutorial_import, "get_session", _get_session)
    monkeypatch.setattr(service, "get_session", _get_session)
    return _get_session


def test_parse_vtt_and_scaffold_hyperframe(tmp_path: Path):
    vtt = tmp_path / "sample.vtt"
    vtt.write_text(
        "WEBVTT\n\n"
        "00:00:00.200 --> 00:00:02.500 align:start\n"
        "<v Narrator><b>Welcome</b> to Cutroom.\n\n"
        "00:03.000 --> 00:05.250\n"
        "Multi-layer timeline.\n",
        encoding="utf-8",
    )
    cues = tutorial_import.parse_vtt_cues(vtt)
    assert len(cues) == 2
    assert cues[0] == {"start_s": 0.2, "end_s": 2.5, "text": "Welcome to Cutroom."}
    assert cues[1] == {"start_s": 3.0, "end_s": 5.25, "text": "Multi-layer timeline."}

    hf_dir = tmp_path / "media" / "hyperframes" / "chapter-intro"
    info = tutorial_import.scaffold_hyperframe_composition(
        hf_dir,
        title="Overview",
        subtitle="DecisionsAI Tutorials",
        accent_color="#f97316",
        duration_s=4.5,
    )
    assert info["slug"] == "chapter-intro"
    html_text = Path(info["path"]).read_text(encoding="utf-8")
    assert 'data-composition-id="main"' in html_text
    assert 'data-duration="4.50"' in html_text
    assert "window.__timelines" in html_text
    assert "hf-seek" in html_text

    listed = tutorial_import.list_hyperframe_compositions(tmp_path / "media")
    assert len(listed) == 1
    assert listed[0]["slug"] == "chapter-intro"
    assert listed[0]["duration_s"] == pytest.approx(4.5, abs=0.01)


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg/ffprobe required")
def test_import_tutorial_project_and_idempotency(tmp_path: Path, isolated_db):
    archive_dir = tmp_path / "archive"
    archive_dir.mkdir()
    _make_mp4(archive_dir / "01-opening-hook.mp4", duration_s=1.2)
    _make_mp4(archive_dir / "02-board-setup.mp4", duration_s=1.0)
    (archive_dir / "01-opening-hook.vtt").write_text(
        "WEBVTT\n\n00:00:00.100 --> 00:00:01.000\nHook narration\n",
        encoding="utf-8",
    )

    timeline_zip = tmp_path / "pack.timeline"
    music_tmp = tmp_path / "MusicBed.wav"
    _make_wav(music_tmp, duration_s=2.5, freq_hz=220.0)
    with zipfile.ZipFile(timeline_zip, "w") as zf:
        zf.write(music_tmp, arcname="media/audio/import-deadbeef-MusicBed.wav")

    project_dir = tmp_path / "proj"
    first = tutorial_import.import_tutorial_project(
        project_name="Demo Tutorials",
        project_dir=project_dir,
        description="Tutorial suite",
        videos_dir=archive_dir,
        timeline_archive=timeline_zip,
        music_bed_name="MusicBed.wav",
    )
    assert len(first["chapters"]) == 2
    assert (project_dir / "media" / "videos" / "01-opening-hook.mp4").is_file()
    assert (project_dir / "media" / "captions" / "01-opening-hook.vtt").is_file()
    assert (project_dir / "media" / "audio" / "MusicBed.wav").is_file()
    assert (project_dir / "media" / "hyperframes" / "chapter-intro" / "index.html").is_file()
    assert (project_dir / ".planning" / "shot_ch_01.png").is_file()

    # Re-run must be idempotent without duplicating boards, items, or tickets
    second = tutorial_import.import_tutorial_project(
        project_name="Demo Tutorials",
        project_dir=project_dir,
        description="Tutorial suite",
        videos_dir=archive_dir,
        timeline_archive=timeline_zip,
        music_bed_name="MusicBed.wav",
    )
    assert second["workspace_id"] == first["workspace_id"]
    with isolated_db() as db:
        assert db.query(PlanWorkspace).count() == 1
        assert db.query(KanbanBoard).count() == 1
        assert db.query(KanbanBoard).first().board_type == "video_production"
        assert db.query(PlanItem).count() == 2
        tickets = db.query(KanbanTicket).order_by(KanbanTicket.id).all()
        assert len(tickets) == 2
        assert all(str(t.source_url or "").startswith(f"#plan-storyboard:{first['workspace_id']}:") for t in tickets)


def test_cutroom_media_hyperframes_and_ticket_routes(tmp_path: Path, isolated_db, monkeypatch):
    folder = tmp_path / "tut_proj"
    media = folder / "media"
    (media / "captions").mkdir(parents=True)
    (media / "captions" / "01.vtt").write_text("WEBVTT\n\n00:00.000 --> 00:01.000\nLine 1\n", encoding="utf-8")

    with isolated_db() as db:
        from distr.core.db.kanban import KanbanLane
        from distr.core.db.projects import Project

        proj = Project(name="RouteTest", folder_location=str(folder))
        db.add(proj)
        db.flush()
        board = KanbanBoard(name="RouteTest Board", board_type="video_production", default_project_id=proj.id)
        db.add(board)
        db.flush()
        lane = KanbanLane(board_id=board.id, name="Backlog", position=0)
        db.add(lane)
        db.flush()
        ws = PlanWorkspace(
            board_key=f"decisions:{board.id}",
            board_provider="decisions",
            board_name=board.name,
            project_id=proj.id,
        )
        db.add(ws)
        db.flush()
        item = PlanItem(workspace_id=ws.id, item_type="wireframe", title="01 - Opening Hook", content='screen "Shot 1"\n', content_format="wire", file_path=str(folder / ".planning" / "01.wire"))
        db.add(item)
        db.commit()
        ws_id, item_id = int(ws.id), int(item.id)

    monkeypatch.setattr(iface_shots, "_workspace_dirs", lambda wid: (str(folder), str(folder)))

    app = FastAPI()
    router = APIRouter(prefix="/api")
    register_routes(router, None)
    app.include_router(router)
    client = TestClient(app)

    # Nested listing
    r_list = client.get(f"/api/workflows/studio/plan-workspaces/{ws_id}/media-files")
    assert r_list.status_code == 200
    assert any(it["rel_path"] == "captions/01.vtt" and it["kind"] == "captions" for it in r_list.json()["items"])

    # Nested streaming + path traversal block
    r_vtt = client.get(f"/api/workflows/studio/plan-workspaces/{ws_id}/media-files/captions/01.vtt")
    assert r_vtt.status_code == 200
    assert "Line 1" in r_vtt.text
    assert client.get(f"/api/workflows/studio/plan-workspaces/{ws_id}/media-files/../secret.txt").status_code in (404, 422)

    # Upload SVG & reject invalid extension
    r_up = client.post(
        f"/api/workflows/studio/plan-workspaces/{ws_id}/media-files/upload?category=assets",
        files={"file": ("logo.svg", b'<svg viewBox="0 0 10 10"><circle cx="5" cy="5" r="4"/></svg>', "image/svg+xml")},
    )
    assert r_up.status_code == 200
    assert r_up.json()["rel_path"] == "assets/logo.svg"
    assert (media / "assets" / "logo.svg").is_file()

    r_bad = client.post(
        f"/api/workflows/studio/plan-workspaces/{ws_id}/media-files/upload?category=assets",
        files={"file": ("bad.exe", b"nope", "application/octet-stream")},
    )
    assert r_bad.status_code == 422

    # Create HyperFrame composition
    r_hf = client.post(
        f"/api/workflows/studio/plan-workspaces/{ws_id}/hyperframes",
        json={"title": "Key Metric", "subtitle": "Cutroom Live", "accent_color": "#38bdf8", "duration_s": 3.5},
    )
    assert r_hf.status_code == 200
    assert r_hf.json()["slug"] == "key-metric"
    r_hf_html = client.get(f"/api/workflows/studio/plan-workspaces/{ws_id}/media-files/hyperframes/key-metric/index.html")
    assert r_hf_html.status_code == 200
    assert "Key Metric" in r_hf_html.text

    # Storyboard tickets create & list idempotently
    r_t1 = client.post(f"/api/workflows/studio/plan-workspaces/{ws_id}/storyboards/{item_id}/ticket")
    assert r_t1.status_code == 200
    tid = r_t1.json()["ticket_id"]
    r_t2 = client.post(f"/api/workflows/studio/plan-workspaces/{ws_id}/storyboards/{item_id}/ticket")
    assert r_t2.json()["ticket_id"] == tid
    r_tlist = client.get(f"/api/workflows/studio/plan-workspaces/{ws_id}/storyboard-tickets")
    assert r_tlist.status_code == 200
    assert len(r_tlist.json()["items"]) == 1
    assert r_tlist.json()["items"][0]["source_url"] == f"#plan-storyboard:{ws_id}:{item_id}"


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg/ffprobe required")
def test_export_storyboard_mp4_with_video_audio_layers_and_text(tmp_path: Path):
    proj = tmp_path / "export_proj"
    media = proj / "media"
    (media / "videos").mkdir(parents=True)
    (media / "audio").mkdir(parents=True)
    pdir = proj / ".planning"
    pdir.mkdir(parents=True)

    _make_mp4(media / "videos" / "01-test.mp4", duration_s=1.4, color="#0f172a")
    _make_wav(media / "audio" / "music.wav", duration_s=1.6, freq_hz=330.0)

    res = timeline_export.export_storyboard_mp4(
        pdir,
        clips=[
            {
                "caption": "Chapter 01",
                "duration": 1.2,
                "media_path": "videos/01-test.mp4",
                "source_start": 0.0,
                "muted": False,
                "volume": 1.0,
            }
        ],
        board_name="01-test",
        project_folder=proj,
        audio_layers=[
            {
                "id": "aud-1",
                "kind": "audio",
                "name": "Music bed",
                "media_path": "audio/music.wav",
                "start": 0.0,
                "duration": 1.2,
                "volume": 0.25,
                "fade_in": 0.1,
                "fade_out": 0.2,
            }
        ],
        visual_layers=[
            {
                "id": "txt-1",
                "kind": "text",
                "text": "DecisionsAI Demo",
                "start": 0.1,
                "duration": 1.0,
                "x": 15,
                "y": 15,
                "width_pct": 70,
            }
        ],
        width=640,
        height=360,
        fps=24,
    )
    out_file = Path(res["path"])
    assert out_file.is_file()
    info = _probe(out_file)
    codecs = {s["codec_type"] for s in info.get("streams") or []}
    assert "video" in codecs
    assert "audio" in codecs
    assert float(info["format"]["duration"]) > 0.9
