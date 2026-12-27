"""WhatsApp-focused Kanban route registrations."""

from datetime import datetime
import asyncio
import base64
import json
import logging
import os
import re
import tempfile
import subprocess
import shutil
import threading
import time
from concurrent.futures import Future
from pathlib import Path
from urllib.parse import quote

from fastapi import Depends, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives import serialization

from distr.core.paths import DB_DIR
from distr.gui.web.pagination import clamp_limit, clamp_offset
from distr.core.integrations.whatsapp import RELAY_MEDIA_CHUNK_BYTES
from distr.core.integrations.whatsapp.paths import (
    media_path_for_database,
    resolve_whatsapp_media_disk_path,
    whatsapp_media_referenced_by_other_rows,
)
from distr.core.integrations.whatsapp.relay_client import whatsapp_send_dry_run_enabled
from distr.core.kanban.ticket_policy import infer_ticket_complexity
from distr.core.db import get_session, WhatsAppMessage
from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket, KanbanTicketFile
from distr.gui.web.security import is_allowed_local_origin, require_internal_token_dependency

logger = logging.getLogger(__name__)

_wa_sse_queues = []
_wa_ws_clients = set()
_wa_sse_hooked = False
_wa_sse_loop = None
_wa_media_negative_cache: dict[str, float] = {}
_wa_media_negative_cache_lock = threading.Lock()
_wa_media_fetch_locks: dict[str, asyncio.Lock] = {}
_WA_SEND_CACHE_TTL_SECONDS = 600
_WA_SEND_CACHE_MAX_ENTRIES = 1024
_wa_send_cache: dict[str, tuple[float, dict, int]] = {}
_wa_sends_in_flight: dict[str, Future[None]] = {}
_wa_send_cache_lock = threading.Lock()


def _wa_media_cache_key(message_id: int, wa_id: str, path_hint: str) -> str:
    return f"{int(message_id)}:{str(wa_id or '').strip()}:{str(path_hint or '').strip()}"


def _wa_media_negative_cached(key: str, *, now: float | None = None) -> bool:
    current = time.monotonic() if now is None else float(now)
    with _wa_media_negative_cache_lock:
        expires_at = float(_wa_media_negative_cache.get(key) or 0)
        if expires_at > current:
            return True
        if key in _wa_media_negative_cache:
            _wa_media_negative_cache.pop(key, None)
        return False


def _remember_missing_wa_media(
    key: str,
    *,
    ttl_seconds: float = 300.0,
    now: float | None = None,
) -> None:
    current = time.monotonic() if now is None else float(now)
    with _wa_media_negative_cache_lock:
        # Bound memory when a long message history contains many stale items.
        if len(_wa_media_negative_cache) >= 2048:
            stale = sorted(_wa_media_negative_cache, key=_wa_media_negative_cache.get)[:512]
            for item in stale:
                _wa_media_negative_cache.pop(item, None)
        _wa_media_negative_cache[key] = current + max(1.0, float(ttl_seconds))


_WA_AVATAR_TTL_SECONDS = 24 * 60 * 60
_WA_AVATAR_MAX_BYTES = 1024 * 1024
_WA_AVATAR_JID_RE = re.compile(r"(?:\d+(?::\d+)?@(?:s\.whatsapp\.net|lid)|\d+(?:-\d+)?@g\.us)")
_WA_AVATAR_MIME = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}


def _wa_avatar_dir() -> Path:
    directory = Path(DB_DIR) / "whatsapp_avatars"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _wa_avatar_stem(jid: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9._@-]+", "_", jid)
    return _wa_avatar_dir() / safe


def _wa_avatar_paths(jid: str) -> tuple[Path, Path, Path]:
    stem = _wa_avatar_stem(jid)
    # Do not use Path.with_suffix: JIDs end in .net/.us and would lose the domain.
    return Path(str(stem) + ".bin"), Path(str(stem) + ".meta"), Path(str(stem) + ".missing")


def _wa_avatar_fresh(path: Path, *, now: float | None = None) -> bool:
    if not path.is_file():
        return False
    current = time.time() if now is None else float(now)
    try:
        return (current - path.stat().st_mtime) < _WA_AVATAR_TTL_SECONDS
    except OSError:
        return False


def _wa_avatar_read_cached(jid: str) -> Response | None:
    bin_path, meta_path, missing_path = _wa_avatar_paths(jid)
    if _wa_avatar_fresh(missing_path):
        return Response(status_code=404)
    if not _wa_avatar_fresh(bin_path) or not meta_path.is_file():
        return None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        mime = str(meta.get("mime") or "")
        body = bin_path.read_bytes()
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return None
    if mime not in _WA_AVATAR_MIME or not body or len(body) > _WA_AVATAR_MAX_BYTES:
        return None
    return Response(
        body,
        media_type=mime,
        headers={"Cache-Control": "private, max-age=300", "X-Content-Type-Options": "nosniff"},
    )


def _wa_avatar_store(jid: str, *, mime: str, body: bytes) -> None:
    bin_path, meta_path, missing_path = _wa_avatar_paths(jid)
    missing_path.unlink(missing_ok=True)
    directory = bin_path.parent
    partial = None
    meta_partial = None
    try:
        with tempfile.NamedTemporaryFile(dir=directory, suffix=".part", delete=False) as output:
            partial = Path(output.name)
            output.write(body)
        with tempfile.NamedTemporaryFile(dir=directory, suffix=".meta.part", delete=False, mode="w", encoding="utf-8") as meta_out:
            meta_partial = Path(meta_out.name)
            json.dump({"jid": jid, "mime": mime, "fetched_at": time.time()}, meta_out)
        partial.replace(bin_path)
        meta_partial.replace(meta_path)
    finally:
        if partial is not None:
            partial.unlink(missing_ok=True)
        if meta_partial is not None:
            meta_partial.unlink(missing_ok=True)


def _wa_avatar_store_missing(jid: str) -> None:
    bin_path, meta_path, missing_path = _wa_avatar_paths(jid)
    bin_path.unlink(missing_ok=True)
    meta_path.unlink(missing_ok=True)
    missing_path.write_text(str(time.time()), encoding="utf-8")


