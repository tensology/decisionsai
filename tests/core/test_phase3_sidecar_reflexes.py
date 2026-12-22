"""Phase 3 (WS-5: Go Sidecar v2 Reflexes) verification & regression suite.

Covers:
1. Live Go Sidecar binary (`sidecar/dist/decisionsai-sidecar --local`) persistent Unix Domain Socket RPC,
   health capabilities, `get_ui_state`, `await_ui_condition` immediate wakeup, auto-reconnect, and HTTP fallback.
2. Zero-copy POSIX `mmap` RGBA frame ring (`read_shm_frame_as_pil`) + double-buffer sequence wrap guard.
3. `LiveFrames.prepare` zero-copy `shm_frame` fast-path + fail-closed `secure_rects` bounds validation and
   post-attached `capture_live_screen` redaction guarantee.
4. `_apply_secure_field_mask_to_result` native pre-masked skip (`secure_masked_native=True`) vs PIL fallback.
5. Event-driven `ui_sync` pasteboard/window wakeup replacing blind 150-400 ms `time.sleep` calls.
"""

from __future__ import annotations

import base64
from io import BytesIO
import os
from pathlib import Path
import socket
import struct
import subprocess
import threading
import time
from unittest.mock import patch

from PIL import Image, ImageDraw
import pytest

from distr.core.agent.tools.input import sidecar_http as sh
from distr.core.agent.tools.input.ui_sync import (
    wait_for_file_ready,
    wait_for_pasteboard_change,
    wait_for_pasteboard_text_ready,
    wait_for_window_change,
)
from distr.core.capture.live_frames import LiveFrames, capture_live_screen

REPO_ROOT = Path(__file__).resolve().parents[2]
SIDECAR_BIN = REPO_ROOT / "sidecar" / "dist" / "decisionsai-sidecar"


def _write_test_shm_ring(
    shm_path: str,
    img: Image.Image,
    *,
    header_seq: int = 1,
    slot: int = 0,
) -> dict[str, object]:
    rgba = img.convert("RGBA")
    w, h = rgba.size
    stride = w * 4
    raw = rgba.tobytes()
    slot_cap = (len(raw) + 4095) & ~4095
    offset = sh.SHM_FRAME_HEADER_SIZE + slot * slot_cap

    hdr = bytearray(sh.SHM_FRAME_HEADER_SIZE)
    struct.pack_into(
        "<4sIQIIII",
        hdr,
        0,
        sh.SHM_FRAME_MAGIC,
        sh.SHM_FRAME_VERSION,
        header_seq,
        slot,
        w,
        h,
        stride,
    )
    struct.pack_into("<I", hdr, 32, slot_cap)

    total = sh.SHM_FRAME_HEADER_SIZE + 2 * slot_cap
    buf = bytearray(total)
    buf[: sh.SHM_FRAME_HEADER_SIZE] = hdr
    buf[offset : offset + len(raw)] = raw
    with open(shm_path, "wb") as handle:
        handle.write(buf)

    return {
        "path": shm_path,
        "seq": header_seq,
        "slot": slot,
        "offset": offset,
        "byte_length": len(raw),
        "width": w,
        "height": h,
        "stride": stride,
        "pixel_format": "RGBA",
    }


