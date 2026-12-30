"""CutRoom media bin (slice 16-T1): pure helpers, track compatibility, and host wiring."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]
PLANNING = ROOT / "distr/gui/web/static/development/planning"


def test_media_bin_helpers_classify_preview_waveform_and_build_layers():
    media_bin_mod = (PLANNING / "cutroom/mediaBin.js").as_uri()
    script = f"""
import {{
  BIN_FILTERS,
  buildMediaLayer,
  compatibleTracksForKind,
  defaultMediaDuration,
  formatMediaSize,
  mediaItemMatchesFilter,
  mediaKindOf,
  normalizeMediaItem,
  thumbnailKindFor,
  uploadCategoryFor,
  waveformSvgFromPeaks,
}} from {json.dumps(media_bin_mod)};

const audio = normalizeMediaItem({{ name: 'bed.wav', rel_path: 'audio/bed.wav', kind: 'audio', size: 2048 }}, 0);
const image = normalizeMediaItem({{ name: 'hero.png', rel_path: 'images/hero.png', size: 512 }}, 1);
const video = normalizeMediaItem({{ name: 'clip.mp4', rel_path: 'videos/clip.mp4' }}, 2);
const svg = normalizeMediaItem({{ name: 'mark.svg', rel_path: 'images/mark.svg' }}, 3);
const vtt = normalizeMediaItem({{ name: 'subs.vtt', rel_path: 'captions/subs.vtt' }}, 4);
const doc = normalizeMediaItem({{ name: 'brief.pdf', rel_path: 'assets/brief.pdf' }}, 5);

const audioLayer = buildMediaLayer(audio, {{ id: 'audio-layer', start: 1.25, duration: 2.5, track: 'audio' }});
const imageLayer = buildMediaLayer(image, {{ id: 'image-layer', start: 0.5, duration: 3, track: 'visual' }});
const videoLayer = buildMediaLayer(video, {{ id: 'video-layer', start: 1, duration: 2, track: 'visual' }});
const rejectedVideo = buildMediaLayer(video, {{ id: 'video-on-audio', track: 'audio' }});
const svgWave = waveformSvgFromPeaks([0.1, 0.6, 0.2, 0.9, 0.4]);

