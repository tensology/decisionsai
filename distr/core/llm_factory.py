"""
llm_factory - Single source of truth for multi-provider LLM streaming.

Eliminates duplicate streaming code across chat.py, web routes, etc.
"""

import logging
import base64
import re
from typing import Dict, Any, Generator, List, Optional, Tuple

from distr.core.llm_errors import LLMModelError

logger = logging.getLogger(__name__)

# Per-request ceiling for a streamed reply. A hung cloud provider must not hold
# the reply (or an agent-to-agent turn waiting on it) for the SDK's 600s default.
# Ollama gets longer because a cold local model may still be loading.
STREAM_REQUEST_TIMEOUT_SECS = 110.0
OLLAMA_REQUEST_TIMEOUT_SECS = 600.0

_PROVIDER_NORMALIZE = {
    "ollama": "Ollama",
    "openai": "OpenAI",
    "anthropic": "Anthropic",
    "groq": "Groq",
    "openrouter": "OpenRouter",
    "kilocode": "KiloCode",
    "gemini": "Google Gemini",
    "google gemini": "Google Gemini",
    "nvidia": "NVIDIA",
}


def normalize_provider(provider: Optional[str]) -> str:
    """Canonical PascalCase provider name. Single source of truth."""
    if not provider or not str(provider).strip():
        return "Ollama"
    key = str(provider).strip().lower()
    return _PROVIDER_NORMALIZE.get(key, provider.strip())


def is_openai_model(model_name: str) -> bool:
    """Check if a model name belongs to OpenAI (gpt-*, o1*, o3*, o4*, o5*, chatgpt-*, astra*)."""
    if not model_name:
        return False
    m = model_name.lower()
    return m.startswith(('gpt-', 'o1', 'o3', 'o4', 'o5', 'chatgpt-', 'astra'))


def is_gemini_model(model_name: str) -> bool:
    """Check if a model name belongs to Google Gemini (gemini-*)."""
    if not model_name:
        return False
    return model_name.lower().startswith('gemini-')


def is_anthropic_model(model_name: str) -> bool:
    """Check if a model name belongs to Anthropic (claude-*)."""
    if not model_name:
        return False
    return model_name.lower().startswith('claude-')


def infer_provider_from_model(provider: str, model_name: str) -> str:
    """Correct provider when the model name clearly belongs to a different provider.

    E.g. provider='Ollama' + model='gpt-4o' → 'OpenAI'.
    Returns the (possibly corrected) canonical provider name.
    """
    if not model_name:
        return provider
    m = model_name.lower()
    _is_openai = is_openai_model(model_name)
    _is_anthropic = is_anthropic_model(model_name)
    _is_gemini = is_gemini_model(model_name)
    is_groq = m.startswith('llama-') and 'groq' in provider.lower()
    norm = normalize_provider(provider)
    if norm == 'Ollama':
        if _is_openai:
            return 'OpenAI'
        if _is_anthropic:
            return 'Anthropic'
        if _is_gemini:
            return 'Google Gemini'
    return norm


_TIER_LLM_PROVIDERS = {
    "ollama", "openai", "anthropic", "groq", "openrouter", "kilocode",
    "gemini", "google gemini", "nvidia",
}
COMPLEXITY_LEVELS = ("low", "medium", "high")


def complexity_route_to_llm(backend: Any, provider: Any, model: Any) -> Optional[Tuple[str, str]]:
    """Map one Complexity routing route (harness + provider + model) to a plain LLM call.

    Complexity routing routes are CLI harness routes (Pi, Cursor, Codex, ...). When a
    workflow step needs a direct LLM call we reuse the route's provider/model:
      1. model empty or "auto"                 -> not mappable (harness picks its own model)
      2. model_provider is a known LLM provider -> (that provider, model)
      3. harness id is itself an LLM provider   -> (harness, model)   e.g. ollama, kilocode
      4. model ends with ":cloud", or Pi with a bare "name:tag" -> Ollama
      5. Pi with an "org/model" id              -> OpenRouter
      otherwise (Cursor/Codex/Claude CLI own models) -> not mappable.
    """
    m = str(model or "").strip()
    if not m or m.lower() == "auto":
        return None
    prov = str(provider or "").strip().lower()
    be = str(backend or "").strip().lower()
    if prov in _TIER_LLM_PROVIDERS:
        return normalize_provider(prov), m
    if be in _TIER_LLM_PROVIDERS:
        return normalize_provider(be), m
    if m.lower().endswith(":cloud") or (be == "pi" and ":" in m and "/" not in m):
        return "Ollama", m
    if be == "pi" and "/" in m:
        return "OpenRouter", m
    return None


