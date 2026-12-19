import wave

import numpy as np
import pytest

from distr.core.planning import plan_tools
from distr.core.planning.cutroom_sync import RATE, compare_audio, frame_map


def test_local_lag_and_silence():
    ref = np.random.default_rng(12).standard_normal(3*RATE).astype("float32")
    assert compare_audio(ref, ref, 30)["aligned"]
    late = np.r_[ref[:RATE], np.zeros(800), ref[RATE:-800]]
    result = compare_audio(ref, late, 30)
    assert not result["aligned"]
    assert result["windows"][1]["lag_ms"] == 50
    assert result["windows"][0]["status"] == "aligned"
    assert not compare_audio(ref, ref[:RATE], 30)["aligned"]
    assert not compare_audio(ref, ref*0, 30)["aligned"]
    assert not compare_audio(ref*0, ref*0, 30)["aligned"]


def test_map():
    assert frame_map([[0, 4], [60, 94]])[0]["source_frames_per_output_frame"] == 1.5
    for pairs in ([[0, 1], [2, 1]], [[1, 0], [0, 2]], [[1, -1]], [[0, 1], [1, 2.1]]):
        with pytest.raises(ValueError):
            frame_map(pairs)


def test_project_cues(tmp_path, monkeypatch):
    monkeypatch.setattr(plan_tools, "cutroom_inspect", lambda *a, **kw: dict(
        ok=True, markers=[dict(time=.5, title="hit")], revision=3))
    folder = tmp_path / "media"
    folder.mkdir()
    samples = np.zeros(RATE, dtype="<i2")
    samples[RATE//2+80] = 12000
    with wave.open(str(folder/"cue.wav"), "wb") as f:
        f.setparams((1, 2, RATE, 0, "NONE", ""))
        f.writeframes(samples.tobytes())
    tool = plan_tools.DISPATCH["cutroom_sync"]
    data = tool(1, "cue.wav", 30, project_folder=tmp_path, envelope_start_frame=10)
    assert len(data["envelope"]["values"]) == 20
    assert np.argmax(data["envelope"]["values"]) == 5
    assert data["cues"][0]["frame"] == 15
    assert data["cues"][0]["local_amplitude_peak_s"] == .505
    assert not tool(1, "../cue.wav", 30, project_folder=tmp_path)["ok"]
    assert not tool(1, "cue.wav", 0, project_folder=tmp_path)["ok"]


def test_conform_audio_roundtrip(tmp_path):
    import cv2
    from distr.core.planning.cutroom_sync import conform_picture, analyze
    from distr.core.planning.final_render import _assemble_segments

    src = tmp_path / "source.mp4"
    writer = cv2.VideoWriter(str(src), cv2.VideoWriter_fourcc(*"mp4v"), 24, (160, 90))
    for i in range(24):
        writer.write(np.full((90, 160, 3), 190 if i >= 8 else 20, dtype="uint8"))
    writer.release()
    clip = tmp_path / "cut.mp4"
    conform_picture(src, clip, [[0, 0], [12, 8], [24, 24]], 24)
    with pytest.raises(FileExistsError):
        conform_picture(src, clip, [[0, 0], [24, 24]], 24)
    cap = cv2.VideoCapture(str(clip))
    levels = [cap.read()[1].mean() for _ in range(24)]
    assert max(levels[:12]) < 35 and min(levels[12:]) > 175 and not cap.read()[0]
    cap.release()
    from distr.core.planning.cutroom_sync import reference_windows
    cv2.imwrite(str(tmp_path / "bright.png"), np.full((90, 160, 3), 190, dtype="uint8"))
    match = reference_windows(clip, tmp_path, [
        dict(start_frame="bright", start_s=8/24), dict(start_frame="../escape", start_s=0)])
    assert len(match["comparisons"]) == 1
    assert match["comparisons"][0]["candidate"]["delta_frames"] == 4
    assert match["largest_changes"][0] == 12
    audio = tmp_path / "master.wav"
    with wave.open(str(audio), "wb") as f:
        f.setparams((1, 2, RATE, 0, "NONE", ""))
        f.writeframes(np.random.default_rng(8).integers(-6000, 6000, RATE, dtype="<i2").tobytes())
    result = tmp_path / "result.mp4"
    _assemble_segments([(clip, 1)], result, 1, audio, None, None)
    check = analyze(audio, [], 24, result)["audio_check"]
    assert check["aligned"] and abs(check["windows"][0]["lag_ms"]) < 1


def test_ordered_identity_bundle(tmp_path):
    from PIL import Image
    from distr.core.planning.cutroom_sync import reference_bundle

    shots = [dict(start_frame="wide", mid_frame="face", end_frame="action")]
    for name, color in (("face", "red"), ("wide", "blue"), ("action", "green")):
        Image.new("RGB", (64, 36), color).save(tmp_path / (name + ".png"))
    bundle = reference_bundle(tmp_path, shots, ["face", "wide", "action"])
    assert [(r["slot"], r["key"]) for r in bundle] == [(1, "face"), (2, "wide"), (3, "action")]
    for bad in (["face", "face"], ["../secret"], ["unknown"]):
        with pytest.raises(ValueError):
            reference_bundle(tmp_path, shots, bad)


def test_envelope_has_no_fractional_frame_drift(monkeypatch):
    from distr.core.planning import cutroom_sync as sync

    pcm = np.zeros(RATE * 10, dtype="float32")
    pcm[9*RATE:] = .5
    monkeypatch.setattr(sync, "_pcm", lambda _: pcm)
    values = sync.motion_envelope(None, 24)
    assert len(values) == 240
    assert values[:216] == [0]*216
    assert values[216:] == [1]*24
    assert len(sync.motion_envelope(None, 30000/1001)) == 300
