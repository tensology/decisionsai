"""Tests for the fast-onboarding stack: Tensology trial proxy, Avatar Pack Hub, Tier 0 diet, and instant profile."""

from __future__ import annotations

import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import runpy
import threading
import zipfile

import httpx
import pytest

from distr.core.install_profile import InstallProfile
from distr.core.install_requirements import CAPABILITY_PACKS, pack_requirements, selected_requirements
from distr.core.packaged_avatars import (
    BUILTIN_CORE_AVATAR,
    download_avatar_pack,
    list_avatar_packs,
    remove_avatar_pack,
)
from distr.core.trial_proxy import (
    DEFAULT_TRIAL_LLM_MODEL,
    TrialExpiredError,
    clear_trial_session,
    is_trial_token,
    load_trial_session,
    resolve_fishaudio_endpoints,
    resolve_openrouter_endpoint,
    resolve_stt_endpoint,
    start_or_resume_trial,
)

REQUIREMENTS = Path(__file__).resolve().parents[2] / "requirements.txt"
WIZARD = REQUIREMENTS.parent / "bin" / "first_run.py"


def test_trial_proxy_starts_persists_routes_and_expires(tmp_path: Path):
    state_file = tmp_path / "trial_state.json"
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req.url.path)
        body = json.loads(req.content.decode("utf-8"))
        assert len(body["install_id"]) == 32
        return httpx.Response(
            200,
            json={
                "token": "dtr_signed_token_abc123",
                "duration_seconds": 300,
                "llm_model": "deepseek/deepseek-v4.1-flash-1214",
                "tts_provider": "fishaudio",
                "tts_model": "s2.1-pro-free",
                "tts_voice": "laura",
                "stt_enabled": True,
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    session = start_or_resume_trial(
        base_url="https://decisions.tensology.com/api/trial",
        state_path=state_file,
        http_client=client,
        now=1000.0,
    )
    assert calls == ["/api/trial/start"]
    assert is_trial_token(session.token)
    assert session.remaining_seconds(now=1060.0) == 240
    assert session.llm_model == DEFAULT_TRIAL_LLM_MODEL

    # Resuming before expiry does not call the server again
    resumed = start_or_resume_trial(
        base_url="https://decisions.tensology.com/api/trial",
        state_path=state_file,
        http_client=client,
        now=1100.0,
    )
    assert resumed.token == session.token
    assert len(calls) == 1

    # Trial tokens route to Tensology proxy; personal keys stay on direct vendor URLs
    or_url, or_key = resolve_openrouter_endpoint(session.token, state_path=state_file, now=1100.0)
    assert or_url == "https://decisions.tensology.com/api/trial/v1"
    assert or_key == session.token

    direct_url, _ = resolve_openrouter_endpoint("sk-or-v1-personal", state_path=state_file, now=1100.0)
    assert direct_url == "https://openrouter.ai/api/v1"

    fish_http, fish_ws, fish_key = resolve_fishaudio_endpoints(session.token, state_path=state_file, now=1100.0)
    assert fish_http == "https://decisions.tensology.com/api/trial/fish"
    assert fish_ws == "wss://decisions.tensology.com/api/trial/fish/v1/tts/live"
    assert fish_key == session.token

    # Expired trial fails closed with clear user-facing error
    with pytest.raises(TrialExpiredError, match="5-minute free DecisionsAI trial has ended"):
        resolve_openrouter_endpoint(session.token, state_path=state_file, now=1305.0)
    with pytest.raises(TrialExpiredError, match="5-minute free DecisionsAI trial has ended"):
        start_or_resume_trial(state_path=state_file, http_client=client, now=1305.0)

    loaded = load_trial_session(state_file)
    assert loaded is not None and loaded.install_id == session.install_id


def test_tier0_diet_defers_heavy_optional_packs():
    tier0 = selected_requirements(REQUIREMENTS, stt="", tts="fishaudio")
    tier0_lower = [line.lower() for line in tier0]
    for deferred in (
        "scipy",
        "scikit-learn",
        "resampy",
        "pyaudiodsptools",
        "langchain_community",
        "google-api-core",
        "googleapis-common-protos",
        "grpcio-status",
        "caldav",
        "icalendar",
        "tree_sitter",
    ):
        assert not any(line.startswith(deferred) for line in tier0_lower), f"{deferred} should not be in Tier 0"

    # Packs remain cleanly installable on demand
    for pack_name in ("audio-dsp-heavy", "google-workspace", "calendar-sync", "code-graph", "langchain-legacy"):
        assert pack_name in CAPABILITY_PACKS
        assert len(pack_requirements(REQUIREMENTS, pack_name)) >= 1


def test_instant_trial_profile_maps_openrouter_and_fishaudio_without_leaking_token(monkeypatch, tmp_path: Path):
    wizard = runpy.run_path(str(WIZARD))["run"].__globals__
    from distr.core import trial_proxy, utils

    fake_session = trial_proxy.TrialSession(
        install_id="a" * 32,
        token="dtr_secret_trial_token_xyz",
        started_at=1000.0,
        expires_at=1300.0,
        llm_model="deepseek/deepseek-v4.1-flash-1214",
        tts_provider="fishaudio",
        tts_model="s2.1-pro-free",
        tts_voice="laura",
        stt_enabled=True,
    )
    monkeypatch.setattr(trial_proxy, "start_or_resume_trial", lambda **_: fake_session)

    marker = tmp_path / "profile.json"
    saved = []
    installed = []
    wizard.update(
        MARKER=marker,
        ROOT=REQUIREMENTS.parent,
        install_packages=installed.append,
        requirements_missing=lambda _: False,
    )
    monkeypatch.setattr(utils, "save_settings_to_db", saved.append)
    wizard["run"](instant_trial=True)

    assert len(saved) == 1
    cfg = saved[0]
    assert cfg["trial_mode"] is True
    assert cfg["conversational_llm_provider"] == "openrouter"
    assert cfg["conversational_llm_model"] == "deepseek/deepseek-v4.1-flash-1214"
    assert cfg["voice_provider"] == "fishaudio"
    assert cfg["tts_voice"] == "laura"
    assert cfg["openrouter_key"] == fake_session.token
    assert cfg["fishaudio_key"] == fake_session.token
    assert fake_session.token not in marker.read_text(encoding="utf-8")


def _make_valid_skin_zip(zip_path: Path, slug: str) -> str:
    skin_json = {
        "name": slug.title(),
        "type": "avatar",
        "events": {
            "idle": {"animation": "idle.webp", "playback": "loop"},
        },
        "rendering": {
            "shape": "square",
            "border": False,
            "shadow": False,
            "glow_on_hold": False,
            "image_scale": 1.0,
            "image_offset_x": 0,
            "image_offset_y": 0,
        },
    }
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("skin.json", json.dumps(skin_json))
        zf.writestr("idle.webp", b"RIFF0000WEBP")
    return hashlib.sha256(zip_path.read_bytes()).hexdigest()


def test_avatar_pack_hub_downloads_verifies_and_removes_packs(tmp_path: Path):
    serve_dir = tmp_path / "hub"
    serve_dir.mkdir()
    avatars_dir = tmp_path / "avatars"
    avatars_dir.mkdir()

    hayley_zip = serve_dir / "hayley.zip"
    sha = _make_valid_skin_zip(hayley_zip, "hayley")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/manifest.json":
                host, port = self.server.server_address
                payload = {
                    "hayley": {
                        "name": "Hayley",
                        "description": "Studio assistant avatar",
                        "url": f"http://{host}:{port}/hayley.zip",
                        "bytes": hayley_zip.stat().st_size,
                        "sha256": sha,
                    }
                }
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/hayley.zip":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(hayley_zip.read_bytes())
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, *_args):
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        manifest_url = f"http://127.0.0.1:{port}/manifest.json"
        packs_before = list_avatar_packs(avatars_dir=avatars_dir, manifest_url=manifest_url, allow_local=True)
        assert len(packs_before) == 1 and packs_before[0]["installed"] is False

        installed_path = download_avatar_pack("hayley", avatars_dir=avatars_dir, manifest_url=manifest_url, allow_local=True)
        assert (installed_path / "skin.json").is_file()

        packs_after = list_avatar_packs(avatars_dir=avatars_dir, manifest_url=manifest_url, allow_local=True)
        assert packs_after[0]["installed"] is True

        assert remove_avatar_pack("hayley", avatars_dir=avatars_dir) is True
        assert not (avatars_dir / "hayley").exists()

        with pytest.raises(ValueError, match="Oracle"):
            remove_avatar_pack(BUILTIN_CORE_AVATAR, avatars_dir=avatars_dir)
    finally:
        server.shutdown()
        server.server_close()


def test_trial_stt_endpoint_and_clear_session(tmp_path: Path):
    state_file = tmp_path / "trial_state.json"

    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"token": "dtr_stt_token_123", "duration_seconds": 300})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    session = start_or_resume_trial(state_path=state_file, http_client=client, now=2000.0)
    stt_url, stt_key = resolve_stt_endpoint(session.token, state_path=state_file, now=2050.0)
    assert stt_url == "https://decisions.tensology.com/api/trial/v1"
    assert stt_key == session.token

    direct_stt, _ = resolve_stt_endpoint("sk-personal-openai", state_path=state_file, now=2050.0)
    assert direct_stt == "https://api.openai.com/v1"

    clear_trial_session(state_file)
    assert load_trial_session(state_file) is None