def resolve_complexity_llm_candidates(settings: Dict[str, Any], level: str = "medium") -> List[Tuple[str, str]]:
    """Return mappable (provider, model) pairs for a Complexity routing tier: primary, then fallback."""
    lvl = str(level or "medium").strip().lower()
    if lvl not in COMPLEXITY_LEVELS:
        lvl = "medium"
    out: List[Tuple[str, str]] = []
    for prefix in (f"project_cli_{lvl}", f"project_cli_{lvl}_fallback"):
        pair = complexity_route_to_llm(
            settings.get(f"{prefix}_backend"),
            "" if (prefix == f"project_cli_{lvl}" and settings.get(f"project_cli_{lvl}_auto")) else settings.get(f"{prefix}_model_provider"),
            "auto" if (prefix == f"project_cli_{lvl}" and settings.get(f"project_cli_{lvl}_auto")) else settings.get(f"{prefix}_model"),
        )
        if pair and pair not in out:
            out.append(pair)
    return out


def resolve_settings_keys(settings: Dict[str, Any]) -> Tuple[str, str]:
    """Determine (provider, model) from a settings dict with fallback chain.

    If an LLM override context is active with non-empty orchestrator settings,
    those take precedence over global settings.

    Fallback order:
      provider: Complexity routing Medium tier (then its fallback) -> coding_llm_provider -> conversational_llm_provider -> agent_provider -> llm_provider -> "Ollama"
      model:    Medium tier model                                 -> coding_llm_model   -> conversational_llm_model   -> agent_model   -> llm_model   -> ""
    """
    from distr.core.llm_override import get_llm_override

    # Check for board-level LLM override (orchestrator role)
    override = get_llm_override()
    if override and override.orchestrator_provider:
        return normalize_provider(override.orchestrator_provider), (override.orchestrator_model or "")

    # Workflow brain: Complexity routing Medium tier (primary, then fallback)
    tier_candidates = resolve_complexity_llm_candidates(settings, "medium")
    if tier_candidates:
        return tier_candidates[0]

    provider = (
        (settings.get("coding_llm_provider") or "").strip()
        or (settings.get("conversational_llm_provider") or "").strip()
        or (settings.get("agent_provider") or "").strip()
        or (settings.get("llm_provider") or "").strip()
        or "Ollama"
    )
    model = (
        (settings.get("coding_llm_model") or "").strip()
        or (settings.get("conversational_llm_model") or "").strip()
        or (settings.get("agent_model") or "").strip()
        or (settings.get("llm_model") or "").strip()
        or ""
    )
    return normalize_provider(provider), model


