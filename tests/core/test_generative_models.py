"""Generative-board video/LLM models: catalog, dry run, and stubbed Kie.ai / Pixazo runs (no network, no spend)."""
from distr.core.planning import chats as ch, conversation as c
from tests.core.test_plan_conversation import respond, send, store  # noqa: F401  (fixture)

import json
import urllib.request

import pytest

from distr.core.planning import gen_models as gm

KEYS = {"kie_key": "k-test", "pixazo_key": "p-test"}
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("real network call attempted")
    monkeypatch.setattr(urllib.request, "urlopen", boom)
    monkeypatch.setattr(gm, "_sleep", lambda s: None)


@pytest.fixture
def pdir(tmp_path):
    (tmp_path / "gen-1-n1.png").write_bytes(PNG)
    (tmp_path / "gen-1-n2.png").write_bytes(PNG)
    return tmp_path


def test_catalog_entries_are_complete_and_unique():
    ids = [m["id"] for m in gm.GEN_MODEL_CATALOG]
    assert len(ids) == len(set(ids))
    providers = {
        "kie": {"video", "llm", "music", "sfx"}, "pixazo": {"video", "audio", "llm", "music"},
        "gemini": {"music"}, "suno": {"music"}, "elevenlabs": {"sfx"}, "fal": {"video", "sfx"},
        "assemblyai": {"audio"}, "local": {"sfx"}, "kling": {"video"}, "higgsfield": {"video"},
    }
    assert {m["provider"] for m in gm.GEN_MODEL_CATALOG} == providers.keys()
    for provider, kinds in providers.items():
        assert {m["kind"] for m in gm.GEN_MODEL_CATALOG if m["provider"] == provider} == kinds
    for m in gm.GEN_MODEL_CATALOG:
        assert m["id"].startswith(m["provider"] + ":")
        assert m["setting_key"] == ("" if m["provider"] == "local" else m["provider"] + "_key")
        assert m["source"].startswith("https://")
        assert m["cost_usd"] is None or m["cost_usd"] >= 0
        assert 0 <= m["min_images"] <= m["max_images"]


def test_list_includes_image_models_and_availability(monkeypatch):
    rows = gm.list_generative_models({"kie_key": "x"})
    kinds = {r["kind"] for r in rows}
    assert kinds == {"image", "video", "audio", "llm", "music", "sfx"}
    kie = [r for r in rows if r["provider"] == "kie" and r["kind"] != "image"]
    pix = [r for r in rows if r["provider"] == "pixazo" and r["kind"] != "image"]
    assert all(r["available"] for r in kie) and not any(r["available"] for r in pix)
    assert all("setting_key" not in r and "source" not in r for r in rows if r["kind"] != "image")


def test_dry_run_prices_without_calls(pdir, monkeypatch):
    monkeypatch.setattr(gm, "_http_json", lambda *a, **k: pytest.fail("called"))
    res = gm.run_generative_node(pdir, screen_key="gen-1-n3", model_id="kie:veo-3-1:veo3_fast", prompt="p",
                                 reference_screens=["gen-1-n1", "gen-1-n2", "gen-1-n1"], dry_run=True, settings=KEYS)
    assert res["dry_run"] and res["estimated_cost_usd"] == 0.30 and res["reference_files"] == ["gen-1-n1.png", "gen-1-n2.png"]


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("refs, message", [
    (["closing", "gen-1-n1", "gen-1-n2"], "at most 2"),
    (["missing", "gen-1-n2"], "missing or invalid"),
])
def test_veo_rejects_silent_frame_loss(pdir, dry_run, refs, message):
    (pdir / "closing.png").write_bytes(PNG)
    with pytest.raises(ValueError, match=message):
        gm.run_generative_node(pdir, screen_key="take", model_id="kie:veo-3-1:veo3_fast",
                               prompt="orbit", reference_screens=refs, dry_run=dry_run, settings=KEYS)