def register_whatsapp_routes(router, relay_auth_headers, load_or_create_device_identity):
    @router.get("/tickets/whatsapp/profile-picture")
    async def whatsapp_profile_picture(jid: str = ""):
        import httpx

        if not _WA_AVATAR_JID_RE.fullmatch(jid or ""):
            return Response(status_code=400)
        cached = _wa_avatar_read_cached(jid)
        if cached is not None:
            return cached
        base_url = _whatsapp_relay_base_url()
        headers, params = await _get_media_auth(base_url, photo_jid=jid)
        if not headers and not params:
            return Response(status_code=503)
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                async with client.stream("GET", f"{base_url}/profile-picture", headers=headers, params={**params, "jid": jid}) as upstream:
                    if upstream.status_code != 200:
                        if upstream.status_code == 404:
                            _wa_avatar_store_missing(jid)
                        return Response(status_code=upstream.status_code if upstream.status_code in (401, 403, 404, 503, 504) else 502)
                    mime = upstream.headers.get("content-type", "").split(";")[0]
                    if mime not in _WA_AVATAR_MIME:
                        return Response(status_code=502)
                    body = bytearray()
                    async for chunk in upstream.aiter_bytes():
                        body.extend(chunk)
                        if len(body) > _WA_AVATAR_MAX_BYTES:
                            return Response(status_code=502)
                    if not body:
                        _wa_avatar_store_missing(jid)
                        return Response(status_code=404)
            payload = bytes(body)
            try:
                _wa_avatar_store(jid, mime=mime, body=payload)
            except OSError:
                logger.exception("WhatsApp: failed to cache profile picture for %s", jid)
            return Response(payload, media_type=mime, headers={"Cache-Control": "private, max-age=300", "X-Content-Type-Options": "nosniff"})
        except httpx.TimeoutException:
            return Response(status_code=504)
        except httpx.HTTPError:
            return Response(status_code=503)

    def _whatsapp_relay_base_url() -> str:
        """
        Resolve WhatsApp relay API base URL.

        Do not couple this to generic DEBUG mode: many local web-ui runs set DEBUG
        without running a local WhatsApp relay. Prefer explicit relay env overrides.
        """
        explicit = str(os.environ.get("DECISIONSAI_WA_API_BASE") or "").strip()
        if explicit:
            return explicit.rstrip("/")
        use_local_relay = str(os.environ.get("DECISIONSAI_USE_LOCAL_RELAY", "")).strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )
        if use_local_relay:
            return "http://localhost:8090/api/whatsapp"
        return "https://decisions.tensology.com/api/whatsapp"

    def _is_voice_type(media_type: str, media_mime_type: str) -> bool:
        t = str(media_type or "").lower()
        m = str(media_mime_type or "").lower()
        return t in ("voice", "audio", "ptt") or m.startswith("audio/")

    def _is_video_type(media_type: str, media_mime_type: str) -> bool:
        t = str(media_type or "").lower()
        m = str(media_mime_type or "").lower()
        return t == "video" or m.startswith("video/")

    def _is_image_type(media_type: str, media_mime_type: str) -> bool:
        t = str(media_type or "").lower()
        m = str(media_mime_type or "").lower()
        return t in ("photo", "image") or m.startswith("image/")

    def _upsert_extracted_block(existing_caption: str, label: str, extracted_text: str) -> str:
        """Insert or replace a prefixed extraction block in caption text."""
        text = (extracted_text or "").strip()
        if not text:
            return existing_caption or ""
        block = f"[{label}] {text}"
        existing = (existing_caption or "").strip()
        if not existing:
            return block
        lines = existing.splitlines()
        out = []
        i = 0
        consumed = False
        prefix = f"[{label}]"
        while i < len(lines):
            line = lines[i]
            if line.strip().startswith(prefix):
                # Drop existing same-label block (single-line style)
                consumed = True
                i += 1
                continue
            out.append(line)
            i += 1
        if out and out[0].strip():
            return block + "\n\n" + "\n".join(out).strip()
        return block if not out else block + "\n" + "\n".join(out).strip()

    incoming_media_auth_lock = asyncio.Lock()
    incoming_media_token: tuple[str, str, float] | None = None

    async def _get_media_auth(
        base_url: str, *, photo_jid: str = "", reuse_device_token: bool = False,
        rejected_token: str | None = None,
    ) -> tuple[dict, dict]:
        """Return auth for relay media reads, sharing unscoped tokens across attachment ranges."""
        nonlocal incoming_media_token
        headers = relay_auth_headers("")
        if headers:
            return headers, {}
        if not reuse_device_token or photo_jid:
            token, _ = await _request_media_device_token(base_url, photo_jid)
            return {}, {"ws_token": token} if token else {}

        async with incoming_media_auth_lock:
            if incoming_media_token:
                cached_base, cached_token, expires_at = incoming_media_token
                if cached_base == base_url and cached_token != rejected_token and time.monotonic() < expires_at:
                    return {}, {"ws_token": cached_token}
            token, expires_at = await _request_media_device_token(base_url, "")
            incoming_media_token = (base_url, token, expires_at) if token else None
            return {}, {"ws_token": token} if token else {}

    async def _request_media_device_token(base_url: str, photo_jid: str) -> tuple[str, float]:
        try:
            import httpx

            ident = load_or_create_device_identity()
            priv_raw = base64.b64decode(str(ident.get("private_key") or "").encode())
            priv = Ed25519PrivateKey.from_private_bytes(priv_raw)
            pub_raw = priv.public_key().public_bytes(
                encoding=serialization.Encoding.Raw,
                format=serialization.PublicFormat.Raw,
            )
            async with httpx.AsyncClient(timeout=8.0) as client:
                ch = await client.post(
                    f"{base_url}/device/challenge",
                    json={"device_id": ident.get("device_id"), "public_key": base64.b64encode(pub_raw).decode()},
                )
                ch_obj = ch.json()
                if ch.status_code != 200 or not ch_obj.get("success"):
                    return "", 0.0
                msg = str(ch_obj.get("challenge_message") or "")
                sig = priv.sign(msg.encode())
                issued_at = time.monotonic()
                resp = await client.post(
                    f"{base_url}/device/ws-auth",
                    json={
                        "device_id": ident.get("device_id"),
                        "challenge_id": ch_obj.get("challenge_id"),
                        "signature": base64.b64encode(sig).decode(),
                        "subscribe_phones": [photo_jid] if photo_jid else [],
                    },
                )
                obj = resp.json()
                ws_token = str(obj.get("ws_token") or "").strip()
                if resp.status_code == 200 and obj.get("success") and ws_token:
                    lifetime = obj.get("expires_in_seconds")
                    if not isinstance(lifetime, (int, float)) or not 0 < lifetime < float("inf"):
                        lifetime = 30
                    return ws_token, issued_at + lifetime - min(5, lifetime / 10)
        except Exception:
            pass
        return "", 0.0

    @router.get("/tickets/whatsapp/relay/messages")
    async def get_relay_whatsapp_messages(jid_phone: str = "", limit: int = 500, offset: int = 0, unprocessed_only: bool = False):
        """Proxy: fetch messages from the relay server (avoids CORS in browser)."""
        try:
            import httpx

            base_url = _whatsapp_relay_base_url()
            async with httpx.AsyncClient(timeout=10.0) as client:
                headers = relay_auth_headers("")
                resp = await client.get(
                    f"{base_url}/messages",
                    params={
                        "jid_phone": jid_phone,
                        "limit": clamp_limit(limit, default=500),
                        "offset": clamp_offset(offset),
                        "unprocessed_only": str(unprocessed_only).lower(),
                    },
                    headers=headers,
                )
                return JSONResponse(content=resp.json(), status_code=resp.status_code)
        except Exception as e:
            logger.error(f"WhatsApp relay proxy error: {e}")
            return JSONResponse({"messages": [], "total": 0, "error": str(e)}, status_code=500)

    @router.post("/tickets/whatsapp/relay/mark-processed/{message_id}")
    async def mark_relay_message_processed(message_id: int):
        """Proxy: mark a message processed on the relay server."""
        try:
            import httpx

            base_url = _whatsapp_relay_base_url()
            async with httpx.AsyncClient(timeout=5.0) as client:
                headers = relay_auth_headers("")
                resp = await client.post(f"{base_url}/messages/{message_id}/processed", headers=headers)
                return JSONResponse(content=resp.json(), status_code=resp.status_code)
        except Exception as e:
            logger.error(f"WhatsApp relay mark-processed proxy error: {e}")
            return JSONResponse({"success": False, "error": str(e)}, status_code=500)

    @router.post("/tickets/whatsapp/relay/clear-messages")
    async def clear_relay_whatsapp_messages():
        """Proxy: request the relay server to wipe stored WhatsApp messages."""
        try:
            import httpx

            base_url = _whatsapp_relay_base_url()

            attempted = []
            async with httpx.AsyncClient(timeout=12.0) as client:
                candidates = [
                    ("post", f"{base_url}/messages/clear", {}),
                    ("delete", f"{base_url}/messages", {}),
                    ("post", f"{base_url}/messages/clear-all", {}),
                ]
                for method, url, payload in candidates:
                    payload_str = json.dumps(payload, separators=(",", ":"), sort_keys=True) if payload else ""
                    headers = relay_auth_headers(payload_str)
                    params = {}
                    if not headers:
                        _h, _p = await _get_media_auth(base_url)
                        if _h:
                            headers = _h
                        params = _p or {}
                    try:
                        if method == "post":
                            resp = await client.post(url, json=payload, headers=headers, params=params)
                        else:
                            resp = await client.delete(url, headers=headers, params=params)
                        entry = {"method": method.upper(), "url": url, "status": resp.status_code}
                        attempted.append(entry)
                        if 200 <= resp.status_code < 300:
                            body = {}
                            try:
                                body = resp.json()
                            except Exception:
                                body = {"success": True}
                            if "success" not in body:
                                body["success"] = True
                            return JSONResponse(body, status_code=resp.status_code)
                    except Exception as ex:
                        attempted.append({"method": method.upper(), "url": url, "error": str(ex)})
                        continue

            return JSONResponse(
                {
                    "success": False,
                    "error": (
                        "Could not reach the WhatsApp relay clear API (network, auth, or endpoint missing). "
                        "Try again when online, or clear local messages only via chat delete."
                    ),
                    "attempted": attempted,
                },
                status_code=502,
            )
        except Exception as e:
            logger.error(f"WhatsApp relay clear proxy error: {e}")
            return JSONResponse({"success": False, "error": str(e)}, status_code=500)

    @router.post("/tickets/whatsapp/send")
    async def send_whatsapp_message(payload: dict):
        """Proxy: send a WhatsApp message through the relay server."""
        pending = None
        try:
            import httpx

            jid = payload.get("jid", "")
            audio = payload.get("audio") if isinstance(payload.get("audio"), dict) else None
            media = payload.get("media") if isinstance(payload.get("media"), dict) else None
            if whatsapp_send_dry_run_enabled():
                logger.info(
                    "WhatsApp composer dry-run jid=%s text_len=%d caption_len=%d audio_len=%d media_len=%d",
                    jid,
                    len(str(payload.get("text") or "")),
                    len(str(payload.get("caption") or "")),
                    len(str((audio or {}).get("data_b64") or "")),
                    len(str((media or {}).get("data_b64") or "")),
                )
                return JSONResponse({"success": True, "dry_run": True, "jid": jid})

            key = ""
            for field in ("client_key", "idempotency_key"):
                value = payload.get(field)
                if isinstance(value, str) and value.strip():
                    key = value.strip()
                    break
            while key:
                with _wa_send_cache_lock:
                    now = time.monotonic()
                    while _wa_send_cache:
                        oldest = next(iter(_wa_send_cache))
                        if now - _wa_send_cache[oldest][0] < _WA_SEND_CACHE_TTL_SECONDS:
                            break
                        del _wa_send_cache[oldest]
                    cached = _wa_send_cache.get(key)
                    if cached is not None:
                        _, body, status = cached
                        return JSONResponse({**body, "duplicate": True}, status_code=status)
                    existing = _wa_sends_in_flight.get(key)
                    if existing is None:
                        pending = _wa_sends_in_flight[key] = Future()
                        break
                # Wait for the same key without blocking the event loop or other sends.
                await asyncio.shield(asyncio.wrap_future(existing))

            base_url = _whatsapp_relay_base_url()
            relay_payload = {
                "jid": jid,
                "text": payload.get("text", ""),
                "caption": payload.get("caption", ""),
                "audio": {
                    "data_b64": audio.get("data_b64", ""),
                    "mime_type": audio.get("mime_type", "audio/ogg"),
                    "ptt": bool(audio.get("ptt", True)),
                    "filename": audio.get("filename", ""),
                } if audio else None,
                "media": {
                    "data_b64": media.get("data_b64", ""),
                    "mime_type": media.get("mime_type", "application/octet-stream"),
                    "filename": media.get("filename", ""),
                    "kind": media.get("kind", ""),
                } if media else None,
            }
            payload_str = json.dumps(relay_payload, separators=(",", ":"), sort_keys=True)
            async with httpx.AsyncClient(timeout=10.0) as client:
                headers = relay_auth_headers(payload_str)
                params = {}
                if not headers:
                    _h, _p = await _get_media_auth(base_url)
                    params = _p or {}
                resp = await client.post(f"{base_url}/send", json=relay_payload, headers=headers, params=params)
                body = resp.json()
                response = JSONResponse(content=body, status_code=resp.status_code)
                if pending is not None and 200 <= resp.status_code < 300:
                    with _wa_send_cache_lock:
                        if len(_wa_send_cache) >= _WA_SEND_CACHE_MAX_ENTRIES:
                            del _wa_send_cache[next(iter(_wa_send_cache))]
                        cached_body = body if isinstance(body, dict) else {"result": body}
                        _wa_send_cache[key] = (time.monotonic(), cached_body, resp.status_code)
                return response
        except Exception as e:
            logger.error(f"WhatsApp send proxy error: {e}")
            return JSONResponse({"success": False, "error": str(e)}, status_code=500)
        finally:
            if pending is not None:
                with _wa_send_cache_lock:
                    del _wa_sends_in_flight[key]
                pending.set_result(None)

    @router.get("/tickets/whatsapp/drafts")
    async def list_whatsapp_compose_drafts():
        """List all non-empty WhatsApp reply drafts."""
        from distr.core.kanban.whatsapp_compose_drafts import list_compose_drafts

        drafts = list_compose_drafts()
        return JSONResponse({"drafts": drafts, "count": len(drafts)})

    @router.get("/tickets/whatsapp/drafts/{jid_phone}")
    async def get_whatsapp_compose_draft(jid_phone: str):
        """Fetch the saved reply draft for one chat."""
        from distr.core.kanban.whatsapp_compose_drafts import get_compose_draft

        draft = get_compose_draft(jid_phone)
        if not draft:
            return JSONResponse({"draft": None})
        return JSONResponse({"draft": draft})

    @router.put("/tickets/whatsapp/drafts/{jid_phone}")
    async def save_whatsapp_compose_draft(jid_phone: str, payload: dict):
        """Save or clear the reply draft for one chat (empty text deletes)."""
        from distr.core.kanban.whatsapp_compose_drafts import save_compose_draft

        text = payload.get("text", "")
        source = (payload.get("source") or "user").strip() or "user"
        sanitize = bool(payload.get("sanitize")) or source == "agent"
        try:
            draft = save_compose_draft(
                jid_phone=jid_phone,
                text=text,
                jid=(payload.get("jid") or "").strip() or None,
                chat_type=(payload.get("chat_type") or "private").strip() or "private",
                contact_name=(payload.get("contact_name") or "").strip() or None,
                source=source,
                board_id=payload.get("board_id"),
                sanitize=sanitize,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return JSONResponse({"success": True, "draft": draft})

    @router.delete("/tickets/whatsapp/drafts/{jid_phone}")
    async def delete_whatsapp_compose_draft(jid_phone: str):
        """Remove the reply draft for one chat."""
        from distr.core.kanban.whatsapp_compose_drafts import delete_compose_draft

        deleted = delete_compose_draft(jid_phone)
        return JSONResponse({"success": True, "deleted": deleted})

    @router.post("/tickets/whatsapp/ws-auth")
    async def whatsapp_ws_auth_bundle(payload: dict):
        """Proxy: request scoped websocket auth bundle from relay."""
        try:
            import httpx

            base_url = _whatsapp_relay_base_url()
            relay_payload = {"app_user_id": payload.get("app_user_id", "local-ui"), "subscribe_phones": payload.get("subscribe_phones") or []}
            payload_str = json.dumps(relay_payload, separators=(",", ":"), sort_keys=True)
            headers = relay_auth_headers(payload_str)
            async with httpx.AsyncClient(timeout=10.0) as client:
                if headers:
                    resp = await client.post(f"{base_url}/ws-auth", json=relay_payload, headers=headers)
                    return JSONResponse(content=resp.json(), status_code=resp.status_code)

                ident = load_or_create_device_identity()
                priv_raw = base64.b64decode(str(ident.get("private_key") or "").encode())
                priv = Ed25519PrivateKey.from_private_bytes(priv_raw)
                pub_raw = priv.public_key().public_bytes(
                    encoding=serialization.Encoding.Raw,
                    format=serialization.PublicFormat.Raw,
                )
                ch = await client.post(
                    f"{base_url}/device/challenge",
                    json={"device_id": ident.get("device_id"), "public_key": base64.b64encode(pub_raw).decode()},
                )
                ch_obj = ch.json()
                if ch.status_code != 200 or not ch_obj.get("success"):
                    return JSONResponse(content=ch_obj, status_code=ch.status_code)
                msg = str(ch_obj.get("challenge_message") or "")
                sig = priv.sign(msg.encode())
                resp = await client.post(
                    f"{base_url}/device/ws-auth",
                    json={
                        "device_id": ident.get("device_id"),
                        "challenge_id": ch_obj.get("challenge_id"),
                        "signature": base64.b64encode(sig).decode(),
                        "subscribe_phones": relay_payload.get("subscribe_phones") or [],
                    },
                )
                return JSONResponse(content=resp.json(), status_code=resp.status_code)
        except Exception as e:
            logger.error(f"WhatsApp ws-auth proxy error: {e}")
            return JSONResponse({"success": False, "error": str(e)}, status_code=500)

    @router.post("/tickets/whatsapp/messages/{message_id}/processed")
    async def mark_whatsapp_message_processed(message_id: int):
        """Mark a WhatsApp message as processed."""
        with get_session() as s:
            msg = s.query(WhatsAppMessage).get(message_id)
            if not msg:
                raise HTTPException(404, "Message not found")
            msg.processed = True
            msg.processed_date = datetime.utcnow()
            return JSONResponse({"success": True})

    @router.delete("/tickets/whatsapp/messages/{message_id}")
    async def delete_whatsapp_message(message_id: int):
        """Delete a single WhatsApp message."""
        with get_session() as s:
            msg = s.query(WhatsAppMessage).get(message_id)
            if not msg:
                raise HTTPException(404, "Message not found")
            disk_path = resolve_whatsapp_media_disk_path(msg.media_local_path or "")
            if (
                disk_path
                and os.path.exists(disk_path)
                and not whatsapp_media_referenced_by_other_rows(s, msg.media_local_path or "", [msg.id])
            ):
                try:
                    os.remove(disk_path)
                except Exception:
                    pass
            s.delete(msg)
            return JSONResponse({"success": True})

    @router.delete("/tickets/whatsapp/chat/{jid_phone}")
    async def delete_whatsapp_chat(jid_phone: str):
        """Delete all messages from a WhatsApp chat (by phone number)."""
        with get_session() as s:
            msgs = s.query(WhatsAppMessage).filter(WhatsAppMessage.jid_phone == jid_phone).all()
            removed_ids = [msg.id for msg in msgs]
            for msg in msgs:
                disk_path = resolve_whatsapp_media_disk_path(msg.media_local_path or "")
                if (
                    disk_path
                    and os.path.exists(disk_path)
                    and not whatsapp_media_referenced_by_other_rows(s, msg.media_local_path or "", removed_ids)
                ):
                    try:
                        os.remove(disk_path)
                    except Exception:
                        pass
            count = len(msgs)
            for msg in msgs:
                s.delete(msg)
        from distr.core.kanban.whatsapp_compose_drafts import delete_compose_draft
        delete_compose_draft(jid_phone)
        return JSONResponse({"success": True, "deleted": count})

    @router.delete("/tickets/whatsapp/chats")
    async def delete_all_whatsapp_chats():
        """Delete all stored WhatsApp messages across all chats."""
        with get_session() as s:
            msgs = s.query(WhatsAppMessage).all()
            chat_ids = {m.jid_phone for m in msgs if m.jid_phone}
            removed_ids = [msg.id for msg in msgs]
            for msg in msgs:
                disk_path = resolve_whatsapp_media_disk_path(msg.media_local_path or "")
                if (
                    disk_path
                    and os.path.exists(disk_path)
                    and not whatsapp_media_referenced_by_other_rows(s, msg.media_local_path or "", removed_ids)
                ):
                    try:
                        os.remove(disk_path)
                    except Exception:
                        pass
            deleted = len(msgs)
            for msg in msgs:
                s.delete(msg)
        from distr.core.kanban.whatsapp_compose_drafts import delete_all_compose_drafts
        delete_all_compose_drafts()
        return JSONResponse({"success": True, "deleted": deleted, "deleted_chats": len(chat_ids)})

    @router.post("/tickets/whatsapp/messages/mark-snapshot-group")
    async def mark_whatsapp_messages_snapshot_group(payload: dict):
        """Mark WhatsApp messages with a snapshot group ID."""
        jid_phone = payload.get("jid_phone", "")
        snapshot_group = payload.get("snapshot_group", "")
        message_ids = payload.get("message_ids", [])
        if not snapshot_group:
            raise HTTPException(400, "snapshot_group required")
        with get_session() as s:
            if message_ids:
                msgs = s.query(WhatsAppMessage).filter(WhatsAppMessage.id.in_(message_ids)).all()
            else:
                if not jid_phone:
                    raise HTTPException(400, "jid_phone or message_ids required")
                msgs = s.query(WhatsAppMessage).filter(WhatsAppMessage.jid_phone == jid_phone).all()
            for msg in msgs:
                msg.snapshot_group = snapshot_group
            s.commit()
            return JSONResponse({"success": True, "count": len(msgs)})

    @router.get("/tickets/whatsapp/media")
    async def get_whatsapp_media(path: str = ""):
        """Serve a WhatsApp media file for display in the UI."""
        if not path:
            raise HTTPException(400, "path parameter required")
        media_dir = os.path.realpath(os.path.join(DB_DIR, "whatsapp_media"))
        basename = os.path.basename(path)
        full_path = os.path.realpath(os.path.join(media_dir, basename))
        if not full_path.startswith(media_dir):
            raise HTTPException(403, "Access denied")
        if not os.path.exists(full_path):
            raise HTTPException(404, "File not found")
        ext_media = {
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".png": "image/png",
            ".webp": "image/webp",
            ".ogg": "audio/ogg",
            ".mp3": "audio/mpeg",
            ".m4a": "audio/mp4",
            ".opus": "audio/opus",
            ".mp4": "video/mp4",
            ".3gp": "video/3gpp",
            ".pdf": "application/pdf",
        }
        ext = os.path.splitext(full_path)[1].lower()
        media_type = ext_media.get(ext, "application/octet-stream")
        return FileResponse(full_path, media_type=media_type)

    @router.get("/tickets/whatsapp/chats")
    async def get_whatsapp_chats(limit: int = 100, offset: int = 0, search: str = ""):
        """Get the WhatsApp chat list from the Baileys service."""
        try:
            from PySide6.QtWidgets import QApplication

            _app = QApplication.instance()
            whatsapp_manager = getattr(_app, "whatsapp_manager", None) if _app else None
            if not whatsapp_manager:
                return JSONResponse({"chats": [], "total": 0, "error": "WhatsApp not connected"})
            result = whatsapp_manager.get_chats(limit=clamp_limit(limit, default=100), offset=clamp_offset(offset), search=search)
            return JSONResponse(result)
        except Exception as e:
            logger.error(f"WhatsApp chats query error: {e}")
            return JSONResponse({"chats": [], "total": 0, "error": str(e)})

    @router.post("/tickets/whatsapp/messages/{message_id}/analyze-media")
    async def analyze_whatsapp_message_media(message_id: int):
        """On-demand media extraction for WhatsApp messages.

        - Voice notes / audio / video => transcription
        - Images => OCR text extraction
        Result is written into message caption with [Transcription] / [OCR] prefix.
        """
        with get_session() as s:
            msg = s.query(WhatsAppMessage).get(message_id)
            if not msg:
                raise HTTPException(404, "Message not found")
            stored_path = (msg.media_local_path or "").strip()
            if not stored_path:
                raise HTTPException(409, "Media not cached yet. Open/download the media first.")

            local_path = resolve_whatsapp_media_disk_path(stored_path)
            if not local_path or not os.path.exists(local_path):
                raise HTTPException(404, "Media file not found on disk")

            media_type = msg.media_type or ""
            media_mime_type = msg.media_mime_type or ""
            extracted = ""
            label = ""

            try:
                if _is_voice_type(media_type, media_mime_type):
                    from distr.core.audio.voice_cloning import transcribe_audio_file

                    extracted = (transcribe_audio_file(local_path) or "").strip()
                    label = "Transcription"
                elif _is_video_type(media_type, media_mime_type):
                    from distr.core.audio.voice_cloning import transcribe_audio_file

                    ffmpeg_path = shutil.which("ffmpeg")
                    if ffmpeg_path:
                        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp_wav:
                            wav_path = tmp_wav.name
                        try:
                            subprocess.run(
                                [ffmpeg_path, "-y", "-i", local_path, "-ar", "16000", "-ac", "1", wav_path],
                                capture_output=True,
                                timeout=180,
                                check=True,
                            )
                            extracted = (transcribe_audio_file(wav_path) or "").strip()
                        finally:
                            try:
                                os.unlink(wav_path)
                            except Exception:
                                pass
                    else:
                        # Fallback: some backends can transcribe video directly.
                        extracted = (transcribe_audio_file(local_path) or "").strip()
                    label = "Transcription"
                elif _is_image_type(media_type, media_mime_type):
                    from distr.core.agent.services.vision.locate import build_ocr_context

                    ocr_text = (build_ocr_context(local_path, max_lines=120) or "").strip()
                    if ocr_text.startswith("OCR text detected on screen:"):
                        ocr_text = ocr_text.split(":", 1)[1].strip()
                    extracted = ocr_text
                    label = "OCR"
                else:
                    raise HTTPException(400, "Unsupported media type for analysis")
            except HTTPException:
                raise
            except Exception as exc:
                logger.error("WhatsApp media analysis failed for message %s: %s", message_id, exc, exc_info=True)
                raise HTTPException(500, f"Analysis failed: {exc}") from exc

            if not extracted:
                raise HTTPException(422, "No text extracted from media")

            msg.caption = _upsert_extracted_block(msg.caption or "", label, extracted)
            s.commit()
            return JSONResponse(
                {
                    "success": True,
                    "message_id": message_id,
                    "analysis_type": label.lower(),
                    "text": extracted,
                }
            )

    @router.get(
        "/tickets/whatsapp/incoming-media/{message_id}",
        dependencies=[Depends(require_internal_token_dependency)],
    )
    async def incoming_whatsapp_media(message_id: int, request: Request):
        """Read a range of the source attachment without changing its intake state."""
        import httpx

        byte_range = request.headers.get("range", "")
        match = re.fullmatch(r"bytes=([0-9]{1,16})-([0-9]{1,16})", byte_range)
        if not match:
            raise HTTPException(400, "A bounded attachment range is required.")
        start, end = map(int, match.groups())
        if end < start or end - start + 1 > RELAY_MEDIA_CHUNK_BYTES:
            raise HTTPException(400, "A bounded attachment range is required.")
        with get_session() as session:
            message = session.get(WhatsAppMessage, message_id)
            source_id = (message.message_id or "").strip() if message else ""
            if not source_id or source_id in {".", ".."} or not (message.media_type or message.media_mime_type):
                raise HTTPException(404, "This WhatsApp attachment has no source media.")

        relay_base = _whatsapp_relay_base_url()
        rejected_token = None
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                for attempt in range(2):
                    auth_headers, params = await _get_media_auth(
                        relay_base, reuse_device_token=True, rejected_token=rejected_token,
                    )
                    if not auth_headers and not params:
                        raise HTTPException(503, "The desktop could not connect to the WhatsApp relay. Try again.")
                    headers = {**auth_headers, "Range": byte_range, "Accept-Encoding": "identity"}
                    async with client.stream(
                        "GET", f"{relay_base}/media/{quote(source_id, safe='')}",
                        headers=headers, params=params,
                    ) as upstream:
                        if upstream.status_code == 401 and attempt == 0 and params.get("ws_token"):
                            rejected_token = params["ws_token"]
                            continue
                        if upstream.status_code == 404:
                            raise HTTPException(404, "This attachment is unavailable on the desktop and WhatsApp relay.")
                        if upstream.status_code == 416:
                            raise HTTPException(409, "The attachment changed during download. Try again.")
                        if upstream.status_code != 206 and (start != 0 or upstream.status_code != 200):
                            raise HTTPException(502, "The WhatsApp relay could not return the attachment. Try again.")
                        if upstream.status_code == 206 and not (
                            upstream.headers.get("content-range") and upstream.headers.get("etag")
                        ):
                            raise HTTPException(502, "The WhatsApp relay returned an incomplete attachment range.")
                        data = bytearray()
                        async for chunk in upstream.aiter_bytes(chunk_size=64 * 1024):
                            data.extend(chunk)
                            if len(data) > end - start + 1:
                                raise HTTPException(502, "The WhatsApp relay did not return a bounded attachment range.")
                        return Response(
                            bytes(data), status_code=upstream.status_code,
                            media_type=upstream.headers.get("content-type", "application/octet-stream"),
                            headers={
                                "Content-Disposition": "attachment",
                                "Cache-Control": "no-store",
                                **{key: upstream.headers[key] for key in ("content-range", "etag") if key in upstream.headers},
                            },
                        )
        except httpx.RequestError:
            raise HTTPException(502, "The WhatsApp relay could not return the attachment. Try again.") from None

    @router.get("/tickets/whatsapp/relay-media/{message_id}")
    async def relay_whatsapp_media(
        message_id: int,
        format: str = "",
        cached_only: bool = False,
        wa_key: str = Query("", description="Optional WhatsApp message key if the DB column is empty/stale"),
    ):
        """Proxy media from relay server and cache locally.

        Query params:
          format: "m4a" (Safari/iOS audio), "mp3" (voice download via ffmpeg), or empty
          wa_key: optional WhatsApp message_id string (same as Baileys key id) for relay fetch
        """
        import requests as req_lib

        def _hints_from_raw(msg_row: WhatsAppMessage) -> tuple[str, str]:
            """Return (whatsapp_message_id, relay_media_path) from row + raw_data JSON."""
            wa = (msg_row.message_id or "").strip()
            path_hint = ""
            raw = (msg_row.raw_data or "").strip()
            if not raw:
                return wa, path_hint
            try:
                o = json.loads(raw)
            except Exception:
                return wa, path_hint
            if not wa:
                wa = str(o.get("message_id") or "").strip()
            if not wa:
                key = o.get("key")
                if isinstance(key, dict):
                    wa = str(key.get("id") or "").strip()
            for k in ("media_local_path",):
                v = o.get(k)
                if isinstance(v, str) and v.strip():
                    path_hint = v.strip()
                    break
            if not path_hint:
                media = o.get("media")
                if isinstance(media, dict):
                    p = media.get("local_path") or media.get("path")
                    if isinstance(p, str) and p.strip():
                        path_hint = p.strip()
            return wa, path_hint

        with get_session() as s:
            msg = s.query(WhatsAppMessage).get(message_id)
            if not msg:
                raise HTTPException(404, "WhatsApp message not found")
            msg_media_local_path = msg.media_local_path
            msg_media_mime_type = msg.media_mime_type
            msg_message_id = (msg.message_id or "").strip()
            msg_media_type = msg.media_type
            msg_media_filename = msg.media_filename
            raw_wa_id, relay_path_hint = _hints_from_raw(msg)
            effective_wa_id = (wa_key or "").strip() or msg_message_id or raw_wa_id

        # Remote previews may read an existing original without provider, transcription,
        # acknowledgement, or database writes. Never accept a caller-supplied disk path.
        if cached_only:
            if message_id <= 0 or (wa_key and msg_message_id and wa_key.strip() != msg_message_id):
                raise HTTPException(404, "WhatsApp media is unavailable")
            media_dir = os.path.realpath(os.path.join(DB_DIR, "whatsapp_media"))
            full_path = os.path.realpath(resolve_whatsapp_media_disk_path(msg_media_local_path or "") or media_dir)
            if os.path.commonpath([media_dir, full_path]) != media_dir or not os.path.isfile(full_path):
                raise HTTPException(404, "Media is not cached on this device. Open it in the desktop app first.")
            filename = os.path.basename(str(msg_media_filename or full_path).replace("\\", "/"))
            return FileResponse(full_path, media_type=msg_media_mime_type or "application/octet-stream",
                                filename=filename, content_disposition_type="attachment")

        relay_base = _whatsapp_relay_base_url()

        # ── M4A format request (Safari/iOS) ──────────────────────────────
        if format == "m4a" and msg_media_local_path:
            # Look for M4A transcode alongside the OGG file
            ogg_path = resolve_whatsapp_media_disk_path(msg_media_local_path)
            m4a_path = os.path.splitext(ogg_path)[0] + ".m4a"
            if os.path.exists(m4a_path):
                return FileResponse(m4a_path, media_type="audio/mp4")
            # Try relay server for M4A
            if effective_wa_id:
                try:
                    media_headers, media_params = await _get_media_auth(relay_base)
                    media_resp = req_lib.get(
                        f"{relay_base}/media/{quote(str(effective_wa_id), safe='')}/m4a",
                        headers=media_headers,
                        params=media_params,
                        timeout=10,
                    )
                    if media_resp.status_code == 200:
                        return Response(content=media_resp.content, media_type="audio/mp4")
                except Exception:
                    pass
            raise HTTPException(404, "M4A transcode not available")

        # ── MP3 format (voice download) — transcode cached local file with ffmpeg ─
        if format == "mp3":
            import shutil
            import subprocess

            if not msg_media_local_path:
                raise HTTPException(404, "Media not available yet — open the message once to cache audio")
            local_src = resolve_whatsapp_media_disk_path(msg_media_local_path)
            if not local_src or not os.path.exists(local_src):
                raise HTTPException(404, "Media file not found")
            mp3_path = os.path.splitext(local_src)[0] + ".wa.mp3"
            if os.path.exists(mp3_path):
                return FileResponse(mp3_path, media_type="audio/mpeg")
            ffmpeg_path = shutil.which("ffmpeg")
            if not ffmpeg_path:
                raise HTTPException(503, "MP3 export requires ffmpeg in PATH")
            try:
                subprocess.run(
                    [ffmpeg_path, "-y", "-i", local_src, "-c:a", "libmp3lame", "-q:a", "4", mp3_path],
                    capture_output=True,
                    timeout=120,
                    check=True,
                )
            except Exception as ex:
                logger.warning("relay-media MP3 transcode failed: %s", ex)
                raise HTTPException(503, "MP3 conversion failed") from ex
            if os.path.exists(mp3_path):
                return FileResponse(mp3_path, media_type="audio/mpeg")
            raise HTTPException(503, "MP3 conversion failed")

        if msg_media_local_path:
            media_dir = os.path.realpath(os.path.join(DB_DIR, "whatsapp_media"))
            full_path = resolve_whatsapp_media_disk_path(msg_media_local_path)
            if not full_path:
                raise HTTPException(404, "Media path is empty")
            if not full_path.startswith(media_dir):
                raise HTTPException(403, "Access denied")
            if os.path.exists(full_path):
                mime = msg_media_mime_type or "application/octet-stream"
                return FileResponse(full_path, media_type=mime)

        # ── Fallback: try relay server ────────────────────────────────────
        # Never use local numeric PK as relay key — relay indexes by WhatsApp message_id string.
        async def _fetch_relay_media() -> tuple[bytes, str, str]:
            cache_key = _wa_media_cache_key(message_id, effective_wa_id, relay_path_hint)
            if _wa_media_negative_cached(cache_key):
                raise HTTPException(404, "Media is still unavailable; retry is temporarily paused")

            # One stale thumbnail can be requested by several UI renders at
            # once. Collapse those requests so only one relay/auth round trip
            # occurs, then let the negative cache answer the rest immediately.
            fetch_lock = _wa_media_fetch_locks.setdefault(cache_key, asyncio.Lock())
            async with fetch_lock:
                if _wa_media_negative_cached(cache_key):
                    raise HTTPException(404, "Media is still unavailable; retry is temporarily paused")
                media_headers, media_params = await _get_media_auth(relay_base)
                if not media_headers and not media_params:
                    logger.warning("relay-media: no relay auth (internal token or ws_token); inbound fetch may 401")

                candidates: list[tuple[str, str]] = []
                if effective_wa_id:
                    candidates.append((f"{relay_base}/media/{quote(str(effective_wa_id), safe='')}", "by_wa_id"))
                if relay_path_hint:
                    candidates.append((f"{relay_base}/media", "by_path"))
                seen_urls: set[str] = set()
                for url, mode in candidates:
                    if mode == "by_path":
                        params = dict(media_params or {})
                        params["path"] = relay_path_hint.lstrip("/")
                        request_key = f"path:{params.get('path')}"
                    else:
                        params = media_params or {}
                        request_key = url
                    if request_key in seen_urls:
                        continue
                    seen_urls.add(request_key)
                    try:
                        # requests is intentionally retained for its existing
                        # auth/response contract, but it must never block the
                        # FastAPI event loop or Qt web-event delivery thread.
                        media_resp = await asyncio.to_thread(
                            req_lib.get,
                            url,
                            headers=media_headers,
                            params=params,
                            timeout=(3, 8),
                        )
                        if media_resp.status_code == 200:
                            with _wa_media_negative_cache_lock:
                                _wa_media_negative_cache.pop(cache_key, None)
                            _wa_media_fetch_locks.pop(cache_key, None)
                            ct = media_resp.headers.get("Content-Type", msg_media_mime_type or "application/octet-stream")
                            return media_resp.content, ct, effective_wa_id or ""
                        logger.warning(
                            "relay-media: relay GET %s returned %s (wa_id=%r path_hint=%r); retry paused",
                            url,
                            media_resp.status_code,
                            effective_wa_id,
                            relay_path_hint[:80] if relay_path_hint else "",
                        )
                    except Exception as ex:
                        logger.warning("relay-media: relay GET %s failed: %s; retry paused", url, ex)

                _remember_missing_wa_media(cache_key)
                _wa_media_fetch_locks.pop(cache_key, None)
                raise HTTPException(404, "Media not available — reconnect WhatsApp to download")

        try:
            media_bytes, content_type, ack_wa_id = await _fetch_relay_media()
        except HTTPException:
            raise

        try:
            media_dir_path = os.path.join(DB_DIR, "whatsapp_media")
            os.makedirs(media_dir_path, exist_ok=True)
            from distr.core.integrations.whatsapp.paths import store_whatsapp_media

            dest = store_whatsapp_media(
                media_bytes, message_id=ack_wa_id or str(message_id),
                media_type=msg_media_type or 'media', mime_type=content_type,
            )
            filename = os.path.basename(dest)
            media_headers, media_params = await _get_media_auth(relay_base)
            with get_session() as upd_s:
                db_msg = upd_s.query(WhatsAppMessage).get(message_id)
                if db_msg:
                    db_msg.media_local_path = media_path_for_database(dest)
                    db_msg.media_file_length = len(media_bytes)
                    if not db_msg.media_filename:
                        db_msg.media_filename = filename
                    if not (db_msg.message_id or "").strip() and ack_wa_id:
                        db_msg.message_id = ack_wa_id
                    if db_msg.media_type in ("voice", "audio", "ptt"):
                        try:
                            from distr.core.audio.voice_cloning import transcribe_audio_file

                            transcription = transcribe_audio_file(dest)
                            if transcription:
                                prefix = "[Transcription] "
                                existing_caption = db_msg.caption or ""
                                if prefix not in existing_caption:
                                    db_msg.caption = f"{prefix}{transcription}\n\n{existing_caption}".strip()
                        except Exception as tr_err:
                            logger.warning(f"Voice transcription failed for relay media {message_id}: {tr_err}")
                    upd_s.commit()
            logger.info(f"Cached relay media for msg {message_id}")
            ack_ok = False
            if ack_wa_id:
                for _ in range(3):
                    try:
                        ack_resp = req_lib.post(
                            f"{relay_base}/messages/by-wa-id/{ack_wa_id}/processed",
                            headers=media_headers,
                            params={
                                **(media_params or {}),
                                "purge_media": "false",
                                "client_media_local_path": dest,
                            },
                            timeout=10,
                        )
                        if 200 <= int(ack_resp.status_code) < 300:
                            ack_ok = True
                            break
                    except Exception:
                        pass
                if not ack_ok:
                    logger.warning("Relay processed/purge ack failed for %s after retries", ack_wa_id)
        except Exception as e:
            logger.warning(f"Could not cache relay media: {e}")
        return Response(content=media_bytes, media_type=content_type)

    @router.post("/tickets/tickets/from-whatsapp/{message_id}")
    async def create_ticket_from_whatsapp(message_id: int, payload: dict):
        """Create a Ticket Board ticket from a WhatsApp message via shared WorkIntake."""
        with get_session() as s:
            msg = s.query(WhatsAppMessage).get(message_id)
            if not msg:
                raise HTTPException(404, "WhatsApp message not found")
            board_id = payload.get("board_id")
            if not board_id:
                raise HTTPException(400, "board_id is required")
            board = s.query(KanbanBoard).get(board_id)
            if not board:
                raise HTTPException(404, "Board not found")
            existing = s.query(KanbanTicket).filter_by(whatsapp_message_id=message_id).first()
            if existing:
                return JSONResponse({"success": True, "id": existing.id, "message": "Ticket already exists"})
            sender = msg.sender_push_name or msg.sender_phone or msg.jid_phone or "Unknown"
            sender_phone = str(msg.sender_phone or "")
            jid_phone = str(msg.jid_phone or "")
            body = (msg.text or msg.caption or "").strip()
            title_seed = body[:120] if body else (msg.media_type or "message")
            intake_text = f"Create a ticket: [WA] {sender}: {title_seed}"
            if body and body != title_seed:
                intake_text = f"{intake_text}\n\n{body}"
            attachments = []
            if msg.media_local_path:
                attachments.append({
                    "kind": str(msg.media_type or "file"),
                    "path": msg.media_local_path,
                    "name": msg.media_filename or "",
                })
        try:
            from distr.core.work_intake import WorkIntake, WorkIntakeAttachment, get_work_intake_service

            decision = get_work_intake_service().ingest(
                WorkIntake(
                    source="whatsapp",
                    user_text=intake_text,
                    board_hint=str(board_id),
                    source_user_id=sender_phone or sender,
                    source_thread_id=jid_phone,
                    source_message_id=str(message_id),
                    attachments=[
                        WorkIntakeAttachment(**item) for item in attachments
                    ],
                    metadata={
                        "whatsapp_message_id": int(message_id),
                        "ticket_title": f"[WA] {sender}: {title_seed}",
                    },
                )
            )
            if decision.ticket_id:
                with get_session() as s:
                    ticket = s.query(KanbanTicket).filter(KanbanTicket.id == int(decision.ticket_id)).first()
                    if ticket and not ticket.whatsapp_message_id:
                        ticket.whatsapp_message_id = int(message_id)
                        s.commit()
                return JSONResponse({
                    "success": True,
                    "id": decision.ticket_id,
                    "decision": decision.to_dict(),
                })
        except Exception:
            logger.exception("WhatsApp WorkIntake create failed; falling back to direct ticket create")

        with get_session() as s:
            msg = s.query(WhatsAppMessage).get(message_id)
            if not msg:
                raise HTTPException(404, "WhatsApp message not found")
            board_id = payload.get("board_id")
            board = s.query(KanbanBoard).get(board_id)
            source_lane_name = getattr(board, "agent_source_lane", None) or ""
            if not source_lane_name:
                try:
                    from distr.core.utils import load_settings_from_db

                    source_lane_name = load_settings_from_db().get("kanban_agent_source_lane") or ""
                except Exception:
                    source_lane_name = ""
            lane = None
            if source_lane_name:
                lane = s.query(KanbanLane).filter_by(board_id=board_id, name=source_lane_name).first()
            if not lane:
                lane = s.query(KanbanLane).filter_by(board_id=board_id).order_by(KanbanLane.position).first()
            if not lane:
                raise HTTPException(400, "Board has no lanes")
            sender = msg.sender_push_name or msg.sender_phone or msg.jid_phone or "Unknown"
            title = f"[WA] {sender}: {msg.text[:80]}" if msg.text else f"[WA] {sender}: {msg.media_type or 'message'}"
            if msg.caption:
                title = f"[WA] {sender}: {msg.caption[:80]}"
            desc_parts = [f"WhatsApp message from {sender}"]
            if msg.sender_phone:
                desc_parts.append(f"Phone: {msg.sender_phone}")
            if msg.text:
                desc_parts.append(f"\n{msg.text}")
            if msg.caption:
                desc_parts.append(f"Caption: {msg.caption}")
            if msg.media_type:
                desc_parts.append(f"Media: {msg.media_type}")
                if msg.media_filename:
                    desc_parts.append(f"File: {msg.media_filename}")
                if msg.media_local_path:
                    desc_parts.append(f"Path: {msg.media_local_path}")
            description = "\n".join(desc_parts)
            existing = s.query(KanbanTicket).filter_by(whatsapp_message_id=message_id).first()
            if existing:
                return JSONResponse({"success": True, "id": existing.id, "message": "Ticket already exists"})
            max_pos = max([t.position for t in lane.tickets], default=-1)
            ticket = KanbanTicket(
                lane_id=lane.id,
                title=title,
                description=description,
                priority="medium",
                complexity=infer_ticket_complexity(title, description),
                position=max_pos + 1,
                whatsapp_message_id=message_id,
                whatsapp_message_wa_id=msg.message_id,
                source_provider="whatsapp",
                source_external_id=msg.message_id,
                source_thread_id=msg.jid or msg.jid_phone,
                source_contact=sender,
                source_label="WhatsApp",
            )
            s.add(ticket)
            msg.processed = True
            msg.processed_date = datetime.utcnow()
            wa_disk = resolve_whatsapp_media_disk_path(msg.media_local_path or "")
            if wa_disk and os.path.exists(wa_disk):
                safe_name = os.path.basename(wa_disk)
                ticket_file = KanbanTicketFile(
                    ticket_id=ticket.id if ticket.id else 0,
                    filename=safe_name,
                    file_path=wa_disk,
                    description=f"WhatsApp {msg.media_type}: {safe_name}" if msg.media_type else safe_name,
                )
                s.flush()
                ticket_file.ticket_id = ticket.id
                s.add(ticket_file)
            s.flush()
            return JSONResponse({"success": True, "id": ticket.id})

    async def _broadcast_wa_ws(event_data: str):
        dead = set()
        for ws in list(_wa_ws_clients):
            try:
                await ws.send_text(event_data)
            except Exception:
                dead.add(ws)
        for ws in dead:
            _wa_ws_clients.discard(ws)

    def _hook_whatsapp_signal():
        global _wa_sse_hooked, _wa_sse_loop
        if _wa_sse_hooked:
            return
        try:
            from PySide6.QtWidgets import QApplication

            _app = QApplication.instance()
            whatsapp_manager = getattr(_app, "whatsapp_manager", None) if _app else None
            if not whatsapp_manager:
                return
            try:
                _wa_sse_loop = asyncio.get_running_loop()
            except RuntimeError:
                pass

            def _on_message_received(data: dict):
                event_data = json.dumps(
                    {
                        "type": "whatsapp_message",
                        "jid_phone": data.get("jid_phone", ""),
                        "sender_phone": data.get("sender", {}).get("phone", ""),
                        "sender_push_name": data.get("sender", {}).get("push_name", ""),
                        "text": data.get("text", ""),
                        "media_type": data.get("media", {}).get("type") if isinstance(data.get("media"), dict) else None,
                    }
                )
                def _enqueue_drop_oldest(queue_obj: asyncio.Queue, payload: str) -> None:
                    try:
                        queue_obj.put_nowait(payload)
                    except asyncio.QueueFull:
                        try:
                            queue_obj.get_nowait()
                            queue_obj.put_nowait(payload)
                        except Exception:
                            pass

                for q in list(_wa_sse_queues):
                    try:
                        if _wa_sse_loop and not _wa_sse_loop.is_closed():
                            _wa_sse_loop.call_soon_threadsafe(_enqueue_drop_oldest, q, event_data)
                        else:
                            _enqueue_drop_oldest(q, event_data)
                    except Exception:
                        if q in _wa_sse_queues:
                            _wa_sse_queues.remove(q)
                if _wa_sse_loop and not _wa_sse_loop.is_closed():
                    _wa_sse_loop.call_soon_threadsafe(lambda: asyncio.create_task(_broadcast_wa_ws(event_data)))

            whatsapp_manager.message_received.connect(_on_message_received)
            _wa_sse_hooked = True
            logger.info("WhatsApp SSE signal hook connected")
        except Exception as e:
            logger.debug(f"WhatsApp SSE hook failed: {e}")

    @router.get("/tickets/whatsapp/stream")
    async def stream_whatsapp_messages():
        """SSE endpoint for real-time WhatsApp messages."""
        _hook_whatsapp_signal()

        async def event_generator():
            q: asyncio.Queue = asyncio.Queue(maxsize=256)
            _wa_sse_queues.append(q)
            try:
                yield ": keepalive\n\n"
                while True:
                    try:
                        data = await asyncio.wait_for(q.get(), timeout=30.0)
                        yield f"event: whatsapp_message\ndata: {data}\n\n"
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
            except asyncio.CancelledError:
                pass
            finally:
                if q in _wa_sse_queues:
                    _wa_sse_queues.remove(q)

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @router.websocket("/tickets/ws/whatsapp")
    async def whatsapp_websocket(websocket: WebSocket):
        """WebSocket stream for real-time WhatsApp thread updates."""
        origin = websocket.headers.get("origin")
        if origin and not is_allowed_local_origin(origin):
            await websocket.close(code=1008, reason="Origin not allowed")
            return
        _hook_whatsapp_signal()
        await websocket.accept()
        _wa_ws_clients.add(websocket)
        try:
            while True:
                try:
                    await asyncio.wait_for(websocket.receive_text(), timeout=30.0)
                except asyncio.TimeoutError:
                    await websocket.send_text('{"type":"ping"}')
        except WebSocketDisconnect:
            pass
        except Exception:
            pass
        finally:
            _wa_ws_clients.discard(websocket)
