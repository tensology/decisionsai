import inspect

from distr.core.agent.constants import DEFAULT_MODELS, DEFAULT_OLLAMA_MODELS_BY_TYPE
from distr.core.services.model_recommendations import refresh_recommendations
from distr.core.system_resources import recommend_ollama_defaults


def test_ollama_defaults_use_qwen4_for_chat_and_coding():
    defaults = recommend_ollama_defaults(64)

    assert defaults["conversational"] == "qwen4"
    assert defaults["coding"] == "qwen4"
    assert DEFAULT_MODELS["ollama"] == "qwen4"
    assert DEFAULT_OLLAMA_MODELS_BY_TYPE["conversational"] == "qwen4"
    assert DEFAULT_OLLAMA_MODELS_BY_TYPE["coding"] == "qwen4"


def test_model_recommendation_refresh_uses_chat_capable_qwen4_default():
    default_model = inspect.signature(refresh_recommendations).parameters["model"].default

    assert default_model == "qwen4"