@pytest.fixture()
def live_sidecar_daemon(monkeypatch):
    """Spawn the real compiled Go sidecar binary in `--local` mode on isolated port + `/tmp` UDS/shm."""
    if not SIDECAR_BIN.is_file():
        pytest.skip(f"Compiled Go sidecar binary not found at {SIDECAR_BIN}")

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    stamp = f"{os.getpid()}-{int(time.time() * 1000000) % 100000000}"
    sock_path = f"/tmp/dai-p3-{stamp}.sock"
    shm_path = f"/tmp/dai-p3-{stamp}.shm"

    env = dict(os.environ)
    env["DECISIONSAI_SIDECAR_HTTP_PORT"] = str(port)
    env["DECISIONSAI_SIDECAR_SOCKET"] = sock_path
    env["DECISIONSAI_SIDECAR_SHM_PATH"] = shm_path

    monkeypatch.setenv("DECISIONSAI_SIDECAR_HTTP_PORT", str(port))
    monkeypatch.setenv("DECISIONSAI_SIDECAR_SOCKET", sock_path)
    monkeypatch.setenv("DECISIONSAI_SIDECAR_SHM_PATH", shm_path)
    monkeypatch.delenv("DECISIONSAI_SIDECAR_DISABLE_UDS", raising=False)

    sh.get_sidecar_uds_client().close()

    proc = subprocess.Popen(
        [str(SIDECAR_BIN), "--local"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 4.0
        ready = False
        while time.monotonic() < deadline:
            if os.path.exists(sock_path):
                h = sh.sidecar_health(timeout=0.5)
                if h and h.get("ok"):
                    ready = True
                    break
            time.sleep(0.02)
        assert ready, f"Go sidecar failed to start on {sock_path}"
        yield {"port": port, "sock_path": sock_path, "shm_path": shm_path, "proc": proc}
    finally:
        sh.get_sidecar_uds_client().close()
        sh.close_shm_reader_cache()
        proc.terminate()
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=1.0)
        for p in (sock_path, shm_path):
            try:
                os.unlink(p)
            except OSError:
                pass


def test_live_go_sidecar_uds_rpc_health_and_reconnect(live_sidecar_daemon, monkeypatch):
    health = sh.sidecar_health(timeout=1.0)
    assert health is not None
    assert health["ok"] is True
    assert health["unix_socket"] == live_sidecar_daemon["sock_path"]
    assert "uds_rpc" in health["capabilities"]
    assert "shm_frame_ring" in health["capabilities"]
    assert "ui_event_sync" in health["capabilities"]
    assert "get_ui_state" in health["tools"]
    assert "await_ui_condition" in health["tools"]
    assert "get_cached_ax_tree" in health["tools"]

    # Prove call_sidecar_tool executes over UDS without touching HTTP session
    with patch.object(sh, "_get_http_session", side_effect=AssertionError("HTTP should not be used when UDS is active")):
        state = sh.call_sidecar_tool("get_ui_state", {}, timeout=2.0)
        assert isinstance(state["ui_gen"], int)

        # Force close the underlying socket to verify transparent reconnect on next call
        uds_cli = sh.get_sidecar_uds_client()
        assert uds_cli._sock is not None
        uds_cli._sock.close()
        sys_info = sh.call_sidecar_tool("get_system_info", {}, timeout=2.0)
        assert sys_info["os"] == "darwin"

    # Verify HTTP fallback still works seamlessly when UDS is disabled via env var
    monkeypatch.setenv("DECISIONSAI_SIDECAR_DISABLE_UDS", "1")
    fallback_state = sh.call_sidecar_tool("get_ui_state", {}, timeout=2.0)
    assert isinstance(fallback_state["ui_gen"], int)


def test_live_go_sidecar_await_ui_condition_roundtrip_without_touching_host_input(live_sidecar_daemon):
    initial = sh.call_sidecar_tool("get_ui_state", {}, timeout=1.0)
    start_gen = int(initial["ui_gen"])

    second_client = sh.SidecarUnixClient()
    try:
        t0 = time.perf_counter()
        wake_result = second_client.call_tool(
            "await_ui_condition",
            {"kind": "ui_change", "since_ui_gen": start_gen, "timeout_ms": 60},
            timeout=2.0,
            sock_path=live_sidecar_daemon["sock_path"],
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
    finally:
        second_client.close()

    assert wake_result["satisfied"] is False
    assert wake_result["ui_gen"] == start_gen
    assert 45.0 <= elapsed_ms < 400.0


def test_shm_frame_zero_copy_read_and_wrap_protection():
    shm_path = f"/tmp/dai-test-shm-{os.getpid()}-{int(time.time() * 1000)}.shm"
    try:
        im = Image.new("RGBA", (64, 48), (12, 140, 220, 255))
        ImageDraw.Draw(im).rectangle((10, 10, 29, 25), fill=(0, 0, 0, 255))
        meta = _write_test_shm_ring(shm_path, im, header_seq=5, slot=1)

        loaded = sh.read_shm_frame_as_pil(meta)
        assert loaded is not None
        assert loaded.size == (64, 48)
        assert loaded.getpixel((15, 15)) == (0, 0, 0, 255)
        assert loaded.getpixel((2, 2)) == (12, 140, 220, 255)

        # If writer advanced by +1 frame (into the other slot of the double buffer), slot 1 is still valid
        meta_prev_ok = {**meta, "seq": 4}
        assert sh.read_shm_frame_as_pil(meta_prev_ok) is not None

        # If writer advanced by >=2 frames (wrapping back onto our slot), reader drops torn frame safely
        meta_wrapped = {**meta, "seq": 3}
        assert sh.read_shm_frame_as_pil(meta_wrapped) is None
    finally:
        sh.close_shm_reader_cache()
        try:
            os.unlink(shm_path)
        except OSError:
            pass


def test_live_frames_shm_zero_copy_and_fail_closed_secure_rects():
    shm_path = f"/tmp/dai-test-lf-{os.getpid()}-{int(time.time() * 1000)}.shm"
    try:
        # 1. Pre-masked native shm frame without any Base64 `data` field
        im = Image.new("RGBA", (200, 120), (240, 240, 240, 255))
        ImageDraw.Draw(im).rectangle((20, 20, 79, 49), fill=(0, 0, 0, 255))
        meta = _write_test_shm_ring(shm_path, im, header_seq=1, slot=0)

        lf = LiveFrames()
        out = lf.prepare(
            {
                "transport": "shm",
                "shm_frame": meta,
                "secure_masked_native": True,
                "secure_fields_masked": 1,
                "secure_rects": [[20, 20, 60, 30]],
            }
        )
        assert out is not None
        assert out.getpixel((30, 30)) == (0, 0, 0)
        assert out.getpixel((5, 5)) == (240, 240, 240)

        # 2. Out-of-bounds secure_rects MUST still fail closed (return None) even on shm fast-path
        lf_bad = LiveFrames()
        assert (
            lf_bad.prepare(
                {
                    "transport": "shm",
                    "shm_frame": meta,
                    "secure_masked_native": True,
                    "secure_fields_masked": 1,
                    "secure_rects": [[500, 500, 40, 20]],
                }
            )
            is None
        )

        # 3. capture_live_screen post-attached secure_rects MUST still be blacked out even when
        #    capture_screen returned secure_masked_native=True with 0 rects known at capture time!
        unmasked = Image.new("RGBA", (200, 120), (255, 255, 255, 255))
        meta_unmasked = _write_test_shm_ring(shm_path, unmasked, header_seq=2, slot=1)
        sh.close_shm_reader_cache()

        captured = capture_live_screen(
            lambda _res: [[40, 30, 50, 25]],
            caller=lambda _tool, _params, timeout=5: {
                "transport": "shm",
                "shm_frame": meta_unmasked,
                "secure_masked_native": True,
                "secure_fields_masked": 0,
            },
        )
        assert captured.get("secure_rects_post_attached") is True
        lf_post = LiveFrames()
        redacted = lf_post.prepare(captured)
        assert redacted is not None
        assert redacted.getpixel((55, 40)) == (0, 0, 0)
        assert redacted.getpixel((10, 10)) == (255, 255, 255)
    finally:
        sh.close_shm_reader_cache()
        try:
            os.unlink(shm_path)
        except OSError:
            pass


def test_apply_secure_field_mask_skips_double_png_when_masked_natively():
    im = Image.new("RGB", (40, 30), (0, 0, 0))
    buf = BytesIO()
    im.save(buf, format="PNG")
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")

    payload = {
        "type": "screenshot",
        "mime_type": "image/png",
        "data": b64,
        "secure_masked_native": True,
        "secure_fields_masked": 1,
    }
    with patch("PIL.Image.open", side_effect=AssertionError("PIL decode must be skipped when natively masked")):
        out = sh._apply_secure_field_mask_to_result(
            "capture_screen",
            {"secure_rects": [[5, 5, 10, 10]]},
            payload,
        )
    assert out is payload


def test_ui_sync_event_driven_pasteboard_and_window_wakeups(tmp_path):
    # 1. Pasteboard change wakes in ~6-15 ms instead of sleeping 300 ms
    clip_box = {"count": 10}

    def _bump():
        time.sleep(0.008)
        clip_box["count"] = 11

    with patch("distr.core.agent.tools.input.ui_sync.get_pasteboard_change_count", side_effect=lambda: clip_box["count"]):
        th = threading.Thread(target=_bump, daemon=True)
        t0 = time.perf_counter()
        th.start()
        changed = wait_for_pasteboard_change(10, timeout_s=0.30, poll_s=0.003)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        th.join(timeout=0.2)

    assert changed is True
    assert elapsed_ms < 80.0

    # 2. Already-verified pasteboard text returns in <2 ms (0 sleep before Cmd+V)
    t0 = time.perf_counter()
    ready = wait_for_pasteboard_text_ready(
        "summary text",
        get_text_fn=lambda: "summary text",
        already_verified=True,
        timeout_s=0.20,
    )
    assert ready is True
    assert (time.perf_counter() - t0) * 1000.0 < 5.0

    # 3. Window signature change wakes immediately on intra-app Cmd+` window cycle
    win_box = {"sig": (4242, 1001)}

    def _cycle_win():
        time.sleep(0.010)
        win_box["sig"] = (4242, 1002)

    with patch("distr.core.agent.tools.input.ui_sync.get_active_window_signature", side_effect=lambda: win_box["sig"]):
        th2 = threading.Thread(target=_cycle_win, daemon=True)
        t0 = time.perf_counter()
        th2.start()
        switched = wait_for_window_change((4242, 1001), timeout_s=0.35, poll_s=0.004)
        win_elapsed_ms = (time.perf_counter() - t0) * 1000.0
        th2.join(timeout=0.2)

    assert switched is True
    assert win_elapsed_ms < 90.0

    # 4. File readiness check returns immediately on non-empty screenshot output
    shot_file = tmp_path / "region.png"
    shot_file.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
    t0 = time.perf_counter()
    assert wait_for_file_ready(str(shot_file)) is True
    assert (time.perf_counter() - t0) * 1000.0 < 5.0
