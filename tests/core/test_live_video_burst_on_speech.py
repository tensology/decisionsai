"""Regression tests: a spoken question must deliver a fresh frame to the model.

Bug: on a static screen the ChangeGate heartbeat frames were skipped as
"unchanged" and the session's idle scheduler suppressed idle frames, so after
the very first frame the model received no video at all and told the user
"live video's off right now, so I can't see your screen".

Fix: speech onset (and a final user transcript) requests a video burst that
bypasses the change gate and forces the next frame out at zero extra cost.
"""

from __future__ import annotations

import asyncio
import base64
from io import BytesIO

from PIL import Image

from distr.core.agent.services.s2s.gemini_live_duplex import LiveDuplexEvent
from distr.core.capture.live_frames import LiveFrames


def _payload(color=(20, 30, 40)):
    im = Image.new("RGB", (320, 200), color)
    buf = BytesIO()
    im.save(buf, format="PNG")
    return {"data": base64.b64encode(buf.getvalue()).decode("ascii"), "secure_rects": []}


def test_live_frames_prepare_force_bypasses_change_gate():
    frames = LiveFrames()
    raw = _payload()
    first = frames.prepare(raw)
    assert first is not None
    # Static screen, inside the 2 s heartbeat → suppressed.
    assert frames.prepare(raw) is None
    # A requested burst forces the frame through the gate.
    forced = frames.prepare(raw, force=True)
    assert forced is not None and forced.size == first.size


def test_run_live_desktop_bursts_a_forced_frame_on_speech_over_a_static_screen():
    from distr.core.agent.services.s2s.desktop import run_live_desktop

    class FakeSocket:
        def __init__(self) -> None:
            self.q: asyncio.Queue = asyncio.Queue()
            self.frames: list[tuple[tuple[int, int], bool]] = []
            self.bursts = 0
            self.closed = False
            self.audio_chunks = 0

        async def connect(self) -> None:
            self.q.put_nowait(LiveDuplexEvent("created", {"interaction_id": "s-1"}))

        async def send_video_frame(self, img, *, force: bool = False) -> bool:
            self.frames.append((img.size, bool(force)))
            return True

        async def send_audio_pcm(self, _pcm: bytes) -> None:
            self.audio_chunks += 1

        async def send_tool_result(self, *_a, **_k) -> None:
            return None

        def trigger_video_burst(self) -> None:
            self.bursts += 1

        async def events(self):
            while not self.closed:
                item = await self.q.get()
                if item is None:
                    return
                yield item

        async def close(self) -> None:
            self.closed = True
            self.q.put_nowait(None)

    async def scenario():
        sock = FakeSocket()
        stop_ev = asyncio.Event()
        speech_ev = asyncio.Event()

        async def audio():
            # Silence until the driver asks for speech.
            while not speech_ev.is_set() and not stop_ev.is_set():
                yield b"\x00\x00" * 1600
                await asyncio.sleep(0.05)
            # Loud PCM16 (RMS 16384 >> 120 speech threshold) → speech onset.
            while not stop_ev.is_set():
                yield b"\x00\x40" * 1600
                await asyncio.sleep(0.05)

        async def driver():
            for _ in range(300):
                if sock.frames:
                    break
                await asyncio.sleep(0.02)
            assert len(sock.frames) == 1, "initial frame must be sent"
            # Static screen for longer than the ChangeGate heartbeat: unchanged frames
            # are skipped, so no new video reaches the model.
            await asyncio.sleep(2.3)
            assert len(sock.frames) == 1, "static screen must not re-send unchanged frames"
            assert sock.bursts == 0
            # User starts speaking → burst must push the current screen immediately.
            speech_ev.set()
            for _ in range(200):
                if len(sock.frames) >= 2:
                    break
                await asyncio.sleep(0.02)
            assert len(sock.frames) >= 2, "speech onset must deliver a fresh frame to the model"
            assert sock.frames[1][1] is True, "the speech-onset frame must be forced"
            assert sock.bursts >= 1
            assert sock.audio_chunks > 0
            stop_ev.set()

        drv = asyncio.create_task(driver())
        await asyncio.wait_for(
            run_live_desktop(
                sock,
                audio=audio(),
                capture=_payload,
                on_event=lambda _e: None,
                interval=1.0,
                stop_signal=stop_ev,
            ),
            timeout=20,
        )
        await drv

    asyncio.run(scenario())
