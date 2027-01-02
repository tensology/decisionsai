"""Fish Audio REST client — TTS + voice library. No SDK."""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from collections.abc import AsyncIterable
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any
from urllib.parse import urlencode

import httpx
import msgpack
import websockets

from distr.core.agent.services.tts.fishaudio_config import (
    DEFAULT_FISHAUDIO_AGENT,
    DEFAULT_FISHAUDIO_TTS_MODEL,
    DEFAULT_FISHAUDIO_VOICE,
    resolve_fishaudio_tts_model,
)

logger = logging.getLogger(__name__)

FISHAUDIO_API = "https://api.fish.audio"
FISHAUDIO_TTS_LIVE = "wss://api.fish.audio/v1/tts/live"
_TTS_TIMEOUT = 45.0
_CONNECT_TIMEOUT = 5.0
_READ_TIMEOUT = 20.0
_WRITE_TIMEOUT = 10.0
_POOL_TIMEOUT = 5.0
_HTTP_KEEPALIVE_EXPIRY = 30.0
_WS_OPEN_TIMEOUT = 5.0
_WS_CLOSE_TIMEOUT = 5.0
# Keep pings alive without the old 20s+20s self-kill on long TTS streams.
_WS_PING_INTERVAL = 20.0
_WS_PING_TIMEOUT = 60.0
_FIRST_AUDIO_BUDGET = 4.0
_LIVE_REPLY_FIRST_AUDIO_TIMEOUT = _FIRST_AUDIO_BUDGET
_LIVE_REPLY_IDLE_TIMEOUT = 20.0
_LIVE_REPLY_CHUNK_LENGTH = 100
_LIST_TIMEOUT = 15.0
_CLONE_TIMEOUT = 60.0
_CLONE_AUDIO_EXTS = {".wav", ".mp3", ".m4a", ".ogg", ".flac", ".webm", ".opus"}
_STALE_HTTP_ERRORS = (
    httpx.RemoteProtocolError,
    httpx.ConnectError,
    httpx.ReadError,
    httpx.WriteError,
    httpx.PoolTimeout,
)

_http_lock = threading.Lock()
_http_client: httpx.Client | None = None
_http_client_factory: type | None = None
_warm_ws_lock = threading.Lock()
_warm_ws: Any = None
_warm_ws_cm: Any = None
_warm_ws_key: tuple[str, str] | None = None


def fishaudio_http_timeout(*, read: float | None = None) -> httpx.Timeout:
    """Connect/read/write/pool timeouts for Fish Audio HTTP calls."""
    return httpx.Timeout(
        connect=_CONNECT_TIMEOUT,
        read=_READ_TIMEOUT if read is None else float(read),
        write=_WRITE_TIMEOUT,
        pool=_POOL_TIMEOUT,
    )


def reset_fishaudio_transport() -> None:
    """Drop the warm HTTP client. Tests and process shutdown call this."""
    global _http_client, _http_client_factory
    with _http_lock:
        client = _http_client
        _http_client = None
        _http_client_factory = None
    if client is not None:
        try:
            client.close()
        except Exception:
            logger.debug("Fish Audio HTTP client close failed", exc_info=True)


def get_http_client() -> httpx.Client:
    """Return a process-wide keep-alive HTTP client for Fish Audio."""
    global _http_client, _http_client_factory
    factory = httpx.Client
    with _http_lock:
        stale = (
            _http_client is None
            or _http_client_factory is not factory
            or bool(getattr(_http_client, "is_closed", False))
        )
        if stale:
            if _http_client is not None:
                try:
                    _http_client.close()
                except Exception:
                    pass
            _http_client = factory(
                timeout=fishaudio_http_timeout(),
                limits=httpx.Limits(
                    max_keepalive_connections=4,
                    max_connections=8,
                    keepalive_expiry=_HTTP_KEEPALIVE_EXPIRY,
                ),
            )
            _http_client_factory = factory
        return _http_client


