"""Tests for the decoupled data-only WebRTC peer (rpc + events DataChannels)."""

from __future__ import annotations

import asyncio
import json
import threading
import time

import pytest

from distr.core.integrations.telegram.webrtc_data_peer import (
    EVENTS_CHANNEL_LABEL,
    RPC_CHANNEL_LABEL,
    WebRTCDataPeer,
)


def _run_coro(coro):
    return asyncio.run(coro)


def test_webrtc_data_peer_rejects_invalid_offer():
    peer = WebRTCDataPeer(lambda msg: {"data": {"ok": True}})
    with pytest.raises(ValueError, match="Missing WebRTC data offer SDP"):
        peer.answer("", "offer", "sess-1")
    with pytest.raises(ValueError, match="Unsupported SDP type"):
        peer.answer("v=0\r\n", "answer", "sess-1")


def test_webrtc_data_peer_end_to_end_rpc_and_events():
    aiortc = pytest.importorskip("aiortc")
    RTCPeerConnection = aiortc.RTCPeerConnection
    RTCSessionDescription = aiortc.RTCSessionDescription

    rpc_calls = []

    def fake_rpc(msg):
        rpc_calls.append(msg)
        return {"data": {"status": 200, "response": {"echo": msg.get("path")}}}

    replayed_history = [
        {"type": "chat_event", "seq": 10, "data": {"event": "stream_token", "token": "hi"}},
        {"type": "remote_app_event", "seq": 11, "data": {"topic": "approvals", "count": 1}},
    ]

    peer = WebRTCDataPeer(
        fake_rpc,
        replay_handler=lambda since_seq: [e for e in replayed_history if e["seq"] > since_seq],
        ice_servers=[],
    )

    async def _exercise():
        client = RTCPeerConnection()
        rpc_ch = client.createDataChannel(RPC_CHANNEL_LABEL)
        events_ch = client.createDataChannel(EVENTS_CHANNEL_LABEL)

        rpc_open = asyncio.Event()
        events_open = asyncio.Event()
        rpc_replies = []
        rpc_reply_event = asyncio.Event()
        received_events = []
        received_binary = []
        events_got_all = asyncio.Event()

        @rpc_ch.on("open")
        def _on_rpc_open():
            rpc_open.set()

        @events_ch.on("open")
        def _on_events_open():
            events_open.set()

        @rpc_ch.on("message")
        def _on_rpc_msg(raw):
            rpc_replies.append(json.loads(raw))
            rpc_reply_event.set()

        @events_ch.on("message")
        def _on_events_msg(raw):
            if isinstance(raw, bytes):
                received_binary.append(raw)
            else:
                received_events.append(json.loads(raw))
            if len(received_events) >= 2 and len(received_binary) >= 1:
                events_got_all.set()

        offer = await client.createOffer()
        await client.setLocalDescription(offer)

        # Answer runs on WebRTCDataPeer's background loop without blocking asyncio.
        answer_payload = await asyncio.to_thread(
            peer.answer,
            client.localDescription.sdp,
            "offer",
            "sess-data-e2e",
            ice_servers=[],
        )
        assert answer_payload["success"] is True
        assert answer_payload["transport"] == "p2p_data"
        assert "m=video" not in answer_payload["sdp"]
        assert "m=audio" not in answer_payload["sdp"]

        await client.setRemoteDescription(
            RTCSessionDescription(sdp=answer_payload["sdp"], type=answer_payload["type"])
        )

        await asyncio.wait_for(asyncio.gather(rpc_open.wait(), events_open.wait()), timeout=10.0)

        # Wait briefly for server-side open callback to flip is_events_open().
        deadline = time.monotonic() + 3.0
        while not peer.is_events_open() and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        assert peer.is_events_open() is True

        # 1. Send multiplexed RPC over direct P2P DataChannel.
        rpc_ch.send(json.dumps({
            "request_id": "req-p2p-1",
            "method": "GET",
            "path": "/api/workflows/studio/boards",
        }))
        await asyncio.wait_for(rpc_reply_event.wait(), timeout=5.0)
        assert len(rpc_replies) == 1
        assert rpc_replies[0]["type"] == "rpc_response"
        assert rpc_replies[0]["request_id"] == "req-p2p-1"
        assert rpc_replies[0]["data"]["response"] == {"echo": "/api/workflows/studio/boards"}

        # 2. Request replay of missed events + push one live JSON event + one binary frame.
        events_ch.send(json.dumps({"command": "resume_events", "since_seq": 10}))
        assert peer.send_event({"type": "chat_event", "seq": 12, "data": {"event": "stream_finished"}}) is True
        assert peer.send_binary(b"\x01\x02\x03\x04") is True

        await asyncio.wait_for(events_got_all.wait(), timeout=5.0)
        seqs = {item.get("seq") for item in received_events}
        assert {11, 12}.issubset(seqs)
        assert received_binary == [b"\x01\x02\x03\x04"]

        await client.close()

    try:
        _run_coro(_exercise())
    finally:
        peer.close("sess-data-e2e")
        assert peer.is_events_open() is False


def test_webrtc_data_and_resume_events_bypass_remote_control_lock():
    from distr.core.integrations.telegram.remote_control import TelegramRemoteControlMixin

    class _Signal:
        def emit(self, *_args):
            return None

    class _Host(TelegramRemoteControlMixin):
        def __init__(self):
            self.remote_control_command_received = _Signal()
            self._remote_control_lock = threading.Lock()
            self.responses = []

        def _send_websocket_message(self, message):
            self.responses.append(message)

    host = _Host()
    host._remote_control_lock.acquire()
    try:
        host._handle_remote_control_command({
            "command": "resume_events",
            "request_id": "req-resume-1",
            "data": {"since_seq": 0},
        })
    finally:
        host._remote_control_lock.release()

    assert len(host.responses) == 1
    assert host.responses[0]["command"] == "resume_events"
    assert host.responses[0]["request_id"] == "req-resume-1"
    assert host.responses[0]["data"]["success"] is True
    assert isinstance(host.responses[0]["data"]["events"], list)
