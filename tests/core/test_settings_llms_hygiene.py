"""Regression tests for Settings -> LLMs provider/model isolation, Kie.ai media wiring, and live tool refresh."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from distr.core.agent.command_handler import _cmd_refresh_tool_settings
from distr.gui.web.routes.settings.llms import (
    _sanitize_provider_model_pair,
    register_routes,
)


def _make_client():
    app = FastAPI()
    router = APIRouter(prefix="/api")
    register_routes(router, templates=None)
    app.include_router(router)
    return TestClient(app)


def test_sanitize_provider_model_pair_blocks_cross_provider_and_disabled_leaks():
    assert _sanitize_provider_model_pair("ollama", "gpt-5.6-sol") == ("ollama", "")
    assert _sanitize_provider_model_pair("ollama", "anthropic/claude-opus-5.5") == ("ollama", "")
    assert _sanitize_provider_model_pair("ollama", "qwen3-vl:2b") == ("ollama", "qwen3-vl:2b")
    assert _sanitize_provider_model_pair("", "seedance-2") == ("", "")
    assert _sanitize_provider_model_pair("", "anthropic/claude-opus-5.5") == ("", "")
    assert _sanitize_provider_model_pair("openrouter", "deepseek/deepseek-v4.1-flash-1214") == (
        "openrouter",
        "deepseek/deepseek-v4.1-flash-1214",
    )


def test_llms_routes_expose_kie_media_models_and_honest_empty_reason():
    client = _make_client()
    fake_settings = {
        "kie_enabled": True,
        "kie_key": "kie-test-key",
        "pixazo_enabled": True,
        "pixazo_key": "px-test-key",
        "nvidia_enabled": True,
        "nvidia_key": "nv-test-key",
        "video_llm_provider": "",
        "video_llm_model": "seedance-2",
        "computer_use_provider": "",
        "computer_use_model": "anthropic/claude-opus-5.5",
        "vision_llm_provider": "ollama",
        "vision_llm_model": "gpt-5.6-sol",
    }

    with patch("distr.core.settings.load_settings_from_db", return_value=fake_settings):
        # 1. GET /api/llms never forces video_provider="ollama" or leaks disabled/cloud-under-ollama models
        res = client.get("/api/llms")
        assert res.status_code == 200
        body = res.json()
        assert body["video_provider"] == ""
        assert body["video_model"] == ""
        assert body["computer_use_provider"] == ""
        assert body["computer_use_model"] == ""
        assert body["vision_provider"] == "ollama"
        assert body["vision_model"] == ""

        # 2. Kie.ai appears in available-media-providers
        media_res = client.get("/api/llms/available-media-providers")
        assert media_res.status_code == 200
        ids = [p["id"] for p in media_res.json()["providers"]]
        assert "kie" in ids and "pixazo" in ids

        # 3. Kie.ai dynamically fetches video & image models from /api/v1/models
        fake_kie_raw = [
            {"model": "kling/v2-1-pro", "provider": "Kling", "taskType": ["Text to Video"]},
            {"model": "veo-3-1", "provider": "Google", "taskType": ["Text to Video"]},
            {"model": "google/imagen4", "provider": "Google", "taskType": ["Text to Image"]},
            {"model": "gpt-image-2-text-to-image", "provider": "OpenAI", "taskType": ["Text to Image"]},
        ]
        with patch("distr.gui.utils.get_kie_models._fetch_kie_raw_models", return_value=fake_kie_raw):
            with patch(
                "distr.core.services.model_catalog_cache.get_or_fetch_model_catalog",
                side_effect=lambda key, fetcher, **kw: fetcher(),
            ):
                vid_res = client.get("/api/llms/models?type=video&provider=kie")
                assert vid_res.status_code == 200
                vid_ids = [m["id"] for m in vid_res.json()["models"]]
                assert "kling/v2-1-pro" in vid_ids and "veo-3-1" in vid_ids

                img_res = client.get("/api/llms/models?type=image&provider=kie")
                assert img_res.status_code == 200
                img_ids = [m["id"] for m in img_res.json()["models"]]
                assert "google/imagen4" in img_ids and "gpt-image-2-text-to-image" in img_ids

        # 4. Configured provider with 0 image models returns empty_reason=no_matching_models (not missing_key)
        with patch(
            "distr.core.services.model_catalog_cache.get_or_fetch_model_catalog",
            return_value=[{"id": "meta/llama-3.3-70b-instruct", "name": "Llama 3.3", "output_modalities": ["text"]}],
        ):
            nv_img = client.get("/api/llms/models?type=image&provider=nvidia")
            assert nv_img.status_code == 200
            nv_body = nv_img.json()
            assert nv_body["models"] == []
            assert nv_body["empty_reason"] == "no_matching_models"

    # 5. Kie.ai is hidden when disabled or missing a key (never shown or auto-selected without key)
    with patch("distr.core.settings.load_settings_from_db", return_value={"kie_enabled": True, "kie_key": ""}):
        media_no_key = client.get("/api/llms/available-media-providers")
        assert media_no_key.status_code == 200
        assert all(p["id"] != "kie" for p in media_no_key.json()["providers"])


def test_refresh_tool_settings_updates_live_session_without_hijacking_agent_model():
    session = SimpleNamespace(
        settings={"vision_llm_provider": "ollama", "vision_llm_model": "old"},
        llm_service=SimpleNamespace(settings={"vision_llm_provider": "ollama", "vision_llm_model": "old"}, _model_name="custom-agent-model"),
        logger=SimpleNamespace(info=lambda *a, **k: None),
    )
    with patch(
        "distr.core.settings.load_settings_from_db",
        return_value={"vision_llm_provider": "openrouter", "vision_llm_model": "google/gemini-3.8-flash"},
    ):
        _cmd_refresh_tool_settings(session, {})

    assert session.settings["vision_llm_provider"] == "openrouter"
    assert session.settings["vision_llm_model"] == "google/gemini-3.8-flash"
    assert session.llm_service.settings["vision_llm_model"] == "google/gemini-3.8-flash"
    assert session.llm_service._model_name == "custom-agent-model"


def test_cross_provider_pricing_and_benchmark_glossary(tmp_path):
    import json
    from distr.core.services import llm_benchmark_service as lbs

    # Seed two cached vendor catalogs with a deliberate price discrepancy (OpenRouter vs Kilo)
    (tmp_path / "openrouter.json").write_text(json.dumps({
        "models": [{"id": "deepseek/deepseek-v4.1-flash", "pricing": {"prompt": 0.00000028, "completion": 0.00000042}}]
    }), encoding="utf-8")
    (tmp_path / "kilocode.json").write_text(json.dumps({
        "models": [{"id": "deepseek/deepseek-v4.1-flash", "pricing": {"prompt": 0.00000040, "completion": 0.00000060}}]
    }), encoding="utf-8")
    (tmp_path / "ollama.json").write_text(json.dumps({
        "models": [{"id": "deepseek-v4.1-flash:cloud"}]
    }), encoding="utf-8")

    with patch("distr.core.services.model_catalog_cache.MODEL_CATALOG_CACHE_DIR", str(tmp_path)):
        quotes = lbs.build_cross_provider_pricing("deepseek/deepseek-v4.1-flash")

    by_prov = {q["provider"]: q for q in quotes}
    assert "openrouter" in by_prov and "kilocode" in by_prov
    assert by_prov["openrouter"]["delta_label"] == "Cheapest paid"
    assert by_prov["kilocode"]["markup_pct"] > 30.0
    assert "performance_score" in lbs.METRIC_GLOSSARY
    assert "completion_percent" in lbs.METRIC_GLOSSARY


def test_all_provider_fetchers_emit_modality_and_pricing_metadata():
    from unittest.mock import MagicMock
    from distr.gui.utils import get_ollama_models as gom

    def _mock_resp(payload):
        m = MagicMock()
        m.status_code = 200
        m.json.return_value = payload
        return m

    # OpenAI: includes gpt-image-2 for image gen AND marks gpt-6.2-sol as vision-capable
    with patch("requests.get", return_value=_mock_resp({"data": [{"id": "gpt-6.2-sol"}, {"id": "gpt-image-2"}]})):
        oa = {m["id"]: m for m in gom.get_openai_models("sk-test")}
    assert "image" in oa["gpt-6.2-sol"]["input_modalities"]
    assert "image" in oa["gpt-image-2"]["output_modalities"]

    # Anthropic: marks Claude 5 as vision-capable and sorts first
    with patch("requests.get", return_value=_mock_resp({"data": [{"id": "claude-sonnet-5-5"}, {"id": "claude-haiku-4-5"}]})):
        an = gom.get_anthropic_models("ant-test")
    assert an[0]["id"] == "claude-sonnet-5-5"
    assert "image" in an[0]["input_modalities"]

    # Groq & NVIDIA: tag vision models accurately
    with patch("requests.get", return_value=_mock_resp({"data": [{"id": "meta-llama/llama-4-maverick-17b"}, {"id": "llama-3.3-70b-versatile"}]})):
        gr = {m["id"]: m for m in gom.get_groq_models("gsk-test")}
    assert "image" in gr["meta-llama/llama-4-maverick-17b"]["input_modalities"]
    assert "image" not in gr["llama-3.3-70b-versatile"]["input_modalities"]

    with patch("requests.get", return_value=_mock_resp({"data": [{"id": "nvidia/neva-22b"}, {"id": "meta/llama-3.3-70b-instruct"}]})):
        nv = {m["id"]: m for m in gom.get_nvidia_models("nv-test")}
    assert "image" in nv["nvidia/neva-22b"]["input_modalities"]
    assert "image" not in nv["meta/llama-3.3-70b-instruct"]["input_modalities"]

    # Kilo: preserves pricing dict for cross-provider cost comparison
    with patch("requests.get", return_value=_mock_resp({"data": [{"id": "deepseek/deepseek-v4.1-flash", "pricing": {"prompt": "0.0000004", "completion": "0.0000006"}, "supported_parameters": ["tools"], "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]}}]})):
        ki = gom.get_kilo_models("kilo-test")
    assert ki[0]["pricing"]["prompt"] == "0.0000004"

    # Gemini: marks vision-capable
    with patch("requests.get", return_value=_mock_resp({"data": [{"id": "models/gemini-3.8-flash"}]})):
        ge = gom.get_gemini_models("gem-test")
    assert "image" in ge[0]["input_modalities"]


def test_benchmark_multi_metric_merge_and_use_cases():
    """Verify 7-col AA parsing, Onyx benchmark surfacing, blended price auto-compute, and 8 use cases."""
    from distr.core.services import llm_benchmark_service as lbs

    merged = lbs._merge_rows({
        "onyx": [
            lbs._source_metric(
                source_id="onyx",
                source_label="Onyx",
                source_url=lbs.ONYX_URL,
                detail_url=lbs.ONYX_URL,
                model_name="Claude Sonnet 5",
                provider="Anthropic",
                rank=1,
                performance_raw=95.0,
                value_raw=20.0,
                metrics={
                    "input_price_per_1m": 3.0,
                    "output_price_per_1m": 15.0,
                    "SWE-bench Verified": 76.4,
                    "Chatbot Arena": 1410.0,
                    "GPQA Diamond": 78.2,
                    "LiveCodeBench": 68.0,
                    "context_window": 200000,
                    "context_window_label": "200K",
                },
            )
        ],
        "artificial_analysis": [
            lbs._source_metric(
                source_id="artificial_analysis",
                source_label="Artificial Analysis",
                source_url=lbs.ARTIFICIAL_ANALYSIS_URL,
                detail_url=lbs.ARTIFICIAL_ANALYSIS_URL,
                model_name="Claude Sonnet 5",
                provider="Anthropic",
                rank=1,
                performance_raw=64.0,
                value_raw=10.0,
                metrics={
                    "intelligence_index": 64.0,
                    "latency_first_chunk_s": 1.4,
                    "cost_per_task_usd": 4.2,
                    "time_per_task_min": 3.5,
                },
            )
        ],
    })
    assert len(merged) == 1
    m = merged[0]["metrics"]
    assert m["blended_price_per_1m"] == 6.0  # (3*3 + 15) / 4
    assert m["swe_bench_verified"] == 76.4
    assert m["chatbot_arena"] == 1410.0
    assert m["gpqa_diamond"] == 78.2
    assert m["latency_first_chunk_s"] == 1.4
    assert m["cost_per_attempt_usd"] == 4.2

    use_cases = lbs.build_use_case_recommendations(merged)
    ids = [u["id"] for u in use_cases]
    assert ids == ["conversational", "coding", "computer_use", "vision", "budget", "stt", "tts", "media"]
    assert any(p["label"] == "Parakeet v3 (Local ONNX)" for u in use_cases if u["id"] == "stt" for p in u["picks"])
    assert any(p["label"] == "Kokoro (Local Neural TTS)" for u in use_cases if u["id"] == "tts" for p in u["picks"])