def resolve_llm_candidates(settings: Dict[str, Any]) -> List[Tuple[str, str]]:
    """Return provider/model pairs for retryable lightweight LLM calls.

    Matches WorkflowAgent resolution: Complexity routing Medium tier (+ fallback) when mappable, otherwise
    coding (Settings → Workflow → "Inherit from Coding"), conversational, then
    legacy agent keys, then a local Ollama fallback.
    """
    from distr.core.llm_override import get_llm_override

    candidates: List[Tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def add(provider: Any, model: Any) -> None:
        raw_provider = str(provider or "").strip()
        if not raw_provider:
            return
        raw_model = str(model or "").strip()
        normalized = normalize_provider(raw_provider).lower()
        key = (normalized, raw_model.lower())
        if key in seen:
            return
        seen.add(key)
        candidates.append((normalized, raw_model))

    override = get_llm_override()
    if override and override.orchestrator_provider:
        add(override.orchestrator_provider, override.orchestrator_model or "")

    for tier_provider, tier_model in resolve_complexity_llm_candidates(settings, "medium"):
        add(tier_provider, tier_model)

    coding_provider = (settings.get("coding_llm_provider") or "").strip()
    if coding_provider:
        add(coding_provider, settings.get("coding_llm_model") or "")

    conv_provider = (
        (settings.get("conversational_llm_provider") or "").strip()
        or (settings.get("agent_provider") or "").strip()
    )
    conv_model = (
        (settings.get("conversational_llm_model") or "").strip()
        or (settings.get("agent_model") or "").strip()
    )
    if conv_provider:
        add(conv_provider, conv_model)

    agent_provider = (settings.get("agent_provider") or "").strip()
    agent_model = (settings.get("agent_model") or "").strip()
    if agent_provider:
        add(agent_provider, agent_model)

    if settings.get("dev_workflow_guard") or str(settings.get("workflow_role") or "").strip().lower() == "development":
        from distr.core.workflow.spend_routing_guard import enforce_dev_workflow_model

        guarded: List[Tuple[str, str]] = []
        guarded_seen: set[tuple[str, str]] = set()
        raw_pool = list(candidates) or [
            (settings.get("llm_provider") or "", settings.get("ollama_model") or settings.get("llm_model") or "")
        ]
        for prov, mod in raw_pool:
            gp, gm = enforce_dev_workflow_model(prov, mod)
            gk = (gp.lower(), gm.lower())
            if gk not in guarded_seen:
                guarded_seen.add(gk)
                guarded.append((gp, gm))
        return guarded

    add("ollama", "llama3.2")
    return candidates


def resolve_computer_use_config(settings: Dict[str, Any]) -> Tuple[str, str]:
    """Resolve computer use provider/model. Returns ('', '') if not configured."""
    provider = (settings.get("computer_use_provider") or "").strip()
    model = (settings.get("computer_use_model") or "").strip()
    if provider:
        return normalize_provider(provider), model
    return "", ""


def create_stream(
    provider: str,
    model: str,
    messages: List[Dict[str, str]],
    settings: Dict[str, Any],
) -> Generator[str, None, None]:
    """Create a token-yielding generator for any supported LLM provider.

    DEPRECATED: No longer used by chat web routes (removed /stream endpoint).
    All web messages now go through the agent pipeline via send-to-agent.
    Kept for potential future use or other callers.

    Args:
        provider: PascalCase or lowercase provider name
        model: Model identifier
        messages: Chat messages [{role, content}, ...]
        settings: Full settings dict (for API keys, URLs, etc.)

    Yields:
        str: Individual tokens from the LLM response

    Raises:
        ValueError: If API key is missing or provider is unknown
    """
    prov = (provider or "ollama").strip().lower()

    try:
        if prov == "ollama":
            yield from _stream_ollama(model, messages, settings)
        elif prov == "openai":
            yield from _stream_openai_compat(
                model, messages, settings,
                key_name="openai_key",
                base_url=None,
            )
        elif prov == "anthropic":
            yield from _stream_anthropic(model, messages, settings)
        elif prov == "groq":
            yield from _stream_openai_compat(
                model, messages, settings,
                key_name="groq_key",
                base_url="https://api.groq.com/openai/v1",
            )
        elif prov == "openrouter":
            yield from _stream_openai_compat(
                model, messages, settings,
                key_name="openrouter_key",
                base_url="https://openrouter.ai/api/v1",
            )
        elif prov == "kilocode":
            yield from _stream_openai_compat(
                model, messages, settings,
                key_name="kilo_key",
                base_url="https://ai-gateway.kilo.ai/api/v1",
            )
        elif prov == "gemini" or prov == "google gemini":
            yield from _stream_openai_compat(
                model, messages, settings,
                key_name="gemini_key",
                base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
            )
        elif prov == "nvidia":
            yield from _stream_openai_compat(
                model, messages, settings,
                key_name="nvidia_key",
                base_url="https://integrate.api.nvidia.com/v1",
            )
        else:
            raise ValueError(f"Unknown or unsupported LLM provider: {provider}")
    except LLMModelError:
        raise
    except Exception as exc:
        raise LLMModelError(
            exc,
            provider=normalize_provider(provider),
            model=model,
            operation="generate a streamed response",
        ) from exc


# ---- private streaming helpers ----


def _provider_image_messages(messages, provider):
    """Translate inline OpenAI image blocks without fetching remote URLs.

    Text-only messages and provider-native blocks retain their existing shape.
    Input messages are never mutated.
    """
    converted = []
    for message in messages:
        content = message.get("content")
        if not isinstance(content, list) or not any(b.get("type") == "image_url" for b in content):
            converted.append(message)
            continue
        text_parts, images, blocks = [], [], []
        for block in content:
            if block.get("type") == "text":
                text_parts.append(block["text"])
                blocks.append(dict(block))
            elif block.get("type") == "image_url":
                url = block.get("image_url", {}).get("url", "")
                match = re.fullmatch(r"data:(image/(?:jpeg|png|gif|webp));base64,([A-Za-z0-9+/=]+)", url)
                if not match:
                    raise ValueError("Image input must contain inline supported image data.")
                media_type, data = match.groups()
                decoded = base64.b64decode(data, validate=True)
                if not decoded or len(decoded) > 8 * 1024 * 1024:
                    raise ValueError("Image input exceeds the supported size.")
                images.append(decoded)
                blocks.append({"type": "image", "source": {"type": "base64", "media_type": media_type, "data": data}})
            else:
                raise ValueError("Unsupported block mixed with image input.")
        if provider == "ollama":
            converted.append({**message, "content": "\n\n".join(text_parts), "images": images})
        else:
            converted.append({**message, "content": blocks})
    return converted


def _stream_ollama(
    model: str, messages: List[Dict[str, str]], settings: Dict[str, Any]
) -> Generator[str, None, None]:
    from ollama import Client

    ollama_url = settings.get("ollama_url", "http://localhost:11434/")
    client = Client(host=ollama_url, timeout=OLLAMA_REQUEST_TIMEOUT_SECS)
    stream = client.chat(model=model, messages=_provider_image_messages(messages, "ollama"), stream=True)
    for chunk in stream:
        if chunk and "message" in chunk:
            token = chunk["message"].get("content", "")
            if token:
                yield token


def _stream_openai_compat(
    model: str,
    messages: List[Dict[str, str]],
    settings: Dict[str, Any],
    key_name: str,
    base_url: Optional[str],
) -> Generator[str, None, None]:
    from openai import OpenAI

    api_key = (settings.get(key_name) or "").strip()
    if not api_key:
        label = key_name.replace("_key", "").replace("_", " ").title()
        raise ValueError(f"{label} API key not configured")
    kwargs: dict = {
        "api_key": api_key,
        # Hard bound so one hung provider cannot hold the reply (and the
        # agent-to-agent turn waiting on it) for the SDK's 600s default.
        "timeout": STREAM_REQUEST_TIMEOUT_SECS,
        "max_retries": 0,
    }
    if base_url:
        kwargs["base_url"] = base_url
    client = OpenAI(**kwargs)
    resp = client.chat.completions.create(model=model, messages=messages, stream=True)
    for chunk in resp:
        if chunk.choices and chunk.choices[0].delta.content:
            yield chunk.choices[0].delta.content


def _stream_anthropic(
    model: str, messages: List[Dict[str, str]], settings: Dict[str, Any]
) -> Generator[str, None, None]:
    from anthropic import Anthropic

    api_key = (settings.get("anthropic_key") or "").strip()
    if not api_key:
        raise ValueError("Anthropic API key not configured")
    client = Anthropic(api_key=api_key, timeout=STREAM_REQUEST_TIMEOUT_SECS, max_retries=0)
    system = None
    chat_messages = []
    for m in _provider_image_messages(messages, "anthropic"):
        if m.get("role") == "system":
            system = m.get("content", "")
        else:
            chat_messages.append({"role": m["role"], "content": m.get("content", "") or ""})
    stream = client.messages.create(
        model=model,
        max_tokens=4096,
        system=system or "",
        messages=chat_messages,
        stream=True,
    )
    for event in stream:
        if hasattr(event, "delta") and event.delta and getattr(event.delta, "text", None):
            yield event.delta.text
