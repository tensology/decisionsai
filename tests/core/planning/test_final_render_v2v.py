from pathlib import Path
import pytest

from distr.core.planning import final_render as fr, gen_models as gm


def test_plan_render_segments_wan27_videoedit_and_kling4_multiref(tmp_path):
    shots = [
        {"shot_key": "s1", "start_s": 0.0, "end_s": 3.5, "start_frame": "f1", "end_frame": "f2", "caption": "Orb and burst"},
        {"shot_key": "s2", "start_s": 3.5, "end_s": 7.0, "start_frame": "f3", "end_frame": "f4", "caption": "Tail flick and back climb"},
        {"shot_key": "s3", "start_s": 7.0, "end_s": 10.08, "start_frame": "f5", "end_frame": "f6", "caption": "7s cut, scream, logo"},
    ]
    plan_w = fr.plan_render_segments(
        tmp_path,
        board_id=252,
        model_id="kie:wan/2-7-videoedit:1080p",
        shots=shots,
        duration_s=10.08,
        previz_spec={"version": "v009", "shots": []},
    )
    assert plan_w["accepts_video"] is True
    assert plan_w["previz_version"] == "v009"
    assert plan_w["segment_count"] == 1
    assert plan_w["segments"][0]["reference_screens"] == ["f1"]
    assert plan_w["estimated_cost_usd"] == 1.20

    plan_k = fr.plan_render_segments(
        tmp_path,
        board_id=252,
        model_id="kie:kling-4.0/flash-reference-to-video:720p",
        shots=shots,
        duration_s=10.08,
        previz_spec={"version": "v009", "shots": []},
    )
    assert plan_k["accepts_video"] is True
    assert plan_k["segment_count"] == 1
    assert plan_k["segments"][0]["reference_screens"] == ["f1", "f2", "f3", "f4", "f5", "f6"]


def test_submit_video_task_wan27_videoedit_and_kling4_payloads(tmp_path, monkeypatch):
    fake_vid = tmp_path / "previz.mp4"
    fake_vid.write_bytes(b"\x00\x00\x00\x18ftypmp42")
    fake_img = tmp_path / "shot_tide_083.png"
    fake_img.write_bytes(b"\x89PNG\r\n\x1a\n")
    captured = {}

    monkeypatch.setattr(gm, "_kie_upload", lambda key, p: f"https://files.example/{p.name}")

    def fake_http(method, url, headers, body=None, timeout=60):
        captured["url"] = url
        captured["body"] = body
        return {"code": 200, "data": {"taskId": "task-ok-123"}}

    monkeypatch.setattr(gm, "_http_json", fake_http)

    res = gm.submit_video_task(
        model_id="kie:wan/2-7-videoedit:1080p",
        prompt="Frame-locked cinematic 3D restyle",
        image_paths=[fake_img],
        video_paths=[fake_vid],
        settings={"kie_key": "test-key"},
    )
    assert res == {"provider": "kie", "task_id": "task-ok-123"}
    assert captured["body"]["model"] == "wan/2-7-videoedit"
    inp = captured["body"]["input"]
    assert inp["video_url"] == "https://files.example/previz.mp4"
    assert inp["reference_image"] == "https://files.example/shot_tide_083.png"
    assert inp["duration"] == 0
    assert inp["resolution"] == "1080p"
    assert inp["audio_setting"] == "origin"
    assert inp["prompt_extend"] is False
    assert inp["watermark"] is False

    res2 = gm.submit_video_task(
        model_id="kie:kling-4.0/flash-reference-to-video:720p",
        prompt="Follow @video_1 with look from @image_1",
        image_paths=[fake_img],
        video_paths=[fake_vid],
        settings={"kie_key": "test-key"},
    )
    assert res2 == {"provider": "kie", "task_id": "task-ok-123"}
    assert captured["body"]["model"] == "kling-4.0/flash-reference-to-video"
    inp2 = captured["body"]["input"]
    assert inp2["video_urls"] == ["https://files.example/previz.mp4"]
    assert inp2["image_urls"] == ["https://files.example/shot_tide_083.png"]
    assert inp2["duration"] == 10

    with pytest.raises(ValueError, match="requires a pre-vis video reference"):
        gm.submit_video_task(
            model_id="kie:wan/2-7-videoedit:1080p",
            prompt="No video",
            image_paths=[],
            video_paths=[],
            settings={"kie_key": "test-key"},
        )
