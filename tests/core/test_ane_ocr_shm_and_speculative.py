"""Tests for Base Jump Live fast JPEG capture, SHM ANE OCR framing, AXObserver, and parallel tools."""

from __future__ import annotations

import asyncio
import base64
from io import BytesIO
from PIL import Image

from distr.core.agent.services.live.ane_grounder import AneOcrGrounder
from distr.core.agent.services.live.gemini_live_desktop import GeminiLiveDesktopSession
from distr.core.agent.services.live.scene_graph import AXObserverInvalidator, LiveSceneGraph
from distr.gui.oracle.live_runtime import _encode_live_frame_payload


def test_encode_live_frame_payload_defaults_to_capped_jpeg(monkeypatch):
    monkeypatch.delenv("DECISIONS_BASEJUMP_LOSSLESS_PNG", raising=False)
    img = Image.new("RGB", (2560, 1440), color=(30, 40, 80))
    b64, mime = _encode_live_frame_payload(img, max_width=1280, jpeg_quality=80)
    assert mime == "image/jpeg"
    decoded = Image.open(BytesIO(base64.b64decode(b64)))
    assert decoded.width == 1280
    assert decoded.height == 720


def test_encode_live_frame_payload_respects_lossless_png_override(monkeypatch):
    monkeypatch.setenv("DECISIONS_BASEJUMP_LOSSLESS_PNG", "1")
    img = Image.new("RGB", (800, 600), color=(10, 20, 30))
    b64, mime = _encode_live_frame_payload(img, max_width=1280)
    assert mime == "image/png"
    decoded = Image.open(BytesIO(base64.b64decode(b64)))
    assert decoded.size == (800, 600)


def test_ane_grounder_shm_protocol_and_fallback(monkeypatch):
    monkeypatch.setattr("distr.core.agent.services.live.ane_grounder.is_ane_grounder_available", lambda: True)
    grounder = AneOcrGrounder(sock_path="/tmp/test-nonexistent-ane.sock")
    sent_reqs = []

    def _fake_send(req, *, timeout_s=2.0):
        sent_reqs.append(dict(req))
        if req.get("op") == "ocr_shm":
            return {
                "ok": True,
                "ocr_ms": 12.4,
                "boxes": [{"text": "Submit", "confidence": 0.99, "x": 0.5, "y": 0.5, "w": 0.1, "h": 0.05}],
            }
        return None

    monkeypatch.setattr(grounder, "_send_daemon_request_locked", _fake_send)
    try:
        img = Image.new("RGB", (320, 180), color=(255, 255, 255))
        boxes, ms = grounder.scan_image(img)
        assert len(boxes) == 1
        assert boxes[0]["text"] == "Submit"
        assert ms == 12.4
        assert len(sent_reqs) == 1
        assert sent_reqs[0]["op"] == "ocr_shm"
        assert sent_reqs[0]["width"] == 320
        assert sent_reqs[0]["height"] == 180
        assert sent_reqs[0]["bytes_per_row"] == 320 * 4
    finally:
        grounder.close()


def test_ax_observer_invalidator_marks_scene_graph_dirty():
    sg = LiveSceneGraph(max_age_s=5.0)
    sg.update(owner="Chrome", window_title="Inbox", elements=())
    assert sg.get_fresh(owner="Chrome", window_title="Inbox") is not None

    inv = AXObserverInvalidator(sg)
    inv._on_ax_notification(None, None, "AXFocusedWindowChanged", None)
    assert inv.events_received == 1
    assert sg.get_fresh(owner="Chrome", window_title="Inbox") is None
    inv.detach()
    assert inv.is_active is False


def test_gemini_live_parallel_safe_tool_dispatch(monkeypatch):
    called = []

    def _fake_exec(name, args, sidecar_caller=None):
        called.append(name)
        return {"ok": True, "tool": name}

    monkeypatch.setattr("distr.core.agent.services.live.gemini_live_desktop.execute_live_desktop_tool", _fake_exec)

    class _FakeWS:
        def __init__(self):
            self.sent = []

        async def send(self, payload):
            self.sent.append(payload)

    sess = GeminiLiveDesktopSession(api_key="k")
    sess._ws = _FakeWS()
    msg = {
        "toolCall": {
            "functionCalls": [
                {"id": "1", "name": "draw_annotation", "args": {"label": "A"}},
                {"id": "2", "name": "highlight_region", "args": {"label": "B"}},
            ]
        }
    }
    asyncio.run(sess.handle_server_message(msg))
    assert set(called) == {"draw_annotation", "highlight_region"}
    assert len(sess._ws.sent) == 1
