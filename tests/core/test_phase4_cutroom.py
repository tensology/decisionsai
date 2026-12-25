"""Phase 4 (RANGE A — Cutroom): Multi-Aspect Broadcast Export & Automated QA Gate tests."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from distr.core.planning.cutroom_broadcast import export_multi_aspect, verify_broadcast_export

needs_ffmpeg = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")),
    reason="ffmpeg/ffprobe required for Cutroom broadcast tests",
)


def _make_clip(path: Path, *, color: str = "0x2563eb", with_audio: bool = True) -> Path:
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg
    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", f"color=c={color}:s=1280x720:d=1:r=24",
    ]
    if with_audio:
        cmd.extend(["-f", "lavfi", "-i", "sine=frequency=440:duration=1"])
    cmd.extend(["-c:v", "libx264", "-pix_fmt", "yuv420p"])
    if with_audio:
        cmd.extend(["-c:a", "aac", "-shortest"])
    cmd.append(str(path))
    subprocess.run(cmd, check=True, capture_output=True)
    return path


@needs_ffmpeg
def test_cutroom_multi_aspect_export_and_broadcast_qa(tmp_path):
    master = _make_clip(tmp_path / "launch_master.mp4", color="0x2563eb", with_audio=True)
    res = export_multi_aspect(
        master,
        tmp_path / "exports",
        aspects=("16:9-hd", "9:16", "1:1"),
        normalize_audio=True,
    )
    assert res["ok"] is True, res
    assert res["outputs"]["16:9-hd"]["qa"]["resolution"] == "1280x720"
    assert res["outputs"]["9:16"]["qa"]["resolution"] == "1080x1920"
    assert res["outputs"]["1:1"]["qa"]["resolution"] == "1080x1080"
    for info in res["outputs"].values():
        assert info["qa"]["video_codec"] == "h264"
        assert info["qa"]["pix_fmt"] == "yuv420p"
        assert info["qa"]["audio_codec"] == "aac"
        assert info["qa"]["black_fraction"] == 0.0


@needs_ffmpeg
def test_cutroom_broadcast_qa_rejects_all_black_clip_and_missing_audio(tmp_path):
    black_silent = _make_clip(tmp_path / "bad.mp4", color="black", with_audio=False)
    qa = verify_broadcast_export(black_silent, require_audio=True)
    assert qa["ok"] is False
    joined = " ".join(qa["errors"])
    assert "Missing audio stream" in joined
    assert "Excessive black frames" in joined
