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

        self.client = AsyncOpenAI(
            api_key=api_key,
            base_url="https://openrouter.ai/api/v1"
        )
        super().__init__(api_key=api_key, model_name=model_name or self.DEFAULT_MODEL, **kwargs)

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

    def _chat_completion_compatibility_kwargs(self, tools_list) -> dict:
        return {"max_tokens": self._openrouter_max_tokens()}
