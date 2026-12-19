import hashlib
import json

import cv2
import numpy as np
import pytest

from distr.core.planning import cutroom_director as cd, plan_tools


def _write_clip(path, frames, fps=24):
    path.parent.mkdir(parents=True, exist_ok=True)
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), fps, (320, 180))
    assert writer.isOpened()
    for frame in frames:
        writer.write(frame)
    writer.release()


def _synthetic_pcm(seconds=2.0, pulse_times=(0.5, 1.0, 1.5)):
    rate = cd.sync.RATE
    samples = np.zeros(int(rate * seconds), dtype=np.float32)
    t = np.arange(len(samples)) / rate
    for pt in pulse_times:
        env = np.exp(-((t - pt) / 0.015) ** 2)
        samples += env * np.sin(2 * np.pi * 880 * t)
    return samples


def test_review_request_detects_review_only_and_ignores_context_json():
    ctx = json.dumps({"board_id": 252, "board_title": "Audit Reel", "playhead_s": 1.0})
    assert cd.review_request(f"[Cutroom context: {ctx}]\n\n/review How is the comic timing?")
    assert cd.review_request(f"[Cutroom context: {ctx}]\n\nPlease critique the v006 pacing.")
    assert cd.review_request(f"[Cutroom context: {ctx}]\n\nAssess the audio sync, do not edit.")
    assert not cd.review_request(f"[Cutroom context: {ctx}]\n\nMove the title card to 2.5s.")


def test_composition_detects_hue_regions():
    frame = np.zeros((180, 320, 3), dtype=np.uint8)
    # BGR cyan = (255, 255, 0) -> HSV H=90
    frame[20:80, 40:120] = (255, 255, 0)
    # BGR orange/warm = (0, 140, 255) -> HSV H~16
    frame[100:160, 200:280] = (0, 140, 255)
    colors = cd.composition(frame)
    assert "cyan" in colors and "warm" in colors
    assert colors["cyan"][1] < 0.5 and colors["warm"][1] > 0.5


def test_review_and_scene_notes_sha256_validation(tmp_path, monkeypatch):
    video = tmp_path / "clip.mp4"
    frames = []
    for i in range(48):
        img = np.full((180, 320, 3), 25, dtype=np.uint8)
        x = 40 + i * 4
        cv2.rectangle(img, (x, 60), (x + 30, 110), (255, 255, 0), -1)
        frames.append(img)
    _write_clip(video, frames)
    pcm = _synthetic_pcm(seconds=2.0)
    monkeypatch.setattr(cd.sync, "_pcm", lambda _: pcm)
    cd._scan.cache_clear()

    rep = cd.review(video, video, playhead_s=1.0, cues=[{"frame": 12, "label": "beat 1"}])
    assert rep["frames"] == 48
    assert rep["playhead_frame"] == 24
    assert rep["soundtrack"]["aligned"] is True
    assert len(rep["beats"]) == 1
    assert rep["beats"][0]["label"] == "beat 1"
    assert any("cyan" in row["colors"] for row in rep["picture_window"])

    digest = hashlib.sha256(video.read_bytes()).hexdigest()
    notes_path = video.with_name("director.json")
    notes_path.write_text(json.dumps({
        "sha256": digest,
        "revision": 7,
        "beats": [{"frame": 12, "label": "tail flick"}],
        "ignored_key": "drop me",
    }))
    notes = cd.scene_notes(video)
    assert notes is not None
    assert notes["revision"] == 7
    assert "ignored_key" not in notes

    notes_path.write_text(json.dumps({"sha256": "deadbeef", "revision": 7}))
    assert cd.scene_notes(video) is None


def test_plan_tool_cutroom_director_dispatch_and_validation(tmp_path, monkeypatch):
    planning = tmp_path / ".planning"
    previz_dir = planning / "blender-previz" / "board-252" / "v006"
    video = previz_dir / "render.mp4"
    frames = [np.full((180, 320, 3), 20 + (i % 10) * 5, dtype=np.uint8) for i in range(30)]
    _write_clip(video, frames)
    pcm = _synthetic_pcm(seconds=1.5, pulse_times=(0.4, 0.8))
    monkeypatch.setattr(cd.sync, "_pcm", lambda _: pcm)
    cd._scan.cache_clear()

    monkeypatch.setattr(
        plan_tools,
        "cutroom_inspect",
        lambda item_id, project_folder=None: {
            "ok": True,
            "item_id": item_id,
            "revision": 15,
            "shots": [{"start_s": 0.4, "note": "Tail flick"}],
        },
    )
    from distr.core.planning import blender_previz as bp
    monkeypatch.setattr(
        bp,
        "get_previz_media",
        lambda p, item_id, version, kind: (video, "video/mp4"),
    )

    res = plan_tools.cutroom_director(
        252,
        previz_version="v006",
        playhead_s=0.5,
        project_folder=str(tmp_path),
        reason="review timing",
    )
    assert res["ok"] is True
    assert res["review_only"] is True
    assert res["version"] == "v006"
    assert res["playhead_frame"] == 12
    assert res["beats"][0]["label"] == "Tail flick"

    bad = plan_tools.cutroom_director(
        252,
        previz_version="v006",
        audio="/etc/passwd",
        project_folder=str(tmp_path),
        reason="reject absolute audio",
    )
    assert bad["ok"] is False


def test_picture_only_without_audio_does_not_imply_sync(tmp_path):
    video = tmp_path / 'silent.mp4'
    _write_clip(video, [np.full((180, 320, 3), i * 10, np.uint8) for i in range(12)])
    result = cd.review(video, playhead_s=0.5)
    assert result['soundtrack']['aligned'] is None
    assert result['pacing']['accent_coincidence'] is None
    assert result['playhead_frame'] == 11
    with pytest.raises(ValueError):
        cd.review(video, cues=[dict(frame=12)])
    with pytest.raises(ValueError):
        cd.source(tmp_path, 1, '../v001')


def test_bad_metadata(tmp_path):
    video = tmp_path / 'test.mp4'
    video.write_bytes(b'abc')
    (tmp_path / 'director.json').write_text('{')
    assert cd.scene_notes(video) is None


def test_reference_midpoint_and_no_external_reference(tmp_path):
    video = tmp_path / 'test.mp4'
    frame = np.full((180, 320, 3), 0, np.uint8)
    _write_clip(video, [frame] * 24)
    ref = tmp_path / 'ignite.png'
    assert cv2.imwrite(str(ref), frame + 255)
    shots = [dict(start_s=0., end_s=1., mid_frame='ignite', start_frame='first')]
    result = cd.reference_at(tmp_path, shots, video, 12, 24)
    assert result['target_frame'] == 12 and result['anchor'] == 'ignite'
    assert result['storyboard']['highlights_pct'] == 100
    assert result['preview']['lower_fifth_luma'] == 0
    (tmp_path / 'alias.png').symlink_to(ref)
    for invalid in ['../ignite', 'alias']:
        shots[0]['mid_frame'] = invalid
        assert cd.reference_at(tmp_path, shots, video, 12, 24) is None