def test_validation(pdir, monkeypatch):
    with pytest.raises(ValueError, match="not in the video/LLM catalog"):
        gm.run_generative_node(pdir, screen_key="k", model_id="nope", prompt="p", settings=KEYS)
    with pytest.raises(ValueError, match="needs 1 wired image"):
        gm.run_generative_node(pdir, screen_key="k", model_id="kie:kling-2.6/image-to-video", prompt="p", settings=KEYS)
    with pytest.raises(ValueError, match="instruction"):
        gm.run_generative_node(pdir, screen_key="k", model_id="kie:deepseek-v4-1-flash", prompt="  ", settings=KEYS)
    import distr.core.third_party_keys as tpk
    monkeypatch.setattr(tpk, "kie_api_key", lambda: "")
    with pytest.raises(ValueError, match="not configured"):
        gm.run_generative_node(pdir, screen_key="k", model_id="kie:deepseek-v4-1-flash", prompt="p", settings={})


def test_kie_veo_first_last_frame_run(pdir, monkeypatch):
    calls = []

    def fake(method, url, headers, body=None, timeout=120):
        calls.append((method, url, body))
        assert headers["Authorization"] == "Bearer k-test"
        if url.endswith("/api/file-base64-upload"):
            assert body["base64Data"].startswith("data:image/png;base64,")
            return {"code": 200, "data": {"downloadUrl": f"https://tmp.example/{body['fileName']}"}}
        if url.endswith("/api/v1/jobs/createTask"):
            return {"code": 200, "data": {"taskId": "t1"}}
        if "recordInfo" in url:
            return {"code": 200, "data": {"state": "success", "resultJson": json.dumps({"resultUrls": ["https://cdn.example/v.mp4"]})}}
        raise AssertionError(url)

    monkeypatch.setattr(gm, "_http_json", fake)
    monkeypatch.setattr(gm, "_download", lambda url, timeout=300: b"MP4DATA")
    res = gm.run_generative_node(pdir, screen_key="gen-1-n3", model_id="kie:veo-3-1:veo3_fast", prompt="dolly in",
                                 reference_screens=["gen-1-n1", "gen-1-n2"], settings=KEYS)
    create = next(b for m, u, b in calls if u.endswith("createTask"))
    assert create["model"] == "veo-3-1"
    assert create["input"]["model"] == "veo3_fast" and create["input"]["generation_type"] == "FIRST_AND_LAST_FRAMES_2_VIDEO"
    assert create["input"]["image_urls"] == ["https://tmp.example/gen-1-n1.png", "https://tmp.example/gen-1-n2.png"]
    assert res["ok"] and res["kind"] == "video" and (pdir / "gen-1-n3.mp4").read_bytes() == b"MP4DATA"
    assert json.loads((pdir / "gen-1-n3.video.json").read_text())["model"] == "kie:veo-3-1:veo3_fast"
    assert not (pdir / "gen-1-n3.thumb.jpg").exists() and not (pdir / "gen-1-n3.png").exists()


def test_kie_kling_text_and_image(pdir, monkeypatch):
    bodies = []

    def fake(method, url, headers, body=None, timeout=120):
        if url.endswith("file-base64-upload"):
            return {"code": 200, "data": {"downloadUrl": "https://tmp.example/a.png"}}
        if url.endswith("createTask"):
            bodies.append(body)
            return {"code": 200, "data": {"taskId": "t"}}
        return {"data": {"state": "success", "resultJson": '{"resultUrls":["https://cdn.example/x.mp4"]}'}}

    monkeypatch.setattr(gm, "_http_json", fake)
    monkeypatch.setattr(gm, "_download", lambda url, timeout=300: b"V")
    gm.run_generative_node(pdir, screen_key="a", model_id="kie:kling-2.6/text-to-video", prompt="x", reference_screens=["gen-1-n1"], settings=KEYS)
    gm.run_generative_node(pdir, screen_key="b", model_id="kie:kling-2.6/image-to-video", prompt="x", reference_screens=["gen-1-n1"], settings=KEYS)
    assert bodies[0] == {"model": "kling-2.6/text-to-video", "input": {"prompt": "x", "sound": False, "aspect_ratio": "16:9", "duration": "5"}}
    assert bodies[1]["input"]["image_urls"] == ["https://tmp.example/a.png"] and bodies[1]["input"]["sound"] is False


def test_kie_error_code_in_body(pdir, monkeypatch):
    monkeypatch.setattr(gm, "_http_json", lambda *a, **k: {"code": 402, "msg": "Insufficient credits"})
    with pytest.raises(RuntimeError, match="402"):
        gm.run_generative_node(pdir, screen_key="a", model_id="kie:kling-2.6/text-to-video", prompt="x", settings=KEYS)
    assert not (pdir / "a.mp4").exists()