def test_pack_avatars_script_builds_verified_hub_manifest(tmp_path: Path):
    from scripts.pack_avatars import build_avatar_hub_dist

    avatars_src = tmp_path / "avatars_src"
    oracle_dir = avatars_src / "oracle"
    oracle_dir.mkdir(parents=True)
    (oracle_dir / "skin.json").write_text('{"name":"Oracle","type":"oracle","rendering":{"shape":"circle","border":false,"shadow":false,"glow_on_hold":false},"events":{"idle":{"animation":"0.webm","playback":"loop"}}}', encoding="utf-8")

    rusty_dir = avatars_src / "rusty"
    rusty_dir.mkdir(parents=True)
    (rusty_dir / "skin.json").write_text('{"name":"Rusty","type":"avatar","rendering":{"shape":"square","border":false,"shadow":false,"glow_on_hold":false},"events":{"idle":{"animation":"idle.webp","playback":"loop"}}}', encoding="utf-8")
    (rusty_dir / "idle.webp").write_bytes(b"RIFF0000WEBP")

    out_dir = tmp_path / "dist"
    manifest = build_avatar_hub_dist(avatars_dir=avatars_src, out_dir=out_dir)
    assert "oracle" not in manifest
    assert "rusty" in manifest
    assert (out_dir / "rusty.zip").is_file()
    assert (out_dir / "rusty.webp").is_file()
    assert len(manifest["rusty"]["sha256"]) == 64


