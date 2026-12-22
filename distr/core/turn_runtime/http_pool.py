"""Persistent keep-alive / HTTP-2 client pooling & active LLM transport prewarming (WS-3).

Ensures LLM provider SDKs reuse warm TLS 1.3 / HTTP-2 (or HTTP/1.1 keep-alive)
connection pools across turns, and lets push-to-talk / typing prewarm open a
persistent pooled connection on the live ``httpx.AsyncClient`` rather than a
throwaway raw socket.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import threading
import weakref
from typing import Any
from urllib.parse import urlsplit

import httpx

logger = logging.getLogger(__name__)

try:
    import h2 as _h2  # noqa: F401
    HTTP2_AVAILABLE = True
except ImportError:
    HTTP2_AVAILABLE = False

_DEFAULT_LIMITS = httpx.Limits(
    max_keepalive_connections=12,
    max_connections=32,
    keepalive_expiry=180.0,
)
_DEFAULT_TIMEOUT = httpx.Timeout(connect=10.0, read=300.0, write=30.0, pool=10.0)

_pool_lock = threading.Lock()
# Keyed by (origin, loop_id) -> httpx.AsyncClient
_async_clients: dict[tuple[str, int], httpx.AsyncClient] = {}
# Registered live provider transports: provider -> (weakref(AsyncClient), weakref(loop))
_registered_provider_clients: dict[
    str, tuple[weakref.ReferenceType[httpx.AsyncClient], weakref.ReferenceType[asyncio.AbstractEventLoop]]
] = {}
# Persistent sync keep-alive fallback pool for thread-context prewarming when no async loop is active yet
_sync_prewarm_client: httpx.Client | None = None


def _origin_key(url: str | None) -> str:
    if not url:
        return "https://api.openai.com"
    parsed = urlsplit(str(url))
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}"
    return str(url)


def get_shared_async_http_client(
    base_url: str | None = None,
    *,
    provider: str | None = None,
) -> httpx.AsyncClient | None:
    """Return a loop-scoped, persistent keep-alive ``httpx.AsyncClient`` (or None if no running loop)."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    origin = _origin_key(base_url)
    loop_id = id(loop) if loop is not None else 0
    key = (origin, loop_id)

    with _pool_lock:
        client = _async_clients.get(key)
        if client is None or client.is_closed:
            client = httpx.AsyncClient(
                http2=HTTP2_AVAILABLE,
                limits=_DEFAULT_LIMITS,
                timeout=_DEFAULT_TIMEOUT,
            )
            _async_clients[key] = client
        if provider and loop is not None:
            _registered_provider_clients[provider.strip().lower()] = (
                weakref.ref(client),
                weakref.ref(loop),
            )
    return client


def build_sdk_client_with_pool(
    client_cls: Any,
    *,
    provider: str,
    base_url: str | None = None,
    **kwargs: Any,
) -> Any:
    """Instantiate ``AsyncOpenAI`` / ``AsyncAnthropic`` with a shared ``http_client`` when supported.

    Gracefully skips ``http_client`` if *client_cls* is a test double or mock whose
    signature does not accept ``http_client``.
    """
    accepts_http_client = False
    if isinstance(client_cls, type):
        try:
            sig = inspect.signature(client_cls)
            accepts_http_client = "http_client" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
        except (TypeError, ValueError):
            accepts_http_client = False

    call_kwargs = dict(kwargs)
    if base_url is not None:
        call_kwargs["base_url"] = base_url

    if accepts_http_client and "http_client" not in call_kwargs:
        default_origin = base_url or (
            "https://api.anthropic.com" if provider.lower() == "anthropic" else "https://api.openai.com"
        )
        shared = get_shared_async_http_client(default_origin, provider=provider)
        if shared is not None:
            call_kwargs["http_client"] = shared

    return client_cls(**call_kwargs)


def warm_provider_http_pool(provider: str, endpoint_url: str, timeout: float = 1.5) -> bool:
    """Warm the active ``httpx.AsyncClient`` pool (if running) or persistent sync keep-alive pool."""
    global _sync_prewarm_client
    prov_key = str(provider or "").strip().lower()

    with _pool_lock:
        entry = _registered_provider_clients.get(prov_key)

    if entry is not None:
        client_ref, loop_ref = entry
        client = client_ref()
        loop = loop_ref()
        if client is not None and not client.is_closed and loop is not None and loop.is_running():
            try:
                fut = asyncio.run_coroutine_threadsafe(
                    client.head(endpoint_url, timeout=timeout),
                    loop,
                )
                fut.result(timeout=timeout + 0.25)
                return True
            except httpx.HTTPError:
                return False
            except Exception:
                pass

    with _pool_lock:
        if _sync_prewarm_client is None or _sync_prewarm_client.is_closed:
            _sync_prewarm_client = httpx.Client(
                http2=HTTP2_AVAILABLE,
                limits=_DEFAULT_LIMITS,
                timeout=httpx.Timeout(timeout),
            )
        sync_client = _sync_prewarm_client

    try:
        sync_client.head(endpoint_url, timeout=timeout)
        return True
    except httpx.HTTPError:
        return False
    except Exception:
        return False
