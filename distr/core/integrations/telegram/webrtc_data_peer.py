"""Standalone, always-on data-only WebRTC peer for the Remote app.

Decoupled from ``webrtc_screen.py`` so direct P2P DataChannels (``rpc`` and
``events``) work in App View, Computer View, and alongside WHIP SFU video
sessions without requiring Screen Recording permission or media tracks.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Optional

from distr.core.integrations.telegram.webrtc_screen import (
    ICE_GATHER_TIMEOUT_SECONDS,
    OFFER_TIMEOUT_SECONDS,
    STUN_URLS,
    _rtc_ice_servers,
    is_benign_ice_close,
    webrtc_loop_exception_handler,
)

logger = logging.getLogger(__name__)

RPC_CHANNEL_LABEL = "rpc"
EVENTS_CHANNEL_LABEL = "events"
MAX_BUFFERED_EVENTS_BYTES = 512 * 1024


class WebRTCDataPeer:
    """Manage one data-only WebRTC peer connection for multiplexed RPC and events."""

    def __init__(
        self,
        rpc_handler: Callable[[dict[str, Any]], dict[str, Any]],
        *,
        replay_handler: Optional[Callable[[int], list[dict[str, Any]]]] = None,
        ice_servers: Optional[list] = None,
        max_rpc_workers: int = 8,
    ) -> None:
        self._rpc_handler = rpc_handler
        self._replay_handler = replay_handler
        self._ice_servers = ice_servers if ice_servers is not None else [{"urls": u} for u in STUN_URLS]
        self._executor = ThreadPoolExecutor(
            max_workers=max(2, int(max_rpc_workers)),
            thread_name_prefix="webrtc-rpc",
        )
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._start_lock = threading.Lock()
        self._session_id: Optional[str] = None
        self._pc = None
        self._rpc_channel = None
        self._events_channel = None
        self._events_open = False

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._start_lock:
            if self._loop is not None and self._loop.is_running():
                return self._loop
            loop = asyncio.new_event_loop()
            loop.set_exception_handler(webrtc_loop_exception_handler)
            ready = threading.Event()

            def _run() -> None:
                asyncio.set_event_loop(loop)
                ready.set()
                loop.run_forever()

            thread = threading.Thread(target=_run, name="webrtc-data-peer", daemon=True)
            thread.start()
            ready.wait(timeout=5.0)
            self._loop = loop
            self._thread = thread
            return loop

    def is_events_open(self) -> bool:
        """True when a direct P2P ``events`` DataChannel is currently open."""
        ch = self._events_channel
        return bool(self._events_open and ch is not None and getattr(ch, "readyState", "") == "open")

    def send_event(self, payload: dict[str, Any]) -> bool:
        """Send one JSON event envelope directly over the ``events`` DataChannel."""
        if not self.is_events_open() or self._loop is None or not self._loop.is_running():
            return False
        try:
            encoded = json.dumps(payload)
        except (TypeError, ValueError):
            return False

        def _do_send() -> None:
            ch = self._events_channel
            if ch is None or getattr(ch, "readyState", "") != "open":
                self._events_open = False
                return
            if getattr(ch, "bufferedAmount", 0) > MAX_BUFFERED_EVENTS_BYTES:
                return
            try:
                ch.send(encoded)
            except Exception as exc:
                logger.debug("WebRTC data peer send_event failed: %s", exc)

        try:
            self._loop.call_soon_threadsafe(_do_send)
            return True
        except RuntimeError:
            return False

    def send_binary(self, data: bytes) -> bool:
        """Send one binary frame (e.g. live PCM audio) over the ``events`` DataChannel."""
        if not self.is_events_open() or self._loop is None or not self._loop.is_running():
            return False
        raw = bytes(data)

        def _do_send() -> None:
            ch = self._events_channel
            if ch is None or getattr(ch, "readyState", "") != "open":
                self._events_open = False
                return
            if getattr(ch, "bufferedAmount", 0) > MAX_BUFFERED_EVENTS_BYTES:
                return
            try:
                ch.send(raw)
            except Exception as exc:
                logger.debug("WebRTC data peer send_binary failed: %s", exc)

        try:
            self._loop.call_soon_threadsafe(_do_send)
            return True
        except RuntimeError:
            return False

    def answer(
        self,
        offer_sdp: str,
        offer_type: str = "offer",
        session_id: str = "",
        *,
        ice_servers: Optional[list] = None,
    ) -> dict[str, Any]:
        """Synchronously answer a browser data-only SDP offer."""
        if not isinstance(offer_sdp, str) or not offer_sdp.strip():
            raise ValueError("Missing WebRTC data offer SDP")
        if offer_type and offer_type != "offer":
            raise ValueError(f"Unsupported SDP type: {offer_type}")
        loop = self._ensure_loop()
        sid = str(session_id or f"data-{int(time.time() * 1000)}")
        fut = asyncio.run_coroutine_threadsafe(
            self._answer_async(offer_sdp, sid, ice_servers=ice_servers),
            loop,
        )
        return fut.result(timeout=OFFER_TIMEOUT_SECONDS)

    def close(self, session_id: Optional[str] = None) -> bool:
        """Close the active data peer session (optionally only if session_id matches)."""
        if self._loop is None or not self._loop.is_running():
            return False
        fut = asyncio.run_coroutine_threadsafe(self._close_async(session_id), self._loop)
        try:
            return bool(fut.result(timeout=5.0))
        except Exception:
            return False

    async def _close_async(self, session_id: Optional[str] = None) -> bool:
        if session_id and self._session_id and session_id != self._session_id:
            return False
        pc = self._pc
        old_sid = self._session_id
        self._pc = None
        self._session_id = None
        self._rpc_channel = None
        self._events_channel = None
        self._events_open = False
        if pc is None:
            return False
        try:
            await pc.close()
        except Exception as exc:
            if not is_benign_ice_close(exc):
                logger.debug("WebRTC data peer close error: %s", exc)
        logger.info("WebRTC data peer session %s closed", (old_sid or "")[:12])
        return True

    async def _wait_ice_complete(self, pc) -> None:
        if pc.iceGatheringState == "complete":
            return
        done = asyncio.Event()

        @pc.on("icegatheringstatechange")
        def _on_gather():
            if pc.iceGatheringState == "complete":
                done.set()

        try:
            await asyncio.wait_for(done.wait(), timeout=ICE_GATHER_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            pass

    async def _answer_async(
        self,
        offer_sdp: str,
        session_id: str,
        *,
        ice_servers: Optional[list] = None,
    ) -> dict[str, Any]:
        from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription

        started_at = time.monotonic()
        await self._close_async()

        config = RTCConfiguration(
            iceServers=_rtc_ice_servers(ice_servers if ice_servers is not None else self._ice_servers)
        )
        pc = RTCPeerConnection(configuration=config)
        self._pc = pc
        self._session_id = session_id

        @pc.on("connectionstatechange")
        async def _on_state():
            state = pc.connectionState
            logger.info("WebRTC data peer %s: %s", session_id[:12], state)
            if state in ("failed", "closed", "disconnected"):
                if state in ("failed", "closed"):
                    await self._close_async(session_id)
                else:
                    self._events_open = False

        @pc.on("datachannel")
        def _on_datachannel(channel):
            label = str(getattr(channel, "label", "") or "")
            if label == RPC_CHANNEL_LABEL:
                self._attach_rpc_channel(channel)
            elif label == EVENTS_CHANNEL_LABEL:
                self._attach_events_channel(channel)
            else:
                logger.debug("WebRTC data peer ignored unknown channel: %s", label)

        try:
            await pc.setRemoteDescription(RTCSessionDescription(sdp=offer_sdp, type="offer"))
            answer = await pc.createAnswer()
            await pc.setLocalDescription(answer)
            await self._wait_ice_complete(pc)
        except Exception:
            await self._close_async(session_id)
            raise

        logger.info(
            "WebRTC data peer %s answered in %.0fms",
            session_id[:12],
            (time.monotonic() - started_at) * 1000,
        )
        return {
            "success": True,
            "sdp": pc.localDescription.sdp,
            "type": pc.localDescription.type,
            "transport": "p2p_data",
            "session_id": session_id,
            "channels": [RPC_CHANNEL_LABEL, EVENTS_CHANNEL_LABEL],
        }

    def _attach_rpc_channel(self, channel) -> None:
        self._rpc_channel = channel

        @channel.on("message")
        def _on_rpc_message(raw):
            if not isinstance(raw, (str, bytes)):
                return
            try:
                text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
                msg = json.loads(text)
            except (UnicodeDecodeError, ValueError):
                return
            if not isinstance(msg, dict):
                return
            request_id = msg.get("request_id")
            loop = asyncio.get_running_loop()

            async def _run_rpc():
                try:
                    result = await loop.run_in_executor(self._executor, self._rpc_handler, msg)
                    reply = {
                        "type": "rpc_response",
                        "request_id": request_id,
                        **(result if isinstance(result, dict) else {"data": result}),
                    }
                except Exception as exc:
                    reply = {
                        "type": "rpc_response",
                        "request_id": request_id,
                        "error": str(exc),
                        "data": {},
                    }
                if getattr(channel, "readyState", "") == "open":
                    try:
                        channel.send(json.dumps(reply))
                    except Exception as send_exc:
                        logger.debug("WebRTC rpc response send failed: %s", send_exc)

            asyncio.create_task(_run_rpc())

    def _attach_events_channel(self, channel) -> None:
        self._events_channel = channel
        self._events_open = getattr(channel, "readyState", "") == "open"

        @channel.on("open")
        def _on_open():
            if self._events_channel is channel:
                self._events_open = True

        @channel.on("close")
        def _on_close():
            if self._events_channel is channel:
                self._events_open = False

        @channel.on("message")
        def _on_events_control(raw):
            if not isinstance(raw, (str, bytes)):
                return
            try:
                text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
                msg = json.loads(text)
            except (UnicodeDecodeError, ValueError):
                return
            if not isinstance(msg, dict) or msg.get("command") != "resume_events":
                return
            if not callable(self._replay_handler):
                return
            try:
                since_seq = int(msg.get("since_seq") or 0)
            except (TypeError, ValueError):
                since_seq = 0
            for item in self._replay_handler(since_seq):
                if getattr(channel, "readyState", "") != "open":
                    break
                try:
                    channel.send(json.dumps(item))
                except Exception:
                    break
