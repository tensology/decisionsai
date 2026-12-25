"""Unit tests for the 100x Cutroom pipeline: pre-spend gate, surgical range splice, tail extension, QA pins, and Promote."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from distr.core.planning.cutroom_cinetic import extract_qa_pins
from distr.core.planning.cutroom_patch import append_tail_video, patch_final_range, splice_video_range
from distr.core.planning.gen_models import check_provider_preflight


def _make_mp4(path: Path, *, color: str = "#112233", duration_s: float = 3.0, with_audio: bool = True) -> None:
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", f"color=c={color}:s=320x180:r=24:d={duration_s}",
    ]
    if with_audio:
        cmd.extend(["-f", "lavfi", "-i", f"anullsrc=r=48000:cl=stereo:d={duration_s}"])
    cmd.extend(["-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p"])
    if with_audio:
        cmd.extend(["-c:a", "aac", "-b:a", "128k", "-shortest"])
    cmd.append(str(path))
    subprocess.run(cmd, check=True, timeout=30)


def test_check_provider_preflight_quantizes_duration_and_flags_capabilities():
    res = check_provider_preflight(
        "kie:kling-4.0/flash-reference-to-video:720p",
        duration_s=2.4,
        image_count=3,
        has_video_guide=True,
        check_balance=False,
        settings={"kie_key": "test-key"},
    )
    assert res["ok"] is True
    assert res["quantized_duration_s"] == 3
    assert res["supports_video_guide"] is True
    assert any("quantizes" in w for w in res["warnings"])

    missing = check_provider_preflight(
        "kie:kling-2.6/image-to-video",
        duration_s=2.0,
        image_count=0,
        check_balance=False,
        settings={},
    )
    assert missing["ok"] is False
    assert len(missing["blockers"]) >= 2


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="ffmpeg/ffprobe required")
def test_splice_video_range_and_append_tail(tmp_path: Path):
    base = tmp_path / "base.mp4"
    patch = tmp_path / "patch.mp4"
    tail = tmp_path / "tail.mp4"
    _make_mp4(base, color="#0b1120", duration_s=4.0, with_audio=True)
    _make_mp4(patch, color="#0ea5e9", duration_s=2.0, with_audio=False)
    _make_mp4(tail, color="#1e293b", duration_s=3.0, with_audio=False)

    spliced = tmp_path / "spliced.mp4"
    meta = splice_video_range(base, patch, spliced, start_s=1.0, end_s=2.5, fps=24.0)
    assert spliced.is_file()
    assert 3.85 <= meta["duration_s"] <= 4.15
    assert meta["seam_in_delta"] is not None and meta["seam_in_delta"] > 0.1

    extended = tmp_path / "extended.mp4"
    tmeta = append_tail_video(spliced, tail, extended, extend_s=2.0, fps=24.0)
    assert extended.is_file()
    assert 5.8 <= tmeta["duration_s"] <= 6.2


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="ffmpeg/ffprobe required")
def test_patch_final_range_dry_run_and_extract_qa_pins(tmp_path: Path):
    pdir = tmp_path / ".planning"
    vdir = pdir / "final-renders" / "board-99" / "v001"
    vdir.mkdir(parents=True)
    # Create a 3s video with an abrupt bright flash at 1.0s-1.5s
    part1 = tmp_path / "p1.mp4"
    part2 = tmp_path / "p2.mp4"
    _make_mp4(part1, color="#050814", duration_s=3.0, with_audio=False)
    _make_mp4(part2, color="#ffffff", duration_s=1.0, with_audio=False)
    final_mp4 = vdir / "final.mp4"
    splice_video_range(part1, part2, final_mp4, start_s=1.0, end_s=1.5, fps=24.0)

    dry = patch_final_range(
        pdir,
        board_id=99,
        base_version="v001",
        start_s=0.5,
        end_s=2.0,
        model_id="kie:kling-4.0/flash-reference-to-video:720p",
        prompt="Fix flash",
        dry_run=True,
    )
    assert dry["dry_run"] is True
    assert dry["preflight"]["quantized_duration_s"] == 3

    pins = extract_qa_pins(pdir, 99, "v001")
    assert len(pins) >= 1
    assert any(0.8 <= p["time_s"] <= 1.7 for p in pins)
    assert (vdir / "qa_pins.json").is_file()
    saved = json.loads((vdir / "qa_pins.json").read_text(encoding="utf-8"))
    assert len(saved) == len(pins)
