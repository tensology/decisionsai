"""
OpenRouter LLM Service for Pipecat

OpenRouter provides access to multiple LLM providers through a unified API.
Uses OpenAI-compatible API format.
"""

import logging
import os

from ..openai_compat import OpenAICompatibleLLMService

logger = logging.getLogger(__name__)

try:
    from openai import AsyncOpenAI
    OPENAI_AVAILABLE = True
except ImportError:
    AsyncOpenAI = None
    OPENAI_AVAILABLE = False
    logger.warning("OpenAI library not available - OpenRouter service requires it")


class OpenRouterLLMService(OpenAICompatibleLLMService):
    """OpenRouter-based LLM service using Pipecat (OpenAI-compatible API)"""

    SERVICE_NAME = "OpenRouterLLMService"
    DEFAULT_MODEL = "deepseek/deepseek-v4.1-flash-1214"

    def __init__(self, api_key: str, model_name: str = None, **kwargs):
        if not OPENAI_AVAILABLE:
            raise ImportError("openai library is required for OpenRouterLLMService")

        from distr.core.trial_proxy import resolve_openrouter_endpoint
        from distr.core.turn_runtime.http_pool import build_sdk_client_with_pool

        resolved_base_url, resolved_key = resolve_openrouter_endpoint(api_key)
        self.client = build_sdk_client_with_pool(
            AsyncOpenAI,
            provider="openrouter",
            api_key=resolved_key,
            base_url=resolved_base_url,
        )
        super().__init__(api_key=resolved_key, model_name=model_name or self.DEFAULT_MODEL, **kwargs)

    def _get_provider_name(self) -> str:
        return "OpenRouter"

    @staticmethod
    def _openrouter_max_tokens() -> int:
        raw = str(os.environ.get("DECISIONSAI_OPENROUTER_MAX_TOKENS") or "").strip()
        if raw:
            try:
                parsed = int(raw)
                if parsed > 0:
                    return parsed
            except ValueError:
                pass
        return 4096

    @staticmethod
    def _route_supports_explicit_cache_control(model_name: str | None) -> bool:
        m = str(model_name or "").strip().lower()
        if str(os.environ.get("DECISIONSAI_OPENROUTER_CACHE_CONTROL") or "").strip() in ("1", "true", "yes"):
            return True
        return m.startswith(("anthropic/", "google/gemini"))

    def _prepare_api_messages(self):
        messages = super()._prepare_api_messages()
        if not messages or not self._route_supports_explicit_cache_control(getattr(self, "_model_name", "")):
            return messages
        first = messages[0]
        if isinstance(first, dict) and first.get("role") == "system":
            static_prefix = str(first.get("static_prefix") or "").strip()
            dynamic_suffix = str(first.get("dynamic_suffix") or "").strip()
            if static_prefix and len(static_prefix) >= 1024:
                blocks = [
                    {
                        "type": "text",
                        "text": static_prefix,
                        "cache_control": {"type": "ephemeral"},
                    }
                ]
                if dynamic_suffix:
                    blocks.append({"type": "text", "text": dynamic_suffix})
                patched = list(messages)
                patched[0] = {"role": "system", "content": blocks}
                return patched
        return messages

    def _chat_completion_compatibility_kwargs(self, tools_list) -> dict:
        from distr.core.agent.services.llm.voice_turn_policy import is_voice_reasoning_disabled

        extra_body: dict = {"usage": {"include": True}}
        is_voice_turn = bool(getattr(self, "_speaker_enabled", False)) and not bool(
            getattr(self, "_is_telegram_request", False)
        )
        if is_voice_turn and is_voice_reasoning_disabled():
            extra_body["reasoning"] = {"enabled": False}
        return {
            "max_tokens": self._openrouter_max_tokens(),
            "extra_body": extra_body,
        }
