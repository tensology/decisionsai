"""Regression tests for Cutroom freeze-pad export and playback/timeline UI controls."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from distr.core.planning.timeline_export import export_storyboard_mp4


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="ffmpeg/ffprobe required")
def test_export_storyboard_mp4_freeze_pads_short_video_clip(tmp_path: Path):
    """When a rippled shot duration exceeds its source video clip, export must hold the last frame instead of truncating."""
    media_dir = tmp_path / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    src_mp4 = media_dir / "short_beat.mp4"
    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "color=c=#1e293b:s=320x180:r=24:d=1.0",
            "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
            str(src_mp4),
        ],
        check=True,
    )

    planning_dir = tmp_path / ".planning"
    planning_dir.mkdir(parents=True, exist_ok=True)
    res = export_storyboard_mp4(
        planning_dir,
        clips=[{
            "id": "shot_short",
            "media_path": "short_beat.mp4",
            "start_s": 0.0,
            "end_s": 2.4,
            "duration": 2.4,
            "source_start": 0.0,
            "muted": True,
        }],
        board_name="pad-test",
        project_folder=tmp_path,
        width=320,
        height=180,
        fps=24,
    )
    out_mp4 = planning_dir / "exports" / res["filename"]
    assert out_mp4.is_file()
    dur = float(
        subprocess.check_output(
            [
                "ffprobe", "-v", "error", "-show_entries", "format=duration",
                "-of", "default=nw=1:nk=1", str(out_mp4),
            ]
        ).decode().strip()
    )
    assert dur >= 2.25, f"Expected freeze-padded export >= 2.25s, got {dur:.3f}s"