def _http_request(method: str, url: str, **kwargs):
    """Issue an HTTP request on the warm client, reconnecting once if it went stale."""
    timeout = kwargs.pop("timeout", None)
    last_error: Exception | None = None
    for attempt in range(2):
        client = get_http_client()
        try:
            request = getattr(client, method)
            if timeout is not None:
                return request(url, timeout=timeout, **kwargs)
            return request(url, **kwargs)
        except _STALE_HTTP_ERRORS as exc:
            last_error = exc
            logger.warning(
                "Fish Audio HTTP %s failed on %s (attempt %s); reconnecting warm session: %s",
                method.upper(),
                url,
                attempt + 1,
                exc,
            )
            reset_fishaudio_transport()
    assert last_error is not None
    raise last_error


def _auth_headers(api_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {(api_key or '').strip()}"}


def _headers(api_key: str, *, model: str | None = None) -> dict[str, str]:
    headers = {
        **_auth_headers(api_key),
        "Content-Type": "application/json",
    }
    if model:
        headers["model"] = model
    return headers


def _raise_for_status(resp: httpx.Response, action: str) -> None:
    if resp.is_success:
        return
    detail = (resp.text or "").strip()[:240]
    if resp.status_code in (401, 403):
        raise ValueError("Fish Audio rejected the request. Check the API key.")
    if resp.status_code == 402:
        if "trial_expired" in detail.lower():
            from distr.core.trial_proxy import TRIAL_EXPIRED_MESSAGE, TrialExpiredError

            raise TrialExpiredError(TRIAL_EXPIRED_MESSAGE)
        raise ValueError("Fish Audio requires a paid plan for this request.")
    if resp.status_code == 429:
        raise ValueError("Fish Audio is rate limiting requests. Wait a moment and try again.")
    suffix = f": {detail}" if detail else ""
    raise ValueError(f"Fish Audio {action} failed (HTTP {resp.status_code}){suffix}")


def _tts_request(
    api_key: str,
    text: str | None,
    *,
    reference_id: str = "",
    model: str | None = None,
    speed: float = 1.0,
    audio_format: str = "wav",
    sample_rate: int = 44100,
    latency: str = "normal",
) -> tuple[str, dict[str, str], dict[str, Any]]:
    key = (api_key or "").strip()
    if not key:
        raise ValueError("Fish Audio API key is required")
    spoken = (text or "").strip()
    if text is not None and not spoken:
        raise ValueError("Fish Audio TTS requires text")
    body: dict[str, Any] = {
        "text": spoken,
        "format": audio_format,
        "normalize": True,
        "latency": latency,
        "prosody": {"speed": max(0.5, min(2.0, float(speed)))},
    }
    if audio_format in {"wav", "pcm"}:
        body["sample_rate"] = int(sample_rate)
    voice = (reference_id or "").strip()
    if voice and voice.lower() not in {"default", "fish", "fish audio"}:
        body["reference_id"] = voice
    from distr.core.trial_proxy import resolve_fishaudio_endpoints

    http_base, _, resolved_key = resolve_fishaudio_endpoints(
        key,
        default_http_url=FISHAUDIO_API,
        default_ws_url=FISHAUDIO_TTS_LIVE,
    )
    return (
        f"{http_base}/v1/tts",
        _headers(resolved_key, model=resolve_fishaudio_tts_model(model)),
        body,
    )


def synthesize_audio(
    api_key: str,
    text: str,
    *,
    reference_id: str = "",
    model: str | None = None,
    speed: float = 1.0,
    audio_format: str = "wav",
    sample_rate: int = 44100,
    latency: str = "normal",
) -> bytes:
    """POST /v1/tts and return raw audio bytes."""
    url, headers, body = _tts_request(
        api_key,
        text,
        reference_id=reference_id,
        model=model,
        speed=speed,
        audio_format=audio_format,
        sample_rate=sample_rate,
        latency=latency,
    )
    started = time.monotonic()
    resp = _http_request(
        "post",
        url,
        headers=headers,
        json=body,
        timeout=fishaudio_http_timeout(read=_TTS_TIMEOUT),
    )
    _raise_for_status(resp, "TTS")
    if not resp.content:
        raise ValueError("Fish Audio TTS returned no audio")
    logger.info(
        "Fish Audio HTTP TTS first audio in %.0fms (%s bytes)",
        (time.monotonic() - started) * 1000.0,
        len(resp.content),
    )
    return resp.content


def _connect_pcm_socket(api_key: str, model: str | None, *, live_reply: bool):
    from distr.core.trial_proxy import resolve_fishaudio_endpoints

    _, ws_url, resolved_key = resolve_fishaudio_endpoints(
        api_key,
        default_http_url=FISHAUDIO_API,
        default_ws_url=FISHAUDIO_TTS_LIVE,
    )
    return websockets.connect(
        ws_url,
        additional_headers={
            **_auth_headers(resolved_key),
            "model": resolve_fishaudio_tts_model(model),
        },
        max_size=None,
        ping_interval=_WS_PING_INTERVAL,
        ping_timeout=_WS_PING_TIMEOUT,
        open_timeout=_WS_OPEN_TIMEOUT,
        close_timeout=_WS_CLOSE_TIMEOUT,
        **({"compression": None} if live_reply else {}),
    )


def _socket_is_open(ws: Any) -> bool:
    if ws is None:
        return False
    close_code = getattr(ws, "close_code", None)
    if close_code is not None:
        return False
    state = getattr(ws, "state", None)
    if state is not None and str(state).endswith("CLOSED"):
        return False
    return True


async def _close_socket(ws: Any, cm: Any = None) -> None:
    try:
        if cm is not None:
            await cm.__aexit__(None, None, None)
        elif ws is not None:
            close = getattr(ws, "close", None)
            if callable(close):
                result = close()
                if asyncio.iscoroutine(result):
                    await result
    except Exception:
        logger.debug("Fish Audio websocket close failed", exc_info=True)


async def drop_warm_pcm_socket() -> None:
    """Close any idle warm Fish Audio websocket."""
    global _warm_ws, _warm_ws_cm, _warm_ws_key
    with _warm_ws_lock:
        ws, cm = _warm_ws, _warm_ws_cm
        _warm_ws = None
        _warm_ws_cm = None
        _warm_ws_key = None
    await _close_socket(ws, cm)


async def _acquire_pcm_socket(api_key: str, model: str | None, *, live_reply: bool):
    """Reuse a warm websocket when it is still open; otherwise connect."""
    global _warm_ws, _warm_ws_cm, _warm_ws_key
    key = ((api_key or "").strip(), resolve_fishaudio_tts_model(model))
    with _warm_ws_lock:
        ws, cm, warm_key = _warm_ws, _warm_ws_cm, _warm_ws_key
        _warm_ws = None
        _warm_ws_cm = None
        _warm_ws_key = None
    if ws is not None and warm_key == key and _socket_is_open(ws):
        logger.debug("Fish Audio reusing warm websocket")
        return ws, cm
    if ws is not None:
        await _close_socket(ws, cm)
    cm = _connect_pcm_socket(api_key, model, live_reply=live_reply)
    if hasattr(cm, "__aenter__"):
        ws = await cm.__aenter__()
        return ws, cm
    return cm, None


async def _release_pcm_socket(ws: Any, cm: Any, api_key: str, model: str | None, *, healthy: bool) -> None:
    """Keep a healthy socket warm for the next reply; close it otherwise."""
    global _warm_ws, _warm_ws_cm, _warm_ws_key
    if not healthy or not _socket_is_open(ws):
        await _close_socket(ws, cm)
        return
    key = ((api_key or "").strip(), resolve_fishaudio_tts_model(model))
    with _warm_ws_lock:
        previous_ws, previous_cm = _warm_ws, _warm_ws_cm
        _warm_ws = ws
        _warm_ws_cm = cm
        _warm_ws_key = key
    if previous_ws is not None and previous_ws is not ws:
        await _close_socket(previous_ws, previous_cm)


async def open_live_reply_socket(api_key: str, model: str | None):
    """Connect before reply text is ready. Synthesis starts when text is sent."""
    ws, _cm = await _acquire_pcm_socket(api_key, model, live_reply=True)
    return ws


async def iter_pcm_audio(
    api_key: str,
    text: str | AsyncIterable[str],
    *,
    reference_id: str = "",
    model: str | None = None,
    speed: float = 1.0,
    sample_rate: int = 44100,
    latency: str = "low",
    connection=None,
):
    """Yield s16le PCM from one Fish Audio WebSocket session."""
    live_reply = not isinstance(text, str)
    _, _, body = _tts_request(
        api_key,
        text if isinstance(text, str) else None,
        reference_id=reference_id,
        model=model,
        speed=speed,
        audio_format="pcm",
        sample_rate=sample_rate,
        latency=latency,
    )
    spoken = body["text"]
    body["text"] = ""
    if live_reply:
        body["chunk_length"] = _LIVE_REPLY_CHUNK_LENGTH

    retryable = isinstance(text, str)
    last_error: BaseException | None = None
    for attempt in range(2 if retryable else 1):
        owned = connection is None
        ws = None
        cm = None
        healthy = False
        yielded_audio = False
        started = time.monotonic()
        try:
            if connection is None:
                ws, cm = await _acquire_pcm_socket(api_key, model, live_reply=live_reply)
            else:
                ws = connection
            async for chunk in _iter_pcm_audio_session(
                ws,
                text,
                body=body,
                spoken=spoken,
                live_reply=live_reply,
                started=started,
            ):
                yielded_audio = True
                yield chunk
            healthy = True
            return
        except (
            TimeoutError,
            asyncio.TimeoutError,
            OSError,
            websockets.exceptions.ConnectionClosed,
            websockets.exceptions.WebSocketException,
        ) as exc:
            last_error = exc
            healthy = False
            if yielded_audio or not retryable or attempt == 1:
                raise
            logger.warning(
                "Fish Audio websocket failed before first audio (attempt %s); reconnecting: %s",
                attempt + 1,
                exc,
            )
            connection = None
            await drop_warm_pcm_socket()
        finally:
            if ws is not None:
                if owned:
                    await _release_pcm_socket(ws, cm, api_key, model, healthy=healthy)
                else:
                    await _close_socket(ws, None)
    if last_error is not None:
        raise last_error


async def _iter_pcm_audio_session(
    ws,
    text: str | AsyncIterable[str],
    *,
    body: dict[str, Any],
    spoken: str,
    live_reply: bool,
    started: float,
):
    """Drive one Fish Audio websocket session and yield PCM chunks."""

    async def send(event, **fields):
        await ws.send(msgpack.packb({"event": event, **fields}, use_bin_type=True))

    async def end_input(*, flush: bool = True):
        if flush:
            await send("flush")
        await send("stop")

    await send("start", request=body)
    if not live_reply:
        await send("text", text=spoken)
        await end_input()

    async with asyncio.timeout(None) as idle_timeout:
        loop = asyncio.get_running_loop()
        input_done = not live_reply
        got_first_audio = False
        if not live_reply:
            idle_timeout.reschedule(loop.time() + _FIRST_AUDIO_BUDGET)

        async def send_reply():
            nonlocal input_done
            try:
                first_chunk = True
                pending_text = False
                async for chunk in text:
                    await send("text", text=chunk)
                    pending_text = True
                    stripped = str(chunk or "").strip()
                    should_flush = (
                        (first_chunk and len(chunk) < _LIVE_REPLY_CHUNK_LENGTH)
                        or stripped.endswith((".", "!", "?", ":", "\n"))
                    )
                    if should_flush:
                        await send("flush")
                        pending_text = False
                    if first_chunk and not got_first_audio:
                        idle_timeout.reschedule(loop.time() + _LIVE_REPLY_FIRST_AUDIO_TIMEOUT)
                    first_chunk = False
                input_done = True
                idle_timeout.reschedule(loop.time() + _LIVE_REPLY_IDLE_TIMEOUT)
                await end_input(flush=pending_text)
            except Exception:
                await ws.close()
                raise

        sender = asyncio.create_task(send_reply()) if live_reply else None
        try:
            async for raw in ws:
                if input_done:
                    idle_timeout.reschedule(loop.time() + _LIVE_REPLY_IDLE_TIMEOUT)
                if not isinstance(raw, (bytes, bytearray, memoryview)):
                    continue
                msg = msgpack.unpackb(raw, raw=False)
                if not isinstance(msg, dict):
                    continue
                event = msg.get("event")
                if event == "audio":
                    audio = msg.get("audio")
                    if isinstance(audio, (bytes, bytearray, memoryview)) and audio:
                        if not got_first_audio:
                            got_first_audio = True
                            logger.info(
                                "Fish Audio websocket first audio in %.0fms",
                                (time.monotonic() - started) * 1000.0,
                            )
                            if not input_done:
                                idle_timeout.reschedule(None)
                        yield bytes(audio)
                elif event == "finish":
                    if msg.get("reason") == "error":
                        raise ValueError(str(msg.get("message") or "Fish Audio live TTS failed"))
                    if sender is not None:
                        if not input_done:
                            raise ValueError("Fish Audio finished before receiving the full reply")
                        await sender
                    return
                elif event == "error":
                    detail = {k: msg.get(k) for k in ("message", "code", "reason", "status") if msg.get(k) is not None}
                    raise ValueError(str(detail or "Fish Audio live TTS failed"))
            if sender is not None:
                if sender.done():
                    await sender
                raise ValueError("Fish Audio closed before confirming the full reply")
        except TimeoutError:
            logger.warning(
                "Fish Audio first audio exceeded %.1fs budget (elapsed %.0fms)",
                _FIRST_AUDIO_BUDGET,
                (time.monotonic() - started) * 1000.0,
            )
            raise
        except websockets.exceptions.ConnectionClosed:
            if live_reply:
                raise
        finally:
            if sender is not None:
                sender.cancel()
                await asyncio.gather(sender, return_exceptions=True)


def clone_audio_paths(audio_files: list[str]) -> list[str]:
    """Drop sidecar json; keep Fish-supported sample clips."""
    out = []
    for path in audio_files or []:
        ext = os.path.splitext(path)[1].lower()
        if ext in _CLONE_AUDIO_EXTS and os.path.isfile(path):
            out.append(path)
    return out


def create_voice_model(
    api_key: str,
    title: str,
    audio_paths: list[str],
    *,
    description: str = "",
    visibility: str = "private",
) -> dict[str, Any]:
    """POST /model — persistent studio clone. Returns the JSON model payload."""
    key = (api_key or "").strip()
    if not key:
        raise ValueError("Fish Audio API key is required")
    clips = clone_audio_paths(audio_paths)
    if not clips:
        raise ValueError("Fish Audio cloning needs at least one audio sample")
    name = (title or "").strip() or "Custom Voice"
    data = {
        "type": "tts",
        "title": name,
        "train_mode": "fast",
        "visibility": visibility or "private",
    }
    if (description or "").strip():
        data["description"] = description.strip()
    opened = []
    files = []
    try:
        for path in clips[:20]:
            fh = open(path, "rb")
            opened.append(fh)
            files.append(("voices", (os.path.basename(path), fh, "application/octet-stream")))
        resp = _http_request(
            "post",
            f"{FISHAUDIO_API}/model",
            headers=_auth_headers(key),
            data=data,
            files=files,
            timeout=fishaudio_http_timeout(read=_CLONE_TIMEOUT),
        )
        _raise_for_status(resp, "voice clone")
        payload = resp.json() if resp.content else {}
        if not isinstance(payload, dict):
            payload = {}
        vid = str(payload.get("_id") or payload.get("id") or "").strip()
        if not vid:
            raise ValueError("Fish Audio clone returned no voice id")
        payload["_id"] = vid
        return payload
    finally:
        for fh in opened:
            fh.close()


def delete_voice_model(api_key: str, voice_id: str) -> None:
    """DELETE /model/{id}. Missing models are ignored."""
    key = (api_key or "").strip()
    vid = (voice_id or "").strip()
    if not key or not vid:
        return
    resp = _http_request(
        "delete",
        f"{FISHAUDIO_API}/model/{vid}",
        headers=_auth_headers(key),
        timeout=fishaudio_http_timeout(read=_LIST_TIMEOUT),
    )
    if resp.status_code in (404, 405):
        return
    _raise_for_status(resp, "voice delete")


def _list_models(api_key: str, params: dict[str, Any]) -> list[dict]:
    query = urlencode(params, doseq=True)
    url = f"{FISHAUDIO_API}/model?{query}"
    resp = _http_request(
        "get",
        url,
        headers=_headers(api_key),
        timeout=fishaudio_http_timeout(read=_LIST_TIMEOUT),
    )
    _raise_for_status(resp, "voice list")
    payload = resp.json() if resp.content else {}
    items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return []
    voices = []
    for item in items:
        if not isinstance(item, dict):
            continue
        vid = str(item.get("_id") or item.get("id") or "").strip()
        title = str(item.get("title") or vid).strip()
        if not vid:
            continue
        languages = item.get("languages") if isinstance(item.get("languages"), list) else []
        voices.append({
            "id": vid,
            "name": title,
            "owned": bool(params.get("self")),
            "languages": [str(x) for x in languages if x],
        })
    return voices


def _voice_label(entry: dict) -> str:
    name = (entry.get("name") or entry.get("id") or "").strip()
    langs = [str(x).lower() for x in (entry.get("languages") or []) if x]
    if langs and langs != ["en"]:
        return f"{name} ({', '.join(langs)})"
    return name


def _extend_unique(out: list[dict], seen: set[str], entries: list[dict], *, custom: bool = False) -> None:
    for entry in entries:
        vid = entry["id"]
        if vid in seen:
            continue
        seen.add(vid)
        row = {
            "id": vid,
            "name": _voice_label(entry),
            "provider_voice_id": vid,
        }
        if custom:
            row["name"] = f"⭐ {_voice_label(entry)}"
            row["custom"] = True
            row["custom_source"] = "fishaudio_api"
        out.append(row)


def list_voices(api_key: str, *, language: str | None = None) -> list[dict]:
    """Owned clones, then active-language/English public library, then licensed packs."""
    key = (api_key or "").strip()
    if not key:
        return []
    preferred_lang = (language or "").strip().lower()
    if not preferred_lang:
        try:
            from distr.core.i18n import get_ui_language

            preferred_lang = (get_ui_language() or "en").strip().lower()
        except Exception:
            preferred_lang = "en"
    queries_list: list[tuple[str, dict[str, Any]]] = [
        ("owned", {"self": "true", "page_size": "50"}),
    ]
    if preferred_lang and preferred_lang != "en":
        queries_list.append(("localized", {"language": preferred_lang, "page_size": "40", "sort_by": "score"}))
    queries_list.extend(
        [
            ("english", {"language": "en", "page_size": "40", "sort_by": "score"}),
            ("popular", {"page_size": "30", "sort_by": "score"}),
            ("licensed", {"licensed": "true", "page_size": "50", "sort_by": "task_count"}),
        ]
    )
    queries = tuple(queries_list)
    buckets: dict[str, list[dict]] = {name: [] for name, _ in queries}

    def _fetch(name: str, params: dict[str, Any]) -> tuple[str, list[dict]]:
        try:
            return name, _list_models(key, params)
        except Exception as exc:
            logger.warning("Fish Audio %s-voice list failed: %s", name, exc)
            return name, []

    # ponytail: independent GETs; ThreadPoolExecutor, asyncio if this is ever called from a running loop
    with ThreadPoolExecutor(max_workers=len(queries)) as pool:
        futures = [pool.submit(_fetch, name, params) for name, params in queries]
        for fut in as_completed(futures):
            name, rows = fut.result()
            buckets[name] = rows
    seen: set[str] = set()
    out: list[dict] = []
    _extend_unique(out, seen, buckets["owned"], custom=True)
    if "localized" in buckets:
        _extend_unique(out, seen, buckets["localized"])
    _extend_unique(out, seen, buckets["english"])
    _extend_unique(out, seen, buckets["popular"])
    _extend_unique(out, seen, buckets["licensed"])
    if DEFAULT_FISHAUDIO_VOICE not in seen:
        out.insert(0, {"id": DEFAULT_FISHAUDIO_VOICE, "name": DEFAULT_FISHAUDIO_AGENT})
    return out


def probe_api_key(api_key: str) -> tuple[bool, str]:
    """Auth-only probe for Settings → API Keys validate."""
    key = (api_key or "").strip()
    if not key:
        return False, "API key is required"
    try:
        resp = _http_request(
            "get",
            f"{FISHAUDIO_API}/model?page_size=1",
            headers=_headers(key),
            timeout=fishaudio_http_timeout(read=_LIST_TIMEOUT),
        )
        if resp.status_code in (401, 403):
            return False, "Invalid API key"
        if resp.status_code == 200:
            return True, ""
        if resp.status_code == 429:
            return True, ""
        return False, f"HTTP Error: {resp.status_code}"
    except Exception as exc:
        return False, str(exc)
