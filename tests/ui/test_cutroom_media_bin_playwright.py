"""Browser evidence for CutRoom slice 16-T1 media bin, stage video, and export payload."""
from __future__ import annotations

import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest
from playwright.sync_api import expect

pytestmark = [
    pytest.mark.e2e_playwright,
    pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg required to build media bin fixtures"),
]

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "distr" / "gui" / "web"

FIXTURE_HTML = """<!doctype html>
<html><head><meta charset="utf-8">
<link rel="stylesheet" href="/static/development/planning/styles.css">
<style>html,body{margin:0;height:100%;background:#0b1124;color:#e2e8f0;} #host{height:100%;}</style>
</head><body>
<div id="host"></div>
<script type="module">
import { createShotTimeline } from '/static/development/planning/shot-timeline.js';
const q = new URLSearchParams(location.search);
const items = [
  { name: 'bed.wav', rel_path: 'audio/bed.wav', kind: 'audio', size: 2048 },
  { name: 'hero.png', rel_path: 'images/hero.png', size: 512 },
  { name: 'clip.mp4', rel_path: 'videos/clip.mp4' },
];
const tl = createShotTimeline(document.getElementById('host'), {
  shots: [{ start_s: 0, end_s: 3, board: 'b', node: { key: 'shot1' }, caption: 'Shot 1' }],
  layers: [],
  projectMedia: { items, hyperframes: [] },
  resolveMediaUrl: (rel) => `/fixture-media/${rel}`,
  resolveWaveformUrl: (rel) => `/fixture-waveform?path=${encodeURIComponent(rel)}`,
  onUploadMedia: async (file, category) => {
    if (q.has('fail')) throw new Error(`Could not import ${file.name}: upload failed`);
    window.__uploaded = (window.__uploaded || []).concat({ name: file.name, category });
    window.__tl.setProjectMedia({
      items: items.concat([{ name: file.name, rel_path: `${category}/${file.name}`, kind: category === 'audio' ? 'audio' : category === 'videos' ? 'video' : 'image' }]),
      hyperframes: [],
    });
    return { ok: true };
  },
  onMediaAdded: (layer) => { window.__added = layer; },
  onExportMp4: (payload) => { window.__exportPayload = payload; },
});
window.__tl = tl;
</script></body></html>"""