def test_kie_task_failure(pdir, monkeypatch):
    def fake(method, url, headers, body=None, timeout=120):
        if url.endswith("createTask"):
            return {"code": 200, "data": {"taskId": "t"}}
        return {"data": {"state": "fail", "failMsg": "content blocked"}}
    monkeypatch.setattr(gm, "_http_json", fake)
    with pytest.raises(RuntimeError, match="content blocked"):
        gm.run_generative_node(pdir, screen_key="a", model_id="kie:veo-3-1:veo3_lite", prompt="x", settings=KEYS)


def test_kie_llm_responses(pdir, monkeypatch):
    seen = {}

    def fake(method, url, headers, body=None, timeout=120):
        seen.update(url=url, body=body)
        return {"output": [{"type": "reasoning"}, {"type": "message", "content": [{"type": "output_text", "text": "A neon city at dusk."}]}]}

    monkeypatch.setattr(gm, "_http_json", fake)
    res = gm.run_generative_node(pdir, screen_key="gen-1-n4", model_id="kie:deepseek-v4-1-flash", prompt="Write a shot prompt", settings=KEYS)
    assert seen["url"] == "https://api.kie.ai/openai/v1/responses" and seen["body"]["model"] == "deepseek-v4-1-flash"
    assert seen["body"]["input"][0]["content"][0] == {"type": "input_text", "text": "Write a shot prompt"}
    assert res["ok"] and res["kind"] == "llm" and res["text"] == "A neon city at dusk."
    assert not list(pdir.glob("gen-1-n4*"))


def test_pixazo_seedance_runs(pdir, monkeypatch):
    import distr.core.pixazo_client as pc
    subs = []

    def fake(method, url, headers, body=None, timeout=120):
        assert headers["Ocp-Apim-Subscription-Key"] == "p-test"
        subs.append((url, body))
        return {"request_id": "r1", "status": "QUEUED"}

    monkeypatch.setattr(gm, "_http_json", fake)
    monkeypatch.setattr(pc, "pixazo_poll_status", lambda key, rid: {"status": "COMPLETED", "output": {"media_url": ["https://cdn.example/o.mp4"]}})
    monkeypatch.setattr(gm, "_download", lambda url, timeout=300: b"PV")
    gm.run_generative_node(pdir, screen_key="t", model_id="pixazo:seedance-2-5-flash/text-to-video", prompt="fox", settings=KEYS)
    gm.run_generative_node(pdir, screen_key="i", model_id="pixazo:seedance-2-5-flash/first-last-frame-to-video", prompt="fox",
                           reference_screens=["gen-1-n1", "gen-1-n2"], settings=KEYS)
    assert subs[0][0].endswith("/seedance-2-5-flash/v1/text-to-video")
    assert subs[0][1] == {"content": [{"type": "text", "text": "fox"}], "resolution": "480p", "ratio": "16:9", "duration": 4}
    assert subs[1][0].endswith("/seedance-2-5-flash/v1/first-last-frame-to-video")
    roles = [c.get("role") for c in subs[1][1]["content"][1:]]
    assert roles == ["first_frame", "last_frame"] and subs[1][1]["ratio"] == "adaptive"
    assert (pdir / "i.mp4").read_bytes() == b"PV"


def test_pixazo_nemotron_text_and_failure(pdir, monkeypatch):
    import distr.core.pixazo_client as pc
    monkeypatch.setattr(gm, "_http_json", lambda *a, **k: {"request_id": "r2"})
    monkeypatch.setattr(pc, "pixazo_poll_status", lambda key, rid: {"status": "COMPLETED", "output": {"output": " Answer. "}})
    res = gm.run_generative_node(pdir, screen_key="l", model_id="pixazo:nemotron-3-5-super-text", prompt="q", settings=KEYS)
    assert res["text"] == "Answer." and res["estimated_cost_usd"] is None and res["cost_label"] == "price unknown"
    monkeypatch.setattr(pc, "pixazo_poll_status", lambda key, rid: {"status": "ERROR", "error": "bad prompt"})
    with pytest.raises(RuntimeError, match="bad prompt"):
        gm.run_generative_node(pdir, screen_key="l", model_id="pixazo:nemotron-3-5-super-text", prompt="q", settings=KEYS)