console.log(JSON.stringify({{
  filters: BIN_FILTERS.map((f) => f.id),
  audioKind: audio.kind,
  audioFilter: image.filter,
  imageKind: image.kind,
  videoType: mediaKindOf({{ rel_path: 'videos/clip.MP4' }}),
  vttKind: vtt.kind,
  docKind: doc.kind,
  sizeLabel: audio.sizeLabel,
  formatMediaSize: formatMediaSize(1024 * 1024),
  audioTracks: compatibleTracksForKind(audio.kind).map((t) => t.id),
  imageTracks: compatibleTracksForKind(image.kind).map((t) => t.id),
  svgTracks: compatibleTracksForKind(svg.kind).map((t) => t.id),
  vttTracks: compatibleTracksForKind(vtt.kind).map((t) => t.id),
  docTracks: compatibleTracksForKind(doc.kind).map((t) => t.id),
  thumbs: [audio, image, video, svg, doc].map((item) => thumbnailKindFor(item.kind)),
  matchesImage: mediaItemMatchesFilter(svg, 'image'),
  matchesAudio: mediaItemMatchesFilter(svg, 'audio'),
  uploads: [
    uploadCategoryFor('hero.PNG'),
    uploadCategoryFor('clip.mp4'),
    uploadCategoryFor('bed.wav'),
    uploadCategoryFor('subs.vtt'),
    uploadCategoryFor('brief.pdf'),
  ],
  audioDuration: defaultMediaDuration('audio', {{ waveformDuration: 3.456 }}),
  imageDuration: defaultMediaDuration('image', {{ total: 12 }}),
  audioLayer,
  imageLayer,
  videoLayer,
  rejectedVideo,
  svgWaveHasRect: svgWave.includes('<rect') && svgWave.includes('shot-tl-bin-wave-svg'),
}}));
"""
    proc = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True, check=True)
    data = json.loads(proc.stdout)

    assert data["filters"] == ["all", "video", "image", "audio"]
    assert data["audioKind"] == "audio"
    assert data["audioFilter"] == "image"
    assert data["imageKind"] == "image"
    assert data["videoType"] == "video"
    assert data["vttKind"] == "captions"
    assert data["docKind"] == "document"
    assert data["sizeLabel"] == "2.0 KB"
    assert data["formatMediaSize"] == "1.0 MB"
    assert data["audioTracks"] == ["audio"]
    assert data["imageTracks"] == ["visual"]
    assert data["svgTracks"] == ["visual"]
    assert data["vttTracks"] == []
    assert data["docTracks"] == []
    assert data["thumbs"] == ["waveform", "image", "video", "image", "badge"]
    assert data["matchesImage"] is True
    assert data["matchesAudio"] is False
    assert data["uploads"] == ["images", "videos", "audio", "captions", "assets"]
    assert data["audioDuration"] == 3.46
    assert data["imageDuration"] == 4
    assert data["audioLayer"]["kind"] == "audio"
    assert data["audioLayer"]["media_path"] == "audio/bed.wav"
    assert data["audioLayer"]["start"] == 1.25
    assert data["audioLayer"]["duration"] == 2.5
    assert data["audioLayer"]["lane"] == "Audio"
    assert data["imageLayer"]["kind"] == "image"
    assert data["imageLayer"]["lane"] == "Media"
    assert data["videoLayer"]["kind"] == "video"
    assert data["videoLayer"]["media_path"] == "videos/clip.mp4"
    assert data["videoLayer"]["lane"] == "Media"
    assert data["rejectedVideo"] is None
    assert data["svgWaveHasRect"] is True


def test_media_bin_is_wired_into_timeline_host_and_styles():
    timeline = (PLANNING / "shot-timeline.js").read_text(encoding="utf-8")
    host = (PLANNING / "shot-timeline-host.js").read_text(encoding="utf-8")
    styles = (PLANNING / "styles.css").read_text(encoding="utf-8")

    assert "./cutroom/mediaBin.js?v=" in timeline
    for marker in (
        'data-tl-bin',
        'data-tl-bin-import',
        'data-tl-bin-list',
        'data-tl-bin-preview',
        'data-tl-bin-add',
        'resolveWaveformUrl(rel)',
        'addMediaItemToTimeline(item',
        'onUploadMedia(file, uploadCategoryFor',
    ):
        assert marker in timeline, marker
    assert "onMediaAdded: (layer) => host.toast" in host
    assert "onUploadMedia: uploadProjectMedia" in host
    for selector in (".shot-tl-bin", ".shot-tl-bin-card.is-selected", ".shot-tl-bin.is-drag-over", "@media (max-width: 860px)"):
        assert selector in styles, selector


def test_video_layer_renders_on_stage_and_exports_as_timed_overlay(tmp_path):
    timeline = (PLANNING / "shot-timeline.js").read_text(encoding="utf-8")
    styles = (PLANNING / "styles.css").read_text(encoding="utf-8")

    # Stage renderer must have a dedicated video branch (not fall through as label-only).
    assert "layer.kind === 'video'" in timeline
    assert "shot-tl-stage-video" in timeline
    assert ".shot-tl-stage-video" in styles

    from distr.core.planning.timeline_export import _collect_timed_overlays

    project_folder = tmp_path
    media_dir = project_folder / "media" / "videos"
    media_dir.mkdir(parents=True)
    vid = media_dir / "clip.mp4"
    vid.write_bytes(b"not-a-real-video")

    layer = {
        "id": "video-layer",
        "name": "clip.mp4",
        "kind": "video",
        "media_path": "videos/clip.mp4",
        "start": 1.0,
        "duration": 2.5,
        "x": 50,
        "y": 50,
        "width_pct": 40,
        "opacity": 1,
    }
    overlays = _collect_timed_overlays(
        tmp_path / "tmp",
        visual_layers=[layer],
        project_folder=project_folder,
        width=1280,
        height=720,
        fps=30,
        ffmpeg=None,
    )
    assert len(overlays) == 1
    ov = overlays[0]
    assert ov["path"] == vid
    assert ov["start"] == 1.0
    assert ov["end"] == 3.5
    assert ov["animated"] is True
    assert ov["scale_w"] > 0 and ov["scale_h"] > 0


def test_export_storyboard_mp4_composites_timed_video_overlay(tmp_path):
    import shutil

    import pytest

    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        pytest.skip("ffmpeg/ffprobe required for real video overlay export")
    from PIL import Image

    from distr.core.planning import timeline_export

    proj = tmp_path / "proj"
    media = proj / "media"
    (media / "videos").mkdir(parents=True)
    pdir = proj / ".planning"
    pdir.mkdir(parents=True)

    base = media / "videos" / "base.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
         "-i", "color=c=black:s=640x360:r=24:d=2.0", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(base)],
        check=True, capture_output=True, text=True, timeout=30,
    )
    overlay = media / "videos" / "overlay.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
         "-i", "testsrc=size=320x180:rate=24:duration=1.0", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(overlay)],
        check=True, capture_output=True, text=True, timeout=30,
    )

    res = timeline_export.export_storyboard_mp4(
        pdir,
        clips=[{"caption": "Base", "duration": 2.0, "media_path": "videos/base.mp4", "muted": True}],
        board_name="overlay-export",
        project_folder=proj,
        visual_layers=[{
            "id": "vid-layer", "kind": "video", "name": "overlay.mp4",
            "media_path": "videos/overlay.mp4",
            "start": 0.5, "duration": 1.0, "x": 50, "y": 50, "width_pct": 40, "opacity": 1,
        }],
        width=640, height=360, fps=24,
    )
    out_file = Path(res["path"])
    assert out_file.is_file()

    def _center_brightness(t: float) -> int:
        frame = tmp_path / f"frame_{t}.png"
        subprocess.run(
            ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-ss", f"{t}", "-i", str(out_file),
             "-frames:v", "1", str(frame)],
            check=True, capture_output=True, text=True, timeout=30,
        )
        with Image.open(frame) as im:
            px = im.convert("RGB").getpixel((320, 180))
        return sum(px)

    assert _center_brightness(0.15) < 40, "overlay should not be visible before its start"
    assert _center_brightness(0.9) > 80, "video overlay should be composited into the exported frame"
