"""
NVIDIA NIM LLM Service for Pipecat

Hosted models via build.nvidia.com — OpenAI-compatible API.
"""

import logging

from ..openai_compat import OpenAICompatibleLLMService

logger = logging.getLogger(__name__)

try:
    from openai import AsyncOpenAI
    OPENAI_AVAILABLE = True
except ImportError:
    AsyncOpenAI = None
    OPENAI_AVAILABLE = False
    logger.warning("OpenAI library not available - NVIDIA service requires it")

NVIDIA_BASE_URL = "https://integrate.api.nvidia.com/v1"


class NvidiaLLMService(OpenAICompatibleLLMService):
    """NVIDIA NIM LLM service using Pipecat (OpenAI-compatible API)."""

    SERVICE_NAME = "NvidiaLLMService"
    DEFAULT_MODEL = "meta/llama-3.3-70b-instruct"

    def __init__(self, api_key: str, model_name: str = None, **kwargs):
        if not OPENAI_AVAILABLE:
            raise ImportError("openai library is required for NvidiaLLMService")

        from distr.core.turn_runtime.http_pool import build_sdk_client_with_pool

        self.client = build_sdk_client_with_pool(
            AsyncOpenAI,
            provider="nvidia",
            api_key=api_key,
            base_url=NVIDIA_BASE_URL,
        )
        super().__init__(api_key=api_key, model_name=model_name or self.DEFAULT_MODEL, **kwargs)

    def _get_provider_name(self) -> str:
        return "NVIDIA"
