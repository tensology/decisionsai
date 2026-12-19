import cv2
import numpy as np
import pytest

from distr.core.planning import cutroom_flow as flow, plan_tools


def clip(path, frames):
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), 24, (320, 180))
    assert writer.isOpened()
    for f in frames:
        writer.write(f)
    writer.release()


@pytest.mark.parametrize("cut,authorized,expected", [(True, False, [12]), (False, False, []), (True, True, [])])
def test_cut(tmp_path, monkeypatch, cut, authorized, expected):
    path = tmp_path/"clip.mp4"
    clip(path, [np.full((180,320,3), 180 if cut and i>=12 else 20, np.uint8) for i in range(24)])
    master = np.random.default_rng(22).normal(size=16000)
    monkeypatch.setattr(flow.sync, "_pcm", lambda _: master)
    report = flow.judge(path, path, tmp_path, [dict(start_s=0)],
                        dict(fps=24, cues=[], audio_check=dict(aligned=True)),
                        dict(continuous=[[0,23]],authorized_cuts=[12] if authorized else []))
    assert [item["frame"] for item in report["breaks"]] == expected
    assert report["audio_aligned"]
    assert not report["meets_numeric_gate"]


def test_light_and_floor():
    series = [flow.lighting(np.full((180,320,3), j, np.uint8))["luma"] for j in (5,15,25,35)]
    assert series[0]<series[-1] and flow.rise(series)>.75
    assert flow.rise([15]*4)==0 and flow.rise([5,5,35,35])==0
    wet = np.zeros((180,320,3),np.uint8)
    wet[:,::4] = 200
    dry = np.full_like(wet,50)
    assert wet.mean()==dry.mean()
    assert flow.floor(wet)["wetness"]>flow.floor(dry)["wetness"]


def test_visual_jump(tmp_path):
    path = tmp_path/"jump.mp4"
    frames = [np.zeros((180,320,3),np.uint8) for _ in range(90)]
    for i,im in enumerate(frames):
        y = 115 if i<80 else 85
        cv2.rectangle(im,(140,y),(175,y+20),(230,230,230),-1)
    clip(path, frames)
    _, decoded = flow.decode(path,24,range(90))
    frame = flow.jump_frame(decoded,76)
    assert flow.offset(frame,76,24)["offset_frames"]==4
    assert flow.offset(frame,76,24)["offset_ms"]==pytest.approx(166.667)


def test_flow_path(tmp_path):
    assert "cutroom_flow" in plan_tools.TOOL_SCHEMAS
    for name in ("../escape.mp4","/elsewhere/file.mp4"):
        r = plan_tools.DISPATCH["cutroom_flow"](252,"master.wav",24,video=name,project_folder=tmp_path)
        assert not r["ok"] and "project media" in r["summary"]


def test_cue_drift():
    arr=np.random.default_rng(7).normal(size=64000)
    assert flow.cue_audio(arr,np.r_[np.zeros(800),arr],2.34,24)["lag_ms"]==50
    assert flow.cue_audio(arr,arr[800:],2.34,24)["lag_ms"]==-50


@pytest.mark.parametrize("join,expected", [("cut", True), ("continuous", False), ("dissolve", False)])
def test_board_join(tmp_path, monkeypatch, join, expected):
    path = tmp_path/"clip.mp4"
    clip(path, [np.full((180,320,3), 20 if i<12 else 180, np.uint8) for i in range(24)])
    master = np.random.default_rng(22).normal(size=16000)
    monkeypatch.setattr(flow.sync, "_pcm", lambda _: master)
    report = flow.judge(path, path, tmp_path,
                        [dict(start_s=0, motion_class="still"),
                         dict(start_s=.5, motion_class="still", join_instruction=join)],
                        dict(fps=24, cues=[], audio_check=dict(aligned=True)), {})
    assert report["meets_numeric_gate"] is expected


def test_frozen_run(tmp_path, monkeypatch):
    path = tmp_path/"clip.mp4"
    clip(path, [np.full((180,320,3), 20+5*i, np.uint8) for i in [0,1,2,2,2,3,4,5]])
    master = np.random.default_rng(22).normal(size=16000)
    monkeypatch.setattr(flow.sync, "_pcm", lambda _: master)
    report = flow.judge(path, path, tmp_path, [dict(start_s=0, motion_class="motion")],
                        dict(fps=24, cues=[], audio_check=dict(aligned=True)), {})
    assert [item["frame"] for item in report["breaks"]] == [3,4]


def test_localized_cue_and_silent_lead():
    rng = np.random.default_rng(52)
    reference = rng.normal(size=48000).astype("float32")
    reference[:8000] = 0
    output = reference.copy()
    output[30000:35000] = reference[29200:34200]
    quiet = flow.cue_audio(reference, output, 0, 24)
    assert quiet["status"] == "silent" and quiet["output_quiet"]
    assert flow.cue_audio(reference, output, .5, 24)["lag_ms"] == 0
    assert flow.cue_audio(reference, output, 2, 24)["lag_ms"] == 50
