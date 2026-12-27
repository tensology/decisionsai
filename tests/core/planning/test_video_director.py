"""Tests for GPT-6.3 Astra multimodal Video Director (Files + Responses API) and FastAPI routes."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from distr.core.planning import blender_previz as bp, final_render as fr, video_director as vd
from distr.gui.web.routes.development.planning import register_routes


def _seed_completed_final(pdir: Path, board_id: int = 55) -> Path:
    vdir = pdir / "final-renders" / f"board-{board_id}" / "v001"
    vdir.mkdir(parents=True, exist_ok=True)
    (vdir / "final.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"0" * 4096)
    (vdir / "job.json").write_text(
        json.dumps({
            "version": "v001",
            "board_id": board_id,
            "status": "completed",
            "model_id": "kie:veo-3-1:veo3_lite",
            "model_name": "Veo 3.1 Lite",
            "duration_s": 10.08,
            "segments": [
                {"index": 0, "start_s": 0.0, "end_s": 6.0, "shots": ["Opening"], "prompt": "seg 1 prompt", "status": "completed"},
                {"index": 1, "start_s": 6.0, "end_s": 10.08, "shots": ["Mascot"], "prompt": "seg 2 prompt", "status": "completed"},
            ],
            "has_video": True,
        }),
        encoding="utf-8",
    )
    return vdir


def test_audit_final_render_dry_run_and_responses_api_with_cleanup(tmp_path: Path, monkeypatch):
    pdir = tmp_path / "planning"
    _seed_completed_final(pdir)
    audio = tmp_path / "soundtrack.wav"
    audio.write_bytes(b"RIFF" + b"0" * 2048)

    dry = vd.audit_final_render(pdir, board_id=55, version="v001", audio_path=audio, dry_run=True, settings={"openai_key": "sk-test"})
    assert dry["dry_run"] is True
    assert dry["available"] is True
    assert dry["estimated_cost_usd"] > 0
    assert "final.mp4" in dry["media_files"]

    calls: list[tuple[str, str, dict | None]] = []

    class FakeResponse:
        def __init__(self, status_code: int, payload: dict):
            self.status_code = status_code
            self._payload = payload
            self.text = json.dumps(payload)

        def json(self):
            return self._payload

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, **kwargs):
            if url.endswith("/files"):
                fid = f"file-{len([c for c in calls if c[0] == 'UPLOAD']) + 1}"
                calls.append(("UPLOAD", fid, None))
                return FakeResponse(200, {"id": fid})
            calls.append(("RESPONSES", url, kwargs.get("json")))
            return FakeResponse(
                200,
                {
                    "status": "completed",
                    "model": "gpt-6.3-astra",
                    "usage": {"input_tokens": 100, "output_tokens": 20},
                    "output": [{"type": "video_read_call"}],
                    "output_text": json.dumps({
                        "overall_score": 82,
                        "verdict": "needs_fix",
                        "summary": "Segment 1 matches audio well; Segment 2 morphs logo slightly.",
                        "audio_sync_notes": "Clean beat hit at 3.0s.",
                        "visual_continuity_notes": "Orb scale drifts at 6.1s.",
                        "segment_verdicts": [
                            {"segment_index": 0, "status": "pass", "note": "Clean", "suggested_prompt_fix": ""},
                            {"segment_index": 1, "status": "fail", "note": "Orb shrinks", "suggested_prompt_fix": "Keep orb scale locked at 6.0s."},
                        ],
                        "issues": [{"timestamp_s": 6.1, "segment_index": 1, "category": "continuity", "detail": "Orb scale jumps"}],
                    })
                },
            )

        def delete(self, url, **kwargs):
            calls.append(("DELETE", url.rsplit("/", 1)[-1], None))
            return FakeResponse(200, {"deleted": True})

    monkeypatch.setattr(httpx, "Client", FakeClient)

    res = vd.audit_final_render(pdir, board_id=55, version="v001", audio_path=audio, dry_run=False, settings={"openai_key": "sk-test"})
    assert res["dry_run"] is False
    assert res["report"]["overall_score"] == 82
    assert res["report"]["segment_verdicts"][1]["status"] == "fail"

    resp_call = next(c[2] for c in calls if c[0] == "RESPONSES")
    assert resp_call["model"] == "gpt-6.3-astra"
    assert resp_call["tools"] == [{"type": "video_read", "execution": "server"}]
    content_types = [b["type"] for b in resp_call["input"][0]["content"]]
    assert "input_video_reference" in content_types and "input_audio" in content_types
    deleted = {c[1] for c in calls if c[0] == "DELETE"}
    assert deleted == {"file-1", "file-2"}

    saved_job = fr._read_job(pdir / "final-renders" / "board-55" / "v001")
    assert saved_job["qa_report"]["verdict"] == "needs_fix"

    receipt = {}
    vd._invoke_astra(prompt="Review only this clip.", video_items=[
        ("take", pdir / "final-renders" / "board-55" / "v001" / "final.mp4")
    ], settings={"openai_key": "sk-test"}, max_output_tokens=300, usage_receipt=receipt)
    bounded_call = [payload for method, _, payload in calls if method == "RESPONSES"][-1]
    assert bounded_call["max_output_tokens"] == 300
    assert bounded_call["reasoning"] == {"effort": "low"}
    assert receipt == {"status": "completed", "model": "gpt-6.3-astra",
                       "usage": {"input_tokens": 100, "output_tokens": 20}, "video_reads": 1}


def test_audit_deletes_uploaded_files_on_failure(tmp_path: Path, monkeypatch):
    pdir = tmp_path / "planning"
    _seed_completed_final(pdir)
    deleted: list[str] = []

    class BoomClient:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, **kwargs):
            class R:
                status_code = 200 if url.endswith("/files") else 500
                text = "upstream error"
                def json(self):
                    return {"id": "file-cleanup-test"}
            return R()

        def delete(self, url, **kwargs):
            deleted.append(url.rsplit("/", 1)[-1])

    monkeypatch.setattr(httpx, "Client", BoomClient)
    with pytest.raises(RuntimeError, match="500"):
        vd.audit_final_render(pdir, board_id=55, version="v001", dry_run=False, settings={"openai_key": "sk-test"})
    assert deleted == ["file-cleanup-test"]


def test_hardened_final_render_and_audit_routes(tmp_path: Path, monkeypatch):
    app = FastAPI()
    router = APIRouter(prefix="/api")
    register_routes(router, None)
    app.include_router(router)

    pdir = tmp_path / "planning"
    _seed_completed_final(pdir, board_id=55)

    from distr.core.planning import iface_shots, service, stencil_ops

    monkeypatch.setattr(iface_shots, "_workspace_dirs", lambda wid: (str(tmp_path), str(tmp_path)))
    monkeypatch.setattr(iface_shots, "_planning_dir", lambda folder, root: pdir)
    monkeypatch.setattr(service, "get_workspace", lambda wid: {"id": wid, "items": [{"id": 55, "content_format": "wire", "content": 'screen "S1" id=shot_1\n'}]})
    monkeypatch.setattr(stencil_ops, "load_plan_setup", lambda d: {"assets": {}})
    monkeypatch.setattr(bp, "latest_previz", lambda *a, **kw: None)
    monkeypatch.setattr(vd, "audit_final_render", lambda *a, **kw: {"ok": True, "dry_run": kw.get("dry_run"), "cost_label": "~$0.03", "available": True})
    monkeypatch.setattr(vd, "audit_blender_preview", lambda *a, **kw: {"ok": True, "dry_run": kw.get("dry_run"), "cost_label": "~$0.02", "available": True})
    monkeypatch.setattr(fr, "start_final_render_job", lambda *a, **kw: {"version": "v002", "status": "queued", "segment_count": 2, "segments": []})

    with TestClient(app) as client:
        r_plan = client.post(
            "/api/workflows/studio/plan-workspaces/1/final-render/55/plan",
            json={
                "model_id": "kie:veo-3-1:veo3_lite",
                "duration_s": 10.08,
                "shots": [
                    {"shot_key": "s1", "caption": "Intro", "start_s": 0.0, "end_s": 5.0, "note": "Start"},
                    {"shot_key": "s2", "caption": "End", "start_s": 5.0, "end_s": 10.08, "note": "Finish"},
                ],
            },
        )
        assert r_plan.status_code == 200
        assert r_plan.json()["segment_count"] == 2

        r_start = client.post(
            "/api/workflows/studio/plan-workspaces/1/final-render/55/jobs",
            json={"model_id": "kie:veo-3-1:veo3_lite", "duration_s": 10.08, "shots": [{"shot_key": "s1", "caption": "Intro", "start_s": 0.0, "end_s": 10.08}]},
        )
        assert r_start.status_code == 200
        assert r_start.json()["version"] == "v002"

        r_job = client.get("/api/workflows/studio/plan-workspaces/1/final-render/55/jobs/v001")
        assert r_job.status_code == 200 and r_job.json()["version"] == "v001"
        assert client.get("/api/workflows/studio/plan-workspaces/1/final-render/55/jobs/v001/media").status_code == 200
        assert client.post("/api/workflows/studio/plan-workspaces/1/final-render/55/jobs/v001/audit", json={"dry_run": True}).json()["dry_run"] is True
        assert client.post("/api/workflows/studio/plan-workspaces/1/blender-previz/55/v001/audit", json={"dry_run": True}).json()["dry_run"] is True
