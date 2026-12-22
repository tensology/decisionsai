"""PTT key-down pre-warming for STT models, LLM HTTP/harness sockets, and desktop awareness.

Inspired by Freefall's `speed-codex-step3-warm-provider` benchmark (-1,536 ms on
first turn by starting app-server / TLS warm-up while the user is still holding
push-to-talk rather than waiting until speech ends).
"""

from __future__ import annotations

import logging
import socket
import ssl
import threading
import time
from typing import Mapping
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

_PROVIDER_ENDPOINTS: dict[str, str] = {
    "openai": "https://api.openai.com",
    "openrouter": "https://openrouter.ai",
    "anthropic": "https://api.anthropic.com",
    "groq": "https://api.groq.com",
    "gemini": "https://generativelanguage.googleapis.com",
    "ollama": "http://127.0.0.1:11434",
}

_MIN_PREWARM_INTERVAL_S = 4.0
_lock = threading.Lock()
_last_prewarm_at: float = float("-inf")


def _warm_tcp_tls_endpoint(url: str, timeout: float = 1.5) -> bool:
    """Perform a lightweight TCP (+ TLS handshake for https) warm-up without sending API tokens."""
    parsed = urlsplit(url)
    host = parsed.hostname
    if not host:
        return False
    is_tls = parsed.scheme == "https"
    port = parsed.port or (443 if is_tls else 80)
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            if is_tls:
                ctx = ssl.create_default_context()
                with ctx.wrap_socket(sock, server_hostname=host):
                    return True
            return True
    except OSError:
        return False


def prewarm_for_turn_sync(
    settings: Mapping[str, object] | None = None,
    *,
    refresh_desktop: bool = True,
    warm_network: bool = True,
) -> dict[str, object]:
    """Run synchronous pre-warm steps (safe to call from a background daemon thread)."""
    cfg = dict(settings or {})
    if not cfg:
        try:
            from distr.core.utils import load_settings_snapshot

            cfg = dict(load_settings_snapshot() or {})
        except Exception:
            cfg = {}

    summary: dict[str, object] = {
        "onnx_preloaded": False,
        "desktop_refreshed": False,
        "provider_warmed": None,
        "codex_warmed": False,
    }

    # 1. Ensure selected ONNX local STT model is loaded if configured
    raw_stt = str(cfg.get("transcription_model") or cfg.get("input_speech") or "")
    try:
        from distr.core.audio.onnx_local_speech import normalize_onnx_spec, preload_async

        spec = normalize_onnx_spec(raw_stt)
        if spec:
            summary["onnx_preloaded"] = preload_async(spec)
    except Exception:
        pass

    # 2. Refresh ambient desktop awareness so frontmost app (e.g., is_browser) is fresh
    if refresh_desktop:
        try:
            from distr.core.desktop_awareness import refresh_desktop_awareness_cache

            refresh_desktop_awareness_cache()
            summary["desktop_refreshed"] = True
        except Exception:
            pass

    # 3. Warm active LLM provider transport or Codex subscription app-server
    provider = str(
        cfg.get("conversational_llm_provider")
        or cfg.get("llm_provider")
        or cfg.get("agent_provider")
        or ""
    ).strip().lower()

    if provider == "chatgpt":
        try:
            from distr.core.providers.chatgpt_codex import warm_default_codex_bridge

            summary["codex_warmed"] = warm_default_codex_bridge()
        except Exception:
            pass
    elif warm_network and provider in _PROVIDER_ENDPOINTS:
        endpoint = _PROVIDER_ENDPOINTS[provider]
        warmed = False
        try:
            from distr.core.turn_runtime.http_pool import warm_provider_http_pool

            warmed = warm_provider_http_pool(provider, endpoint)
        except Exception:
            warmed = False
        if warmed or _warm_tcp_tls_endpoint(endpoint):
            summary["provider_warmed"] = provider

    return summary


def trigger_ptt_prewarm_async(
    settings: Mapping[str, object] | None = None,
    *,
    clock=time.monotonic,
    min_interval_s: float = _MIN_PREWARM_INTERVAL_S,
) -> bool:
    """Debounced daemon pre-warm triggered on PTT mouse/hotkey press (`push_to_talk_start`)."""
    global _last_prewarm_at
    now = clock()
    with _lock:
        if (now - _last_prewarm_at) < min_interval_s:
            return False
        _last_prewarm_at = now

    threading.Thread(
        target=prewarm_for_turn_sync,
        args=(settings,),
        name="decisions-ptt-prewarm",
        daemon=True,
    ).start()
    return True
