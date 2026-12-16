"""Verify DeepSeek V4.1 Flash 1214 is the default and recommended OpenRouter model."""

from distr.core.agent.constants import DEFAULT_MODELS
from distr.core.agent.services.llm.providers.openrouter import OpenRouterLLMService
from distr.core.mempalace.selfimprove import config as selfimprove_config
from distr.core.mempalace.selfimprove import llm as selfimprove_llm
from distr.core.project_cli_backends.models_catalog import recommend_cli_model
from distr.core.services.model_recommendations import load_recommendations
from distr.gui.utils.get_openrouter_models import (
    RECOMMENDED_OPENROUTER_MODEL,
    _parse_openrouter_model,
    _sort_openrouter_models,
)

EXPECTED_MODEL = "deepseek/deepseek-v4.1-flash-1214"


def test_openrouter_default_constants():
    assert RECOMMENDED_OPENROUTER_MODEL == EXPECTED_MODEL
    assert DEFAULT_MODELS["openrouter"] == EXPECTED_MODEL
    assert OpenRouterLLMService.DEFAULT_MODEL == EXPECTED_MODEL
    assert selfimprove_config.DEFAULT_REVIEW_MODEL == EXPECTED_MODEL
    assert selfimprove_llm.DEFAULT_MODELS[0] == EXPECTED_MODEL


def test_openrouter_parser_and_sorter_prioritize_recommended_model():
    raw_models = [
        {
            "id": "anthropic/claude-sonnet-4",
            "name": "Anthropic: Claude Sonnet 4",
            "context_length": 200000,
            "pricing": {"prompt": "0.000003", "completion": "0.000015"},
            "supported_parameters": ["tools"],
        },
        {
            "id": "some/free-model:free",
            "name": "Some Free Model",
            "context_length": 128000,
            "pricing": {"prompt": "0", "completion": "0"},
            "supported_parameters": ["tools"],
        },
        {
            "id": EXPECTED_MODEL,
            "name": "DeepSeek: DeepSeek V4.1 Flash 1214",
            "context_length": 1048576,
            "pricing": {"prompt": "0.0000003", "completion": "0.0000012"},
            "supported_parameters": ["tools", "reasoning"],
        },
    ]

    parsed = [m for m in (_parse_openrouter_model(r) for r in raw_models) if m]
    _sort_openrouter_models(parsed)

    assert parsed[0]["id"] == EXPECTED_MODEL
    assert parsed[0]["recommended"] is True
    assert "(Recommended)" in parsed[0]["name"]


def test_openrouter_recommendations_and_paid_cli_scoring():
    data = load_recommendations("openrouter")
    cats = data["providers"]["openrouter"]["categories"]
    for cat in ("tool_calling", "coding", "vision"):
        assert cats[cat]["paid"]["model_id"] == EXPECTED_MODEL

    paid_selection = recommend_cli_model(
        [
            {"id": "openai/gpt-4o", "name": "GPT-4o", "provider": "openrouter", "free": False, "scope": "available"},
            {"id": EXPECTED_MODEL, "name": "DeepSeek V4.1 Flash 1214", "provider": "openrouter", "free": False, "scope": "available"},
        ],
        prefer_free=False,
        prefer_local=False,
        complexity="medium",
    )
    assert paid_selection["id"] == EXPECTED_MODEL