@pytest.fixture(scope="module")
def cutroom_fixture(tmp_path_factory):
    import uvicorn
    from fastapi import FastAPI
    from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
    from fastapi.staticfiles import StaticFiles

    media_dir = tmp_path_factory.mktemp("cutroom-media-bin")
    media_dir.mkdir(parents=True, exist_ok=True)
    (media_dir / "audio").mkdir(exist_ok=True)
    (media_dir / "images").mkdir(exist_ok=True)
    (media_dir / "videos").mkdir(exist_ok=True)
    subprocess.run(["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                    "sine=frequency=440:sample_rate=44100", "-t", "2", str(media_dir / "audio" / "bed.wav")], check=True, timeout=30)
    subprocess.run(["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                    "color=c=orange:s=160x90:d=0.1", "-frames:v", "1", str(media_dir / "images" / "hero.png")], check=True, timeout=30)
    subprocess.run(["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                    "testsrc=size=160x90:rate=15", "-t", "1.5", "-pix_fmt", "yuv420p",
                    str(media_dir / "videos" / "clip.mp4")], check=True, timeout=30)
    (media_dir / "extra.wav").write_bytes((media_dir / "audio" / "bed.wav").read_bytes())

    app = FastAPI()
    app.mount("/static", StaticFiles(directory=str(WEB / "static")), name="static")

    @app.get("/fixture", response_class=HTMLResponse)
    async def fixture_page():
        return FIXTURE_HTML

    @app.get("/fixture-media/{rel:path}")
    async def fixture_media(rel: str):
        path = media_dir / rel
        if not path.is_file():
            return JSONResponse({"detail": "missing"}, status_code=404)
        return FileResponse(path)

    @app.get("/fixture-waveform")
    async def fixture_waveform(path: str = ""):
        return JSONResponse({"peaks": [0.1, 0.4, 0.9, 0.3, 0.7, 0.2, 0.8, 0.5], "duration_s": 2.0})

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            for _ in range(100):
                if server.started:
                    break
                time.sleep(0.05)
            else:
                pytest.fail("CutRoom fixture server did not become ready")
            yield url, media_dir
        finally:
            server.should_exit = True
            thread.join(timeout=5)


@pytest.mark.parametrize("width", [1440, 390])
def test_cutroom_media_bin_import_preview_stage_and_export(page, cutroom_fixture, width):
    base, media_dir = cutroom_fixture
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(f"{base}/fixture")

    bin_cards = page.locator("[data-tl-bin-key]")
    expect(bin_cards).to_have_count(3)
    expect(page.locator('[data-tl-bin-key="images/hero.png"] img')).to_be_visible()
    expect(page.locator('[data-tl-bin-key="videos/clip.mp4"] video')).to_be_attached()
    expect(page.locator('[data-tl-bin-key="audio/bed.wav"] svg.shot-tl-bin-wave-svg rect').first).to_be_attached()

    # Preview: image preview, then audio preview with seek + playback.
    page.locator('[data-tl-bin-select="images/hero.png"]').click()
    expect(page.locator("[data-tl-bin-preview] img")).to_be_visible()
    page.locator('[data-tl-bin-select="audio/bed.wav"]').click()
    audio = page.locator("[data-tl-bin-preview] audio")
    expect(audio).to_be_visible()
    expect(page.locator("[data-tl-bin-preview] svg.shot-tl-bin-wave-svg rect").first).to_be_attached()
    wave_box = page.locator("[data-tl-bin-preview] svg.shot-tl-bin-wave-svg").first.bounding_box()
    assert wave_box and wave_box["height"] <= 26, "preview waveform must stay compact above the bin list"
    audio.evaluate("(a) => { a.currentTime = 0.5; return a.play().then(() => true).catch(() => false); }")
    page.wait_for_function("() => { const a = document.querySelector('[data-tl-bin-preview] audio'); return a && a.currentTime > 0.55; }")
    expect(page.locator("[data-tl-bin-preview-add]")).to_be_enabled()

    # Import through the real file input; mocked upload refreshes media state.
    page.locator("[data-tl-bin-file]").set_input_files(str(media_dir / "extra.wav"))
    expect(page.locator('[data-tl-bin-key="audio/extra.wav"]')).to_be_visible()
    assert page.evaluate("window.__uploaded") == [{"name": "extra.wav", "category": "audio"}]

    # Add audio and video items to compatible tracks.
    page.locator('[data-tl-bin-add="audio/bed.wav"]').click()
    page.locator('[data-tl-bin-add="videos/clip.mp4"]').click()
    layers = page.evaluate("window.__tl.getState().layers")
    assert [layer["kind"] for layer in layers] == ["audio", "video"]
    assert layers[0]["lane"] == "Audio" and layers[1]["lane"] == "Media"
    video_layer = layers[1]
    assert video_layer["media_path"] == "videos/clip.mp4"

    # Stage renders the video layer at its timeline time and loads metadata.
    page.evaluate("(t) => window.__tl.seekTo(t)", video_layer["start"] + 0.5)
    stage_video = page.locator(".shot-tl-stage-video")
    expect(stage_video).to_be_visible()
    expect(stage_video).to_have_js_property("src", f"{base}/fixture-media/videos/clip.mp4")
    page.wait_for_function("() => { const v = document.querySelector('.shot-tl-stage-video'); return v && v.videoWidth > 0; }")

    # Export payload carries the timed video overlay and audio layer.
    page.evaluate("window.__tl.exportMp4()")
    payload = page.evaluate("window.__exportPayload")
    exports = payload["visual_layers"]
    assert len(exports) == 1
    assert exports[0]["kind"] == "video"
    assert exports[0]["media_path"] == "videos/clip.mp4"
    assert exports[0]["start"] == video_layer["start"]
    assert exports[0]["duration"] == video_layer["duration"]
    assert payload["audio_layers"][0]["kind"] == "audio"

    if width == 390:
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
        assert page.evaluate("(() => { const t = document.querySelector('.shot-tl-transport'); return t.scrollWidth <= t.clientWidth + 1 && t.getBoundingClientRect().right <= innerWidth; })()")
        expect(page.locator("[data-tl-bin]")).to_be_visible()


@pytest.mark.parametrize("width", [1440, 390])
def test_cutroom_media_bin_empty_import_error_dismiss_and_unsupported(page, cutroom_fixture, width):
    base, media_dir = cutroom_fixture
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(f"{base}/fixture?fail=1")

    # Empty bin: hint shown, no cards.
    page.evaluate("window.__tl.setProjectMedia({ items: [], hyperframes: [] })")
    expect(page.locator("[data-tl-bin-key]")).to_have_count(0)
    hint = page.locator("[data-tl-bin-hint]")
    expect(hint).to_be_visible()
    expect(hint).to_contain_text("No media yet")

    # Import failure surfaces an alert and can be dismissed without adding media.
    page.locator("[data-tl-bin-file]").set_input_files(str(media_dir / "extra.wav"))
    status = page.locator("[data-tl-bin-status]")
    expect(status).to_be_visible()
    expect(status).to_have_attribute("role", "alert")
    expect(status).to_contain_text("Could not import extra.wav: upload failed")
    expect(page.locator("[data-tl-bin-key]")).to_have_count(0)
    page.locator("[data-tl-bin-dismiss]").click()
    expect(status).to_be_hidden()

    # Unsupported file type: badge tile, disabled add, no preview, no compatible track.
    page.evaluate(
        "window.__tl.setProjectMedia({ items: [{ name: 'brief.pdf', rel_path: 'docs/brief.pdf', kind: 'document', size: 1024 }], hyperframes: [] })"
    )
    card = page.locator('[data-tl-bin-key="docs/brief.pdf"]')
    expect(card).to_be_visible()
    expect(card.locator(".shot-tl-bin-badge")).to_have_text("Doc")
    expect(page.locator('[data-tl-bin-add="docs/brief.pdf"]')).to_be_disabled()
    page.locator('[data-tl-bin-select="docs/brief.pdf"]').click()
    expect(page.locator("[data-tl-bin-preview]")).to_contain_text("Preview is not available for this file type.")
    preview_add = page.locator("[data-tl-bin-preview-add]")
    expect(preview_add).to_be_disabled()
    preview_add.click(force=True)
    assert page.evaluate("window.__tl.getState().layers.length") == 0

    if width == 390:
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