def test_video_path_rejects_traversal(tmp_path):
    with pytest.raises(ValueError):
        gm.video_path(tmp_path, "../..")
    assert gm.video_path(tmp_path, "../x").parent == tmp_path


def test_routes_list_price_run_and_serve_video(tmp_path, monkeypatch):
    from fastapi import APIRouter, FastAPI
    from fastapi.testclient import TestClient

    import distr.core.planning.iface_shots as shots
    from distr.gui.web.routes.development import planning as planning_routes

    pdir = tmp_path / "planning"
    pdir.mkdir()
    monkeypatch.setattr(shots, "_workspace_dirs", lambda wid: (str(tmp_path), ""))
    monkeypatch.setattr(gm, "_load_settings", lambda: dict(KEYS))
    import distr.core.planning.frame_regen as fr
    monkeypatch.setattr(fr, "_load_settings", lambda: dict(KEYS))
    app = FastAPI()
    router = APIRouter()
    planning_routes.register_routes(router, templates=None)
    app.include_router(router, prefix="/api")
    api = TestClient(app)
    base = "/api/workflows/studio/plan-workspaces/3"

    models = api.get(f"{base}/generative-models").json()["models"]
    assert {m["kind"] for m in models} == {"image", "video", "audio", "llm", "music", "sfx"}
    assert all("setting_key" not in m for m in models if m["kind"] != "image")

    dry = api.post(f"{base}/generative-run", json={"screen_key": "gen-9-n1", "model_id": "kie:kling-2.6/text-to-video", "prompt": "x", "dry_run": True}).json()
    assert dry["dry_run"] and dry["estimated_cost_usd"] == 0.315
    bad = api.post(f"{base}/generative-run", json={"screen_key": "gen-9-n1", "model_id": "kie:kling-2.6/image-to-video", "prompt": "x"})
    assert bad.status_code == 422 and "wired image" in bad.json()["detail"]

    assert api.get(f"{base}/generative-video/gen-9-n1").status_code == 404
    monkeypatch.setattr(gm, "_http_json", lambda m, url, h, body=None, timeout=120: {"code": 200, "data": {"taskId": "t"}} if "createTask" in url
                        else {"data": {"state": "success", "resultJson": '{"resultUrls":["https://cdn.example/v.mp4"]}'}})
    monkeypatch.setattr(gm, "_download", lambda url, timeout=300: b"MP4")
    ran = api.post(f"{base}/generative-run", json={"screen_key": "gen-9-n1", "model_id": "kie:kling-2.6/text-to-video", "prompt": "x"}).json()
    assert ran["ok"] and ran["screen_key"] == "gen-9-n1"
    vid = api.get(f"{base}/generative-video/gen-9-n1")
    assert vid.status_code == 200 and vid.content == b"MP4" and vid.headers["content-type"] == "video/mp4"

    assert api.get(f"{base}/generative-audio/gen-9-n2").status_code == 404
    monkeypatch.setattr(gm, "_pixazo_audio", lambda spec, prompt, api_key, cfg: b"RIFF\x24\x00\x00\x00WAVEfmt ")
    ran_aud = api.post(f"{base}/generative-run", json={"screen_key": "gen-9-n2", "model_id": "pixazo:voxcpm", "prompt": "Hello"}).json()
    assert ran_aud["ok"] and ran_aud["screen_key"] == "gen-9-n2" and ran_aud["kind"] == "audio"
    aud = api.get(f"{base}/generative-audio/gen-9-n2")
    assert aud.status_code == 200 and aud.content.startswith(b"RIFF") and "wav" in aud.headers["content-type"]


# ---- frame_regen Pixazo image path (was importing a non-existent PixazoClient) --------------------------------
@pytest.mark.parametrize("model_id,model", [("pixazo:sdxl-base", "sdxl-base"), ("pixazo:nano-banana-2", "nano-banana-2")])
def test_frame_regen_pixazo_image_path(tmp_path, monkeypatch, model_id, model):
    import distr.core.pixazo_client as pc
    from distr.core.planning import frame_regen as fr

    calls = []
    monkeypatch.setattr(pc, "pixazo_generate_media_urls", lambda key, m, prompt, **kw: calls.append((key, m)) or ["https://cdn.example/i.png"])
    monkeypatch.setattr(pc, "download_url_to_bytes", lambda url, timeout=120: b"\x89PNG-stub")
    monkeypatch.setattr(fr, "_load_settings", lambda: {"pixazo_key": "p-test"})
    res = fr.regenerate_frame(tmp_path, screen_key="shot_01", note="orb", model_id=model_id)
    assert calls == [("p-test", model)]
    assert res["ok"] and (tmp_path / "shot_01.png").read_bytes() == b"\x89PNG-stub"