def test_tensology_trial_proxy_router_mints_and_verifies_tokens(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import importlib.util

    monkeypatch.setenv("TRIAL_JWT_SECRET", "unit-test-secret-32-bytes-minimum")
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test")
    spec = importlib.util.spec_from_file_location(
        "tensology_trial_proxy_router",
        REQUIREMENTS.parent / "docs" / "tensology_trial_proxy_router.py",
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    app = FastAPI()
    app.include_router(mod.trial_router, prefix="/api/trial")
    client = TestClient(app)

    resp = client.post("/api/trial/start", json={"install_id": "1234567890abcdef1234567890abcdef"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["token"].startswith("dtr_")
    assert data["llm_model"] == DEFAULT_TRIAL_LLM_MODEL
    assert data["stt_enabled"] is True

    # Invalid token rejected on chat completions
    bad = client.post(
        "/api/trial/v1/chat/completions",
        headers={"Authorization": "Bearer dtr_fake.bad"},
        json={"messages": [{"role": "user", "content": "hi"}]},
    )
    assert bad.status_code == 401


def test_locale_aware_local_stt_recommendation():
    wizard = runpy.run_path(str(WIZARD))["run"].__globals__
    rec = wizard["_recommended_local_stt"]
    assert rec("en") == "whisper"
    assert rec("en_ZA") == "whisper"
    assert rec("en-US") == "whisper"
    assert rec("es") == "whisper:small"
    assert rec("fr_FR") == "whisper:small"
    assert rec("ar") == "whisper:small"
    assert rec("zh") == "whisper:small"
    assert rec("ja") == "whisper:small"


def test_i18n_onboarding_and_multilingual_edge_cases(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import importlib.util

    from distr.core.agent.language_detect import detect_turn_language
    from distr.core.agent.services.tts import fishaudio_client
    from distr.core.agent.services.tts.coqui import _resolve_xtts_language
    from distr.core.agent.services.tts.sentence_split import spoken_word_count

    # 1. InstallProfile seeds ui_language for supported locales and ignores unsupported ones
    from distr.core.db import Settings as SettingsModel

    assert hasattr(SettingsModel, "trial_mode")
    assert "'trial_mode': False" in (REQUIREMENTS.parent / "distr" / "core" / "settings.py").read_text(encoding="utf-8")
    assert InstallProfile("openrouter", "m", ui_language="ar").settings({})["ui_language"] == "ar"
    assert "ui_language" not in InstallProfile("openrouter", "m", ui_language="xx").settings({})

    # 2. Kanji-only Japanese uses fallback/stt_hint tie-breaker instead of defaulting to Chinese
    lang_ja, _ = detect_turn_language("設定画面", fallback="ja")
    assert lang_ja == "ja"
    lang_zh, _ = detect_turn_language("设置界面", fallback="zh")
    assert lang_zh == "zh"

    # 3. CJK spoken_word_count counts Han/Kana units instead of treating whole sentence as 1 word
    assert spoken_word_count("今日はとても良い天気ですね") == 13
    assert spoken_word_count("Hello world") == 2

    # 4. Coqui XTTS language mapping
    assert _resolve_xtts_language("zh") == "zh-cn"
    assert _resolve_xtts_language("es") == "es"
    assert _resolve_xtts_language("ar") == "ar"

    # 5. Fish Audio list_voices queries active UI language bucket before English
    seen_params = []

    def fake_list_models(_key, params):
        seen_params.append(params)
        if params.get("language") == "es":
            return [{"id": "es-voice-1", "name": "Sofia", "languages": ["es"]}]
        return []

    monkeypatch.setattr(fishaudio_client, "_list_models", fake_list_models)
    voices = fishaudio_client.list_voices("fake-key", language="es")
    assert any(p.get("language") == "es" for p in seen_params)
    assert any(v["id"] == "es-voice-1" for v in voices)

    # 6. Tensology trial proxy router selects per-language Fish Audio voice
    monkeypatch.setenv("TRIAL_JWT_SECRET", "unit-test-secret-32-bytes-minimum")
    monkeypatch.setenv("TRIAL_FISHAUDIO_VOICES_JSON", json.dumps({"ja": "jp-voice-id-123"}))
    spec = importlib.util.spec_from_file_location(
        "tensology_trial_proxy_router_i18n",
        REQUIREMENTS.parent / "docs" / "tensology_trial_proxy_router.py",
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    app = FastAPI()
    app.include_router(mod.trial_router, prefix="/api/trial")
    client = TestClient(app)
    resp = client.post(
        "/api/trial/start",
        json={"install_id": "abcdef1234567890abcdef1234567890", "lang": "ja"},
    )
    assert resp.status_code == 200
    assert resp.json()["tts_voice"] == "jp-voice-id-123"

