"""Tests for Storyboard NLE timeline: MIT Cut Room snap/markers, board duration/markers, and local FFmpeg MP4 export."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from distr.core.planning.timeline_export import export_storyboard_mp4, resolve_export_file


def test_board_duration_markers_and_cutroom_snap_modules():
    root = Path(__file__).resolve().parents[3]
    gen_mod = (root / "distr/gui/web/static/development/planning/generative-board.js").as_uri()
    snap_mod = (root / "distr/gui/web/static/development/planning/cutroom/timelineSnap.js").as_uri()
    marker_mod = (root / "distr/gui/web/static/development/planning/cutroom/timelineMarkers.js").as_uri()
    script = f"""
import {{ readBoardDuration, setBoardDuration, readBoardMarkers, setBoardMarkers, setBoardMain, isMainBoardContent, setBoardType }} from {json.dumps(gen_mod)};
import {{ findClosestTimelineSnap, formatTimelineSnapTime }} from {json.dumps(snap_mod)};
import {{ normalizeTimelineMarkers }} from {json.dumps(marker_mod)};

let content = 'screen "Shot 1" id=shot_1\\n';
content = setBoardMain(content, true);
content = setBoardDuration(content, 7.08);
const normMarkers = normalizeTimelineMarkers([{{ id: 'm1', time: 2.5, title: 'Beat 1', color: 'amber' }}]);
content = setBoardMarkers(content, normMarkers);
content = setBoardType(content, 'generative');
content = setBoardType(content, 'shot');

const hit = findClosestTimelineSnap(2.47, [{{ time: 0, edge: 'start' }}, {{ time: 2.5, edge: 'start' }}], 0.1);
console.log(JSON.stringify({{
  isMain: isMainBoardContent(content),
  duration: readBoardDuration(content),
  markers: readBoardMarkers(content),
  snapTime: hit?.time ?? null,
  snapLabel: formatTimelineSnapTime(2.5),
}}));
"""
    proc = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True, check=True)
    data = json.loads(proc.stdout)
    assert data["isMain"] is True
    assert data["duration"] == 7.08
    assert len(data["markers"]) == 1 and data["markers"][0]["time"] == 2.5
    assert data["snapTime"] == 2.5
    assert data["snapLabel"] == "00:02.50"


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")
def test_export_storyboard_mp4_renders_real_mp4(tmp_path):
    res = export_storyboard_mp4(
        tmp_path,
        clips=[
            {"screen_key": "shot_missing_1", "caption": "Intro", "duration": 0.6},
            {"screen_key": "shot_missing_2", "caption": "Reveal", "duration": 0.6},
        ],
        board_name="DecisionsAI Intro",
        width=320,
        height=180,
        fps=15,
    )
    assert res["ok"] is True
    assert res["clip_count"] == 2
    assert res["duration_s"] == 1.2
    out_file = resolve_export_file(tmp_path, res["filename"])
    assert out_file.is_file()
    assert out_file.stat().st_size > 500

    with pytest.raises(ValueError):
        resolve_export_file(tmp_path, "../escape.mp4")