def test_frame_regen_pixazo_no_url(tmp_path, monkeypatch):
    import distr.core.pixazo_client as pc
    from distr.core.planning import frame_regen as fr

    monkeypatch.setattr(pc, "pixazo_generate_media_urls", lambda *a, **k: [])
    with pytest.raises(RuntimeError, match="no image URL"):
        fr._generate_pixazo("p", model="sdxl-base", api_key="k", out_path=tmp_path / "x.png")


# ---- LLM node output as an assistant turn in the plan chat ---------------------------------------------------
def test_append_assistant_turn_persists_and_reaches_next_turn_history(store, monkeypatch):
    from distr.core.planning.conversation import append_assistant_turn

    calls = respond(monkeypatch, {"reply": "ok", "edits": []})
    chat_id = append_assistant_turn(1, "Intro › LLM 4\n\nANSWER: neon city")
    conv = c.get_conversation(1, chat_id)
    assert [(m["role"], m["content"]) for m in conv["messages"]] == [("assistant", "Intro › LLM 4\n\nANSWER: neon city")]
    send()
    history = calls[-1][2]
    assert any(m.get("role") == "assistant" and "ANSWER: neon city" in str(m.get("content")) for m in history)


def test_append_assistant_turn_targets_chat_and_skips_archived(store, monkeypatch):
    from distr.core.planning.conversation import append_assistant_turn

    respond(monkeypatch, {"reply": "first", "edits": []})
    send()
    first = c.get_conversation(1)["chat_id"]
    second = ch.create_chat(1)["chat_id"]
    assert append_assistant_turn(1, "note for chat 1", chat_id=first) == first
    assert [m["content"] for m in c.get_conversation(1, first)["messages"]][-1] == "note for chat 1"
    assert c.get_conversation(1, second)["messages"] == []
    ch.archive_chat(1, second, expected_revision=0)
    assert append_assistant_turn(1, "archived target", chat_id=second) == first
    with pytest.raises(ValueError):
        append_assistant_turn(1, "   ")


def test_generative_run_route_saves_llm_output_to_chat(tmp_path, monkeypatch):
    from fastapi import APIRouter, FastAPI
    from fastapi.testclient import TestClient

    import distr.core.planning.conversation as conv
    import distr.core.planning.iface_shots as shots
    from distr.gui.web.routes.development import planning as planning_routes

    monkeypatch.setattr(shots, "_workspace_dirs", lambda wid: (str(tmp_path), ""))
    saved = []
    monkeypatch.setattr(conv, "append_assistant_turn", lambda wid, text, chat_id=None: saved.append((wid, text, chat_id)) or 7)
    monkeypatch.setattr(gm, "run_generative_node", lambda *a, **k: ({"dry_run": True, "kind": "llm"} if k["dry_run"] else {"ok": True, "kind": "llm", "text": "ANSWER"}) if k["model_id"].endswith("flash")
                        else {"ok": True, "kind": "video", "screen_key": k["screen_key"]})
    app = FastAPI()
    router = APIRouter()
    planning_routes.register_routes(router, templates=None)
    app.include_router(router, prefix="/api")
    api = TestClient(app)
    base = "/api/workflows/studio/plan-workspaces/3/generative-run"
    res = api.post(base, json={"screen_key": "gen-9-n4", "model_id": "kie:deepseek-v4-1-flash", "prompt": "q", "chat_id": 5, "board_title": "Intro", "node_title": "LLM 4"}).json()
    assert res["chat_saved"] is True and res["chat_id"] == 7
    assert saved == [(3, "Intro › LLM 4\n\nANSWER", 5)]
    vid = api.post(base, json={"screen_key": "gen-9-n3", "model_id": "kie:veo-3-1:veo3_fast", "prompt": "q"}).json()
    assert "chat_saved" not in vid and len(saved) == 1
    dry = api.post(base, json={"screen_key": "gen-9-n4", "model_id": "kie:deepseek-v4-1-flash", "prompt": "q", "dry_run": True})
    assert len(saved) == 1
