#!/usr/bin/env python3
"""Deterministic, offline, zero-network voice-to-action latency & frame benchmark.

Adapted from Freefall's `scripts/bench_speed.py` (MIT) for DecisionsAI:
Measures p50/p95 latencies across:
1. `instant_scroll`: zero-LLM instant command grammar + safety gate
2. `early_stt_ptt`: pre-release `EarlyTranscriber` vs post-release STT wait
3. `fast_path_search`: streaming line-by-line `#N` AX search with fast-path gate + parallel target preview
4. `busy_screen_banner`: animated banner suppression with `BusyScreenFilter`
5. `fan_noise_vad`: hands-free `EnergyVAD` noise escape under continuous room fan noise
"""

from __future__ import annotations

import argparse
import array
import asyncio
import json
import math
from pathlib import Path
import random
import statistics
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PIL import Image, ImageDraw

from distr.core.audio.early_transcriber import EarlyTranscriber
from distr.core.audio.vad_noise_escape import EnergyVAD
from distr.core.ax_elements import build_element_table
from distr.core.capture import BusyScreenFilter
from distr.core.workflow.step_executor import StepExecutorMixin


class _BenchHarness(StepExecutorMixin):
    pass


def _pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, round((len(ordered) - 1) * p)))
    return round(ordered[idx], 2)


def _tone_pcm(duration_ms: int, amp: int, rate: int = 16_000) -> bytes:
    n = int(rate * duration_ms / 1000)
    return array.array("h", (int(amp * math.sin(2.0 * math.pi * 220.0 * i / rate)) for i in range(n))).tobytes()


def run_benchmarks(runs: int = 15, seed: int = 1) -> dict[str, object]:
    rng = random.Random(seed)
    harness = _BenchHarness()

    # 1. Instant scroll latency (post-STT -> dispatched sidecar action)
    instant_ms: list[float] = []
    for _ in range(runs):
        sidecar_events: list[str] = []
        t0 = time.perf_counter()
        out = harness._run_computer_use(
            {"id": 1, "instruction": "scroll down"},
            {
                "enable_instant_commands": True,
                "mode": "dry-run",
                "pointer": [640, 400],
            },
        )
        assert out["passed"] is True
        instant_ms.append((time.perf_counter() - t0) * 1000.0)
        _ = sidecar_events

    # 2. Pre-release EarlyTranscriber post-release wait vs cold post-release wait
    early_waits_ms: list[float] = []

    async def _measure_early_once(stt_delay_s: float) -> float:
        async def fake_onnx(pcm: bytes, _rate: int) -> str:
            await asyncio.sleep(stt_delay_s)
            return "scroll down"

        et = EarlyTranscriber(transcribe_fn=fake_onnx, pause_ms=250)
        buf = bytearray()
        for _ in range(3):
            c = _tone_pcm(30, 12)
            buf.extend(c)
            et.feed(c, buf)
        for _ in range(10):
            c = _tone_pcm(30, 11000)
            buf.extend(c)
            et.feed(c, buf)
        for _ in range(10):
            c = _tone_pcm(30, 12)
            buf.extend(c)
            et.feed(c, buf)
        # Simulate remaining 90ms finger-release latency
        await asyncio.sleep(0.09)
        t_release = time.perf_counter()
        txt = await et.take()
        assert txt == "scroll down"
        return (time.perf_counter() - t_release) * 1000.0

    for _ in range(min(runs, 8)):
        jitter_stt = 0.08 * (0.9 + 0.2 * rng.random())
        early_waits_ms.append(asyncio.run(_measure_early_once(jitter_stt)))

    # 3. Streaming line-by-line #N search with fast_path + target preview before Line 2 finishes
    table = build_element_table(
        [
            {"role": "AXSearchField", "label": "Search workspace", "x": 300, "y": 80, "w": 400, "h": 32, "enabled": True},
            {"role": "AXButton", "label": "Open", "x": 720, "y": 80, "w": 80, "h": 32, "enabled": True},
        ],
        width=1280,
        height=800,
    )
    first_preview_ms: list[float] = []
    stream_total_ms: list[float] = []
    for _ in range(runs):
        preview_t: list[float] = []
        dispatched: list[tuple[str, dict]] = []
        t0 = time.perf_counter()
        res = harness.execute_streamed_computer_use_plan(
            ['press #1\n', 'type #1 "DecisionsAI"\n', 'press #2\n', 'done "searched"\n'],
            mode="background",
            element_table=table,
            target_pid=4242,
            on_target_preview=lambda _x, _y, _raw: preview_t.append((time.perf_counter() - t0) * 1000.0),
            sidecar_caller=lambda tool, params, timeout=10: dispatched.append((tool, params)) or {"ok": True},
        )
        assert res["passed"] is True
        assert len(dispatched) == 3
        first_preview_ms.append(preview_t[0])
        stream_total_ms.append((time.perf_counter() - t0) * 1000.0)

    # 4. Busy-screen animated banner frame suppression
    filt = BusyScreenFilter()
    total_frames = 12
    for step in range(total_frames):
        im = Image.new("RGB", (640, 400), (20, 28, 60))
        draw = ImageDraw.Draw(im)
        # Animated banner strictly confined to top-right box (460..620, 10..60)
        color = (249, (40 * step) % 255, 22)
        draw.rectangle((460, 10, 620, 60), fill=color)
        filt.should_send_to_model(im, ax_hash=table.content_hash)

    # 5. Fan-noise VAD endpointing success rate
    fan_endpoints_ms: list[float] = []
    fan_success = 0
    for _ in range(runs):
        vad = EnergyVAD(rate=16_000)
        for _ in range(4):
            vad.feed(_tone_pcm(30, 12))
        for _ in range(12):
            vad.feed(_tone_pcm(30, 12000))
        for chunk_i in range(1, 45):
            evs = vad.feed(_tone_pcm(30, 420))
            if any(e.kind == "end" for e in evs):
                fan_success += 1
                fan_endpoints_ms.append(chunk_i * 30.0)
                break

    return {
        "runs": runs,
        "seed": seed,
        "instant_scroll_ms": {
            "p50": _pct(instant_ms, 0.50),
            "p95": _pct(instant_ms, 0.95),
            "mean": round(statistics.mean(instant_ms), 2),
        },
        "early_stt_post_release_wait_ms": {
            "p50": _pct(early_waits_ms, 0.50),
            "p95": _pct(early_waits_ms, 0.95),
        },
        "streaming_ax_fast_path_ms": {
            "first_target_preview_p50": _pct(first_preview_ms, 0.50),
            "total_3_actions_p50": _pct(stream_total_ms, 0.50),
        },
        "busy_screen_banner": {
            "input_frames": total_frames,
            "frames_sent_to_model": filt.forwarded_frames,
            "frames_suppressed": filt.suppressed_frames,
        },
        "fan_noise_vad": {
            "endpoint_p50_ms": _pct(fan_endpoints_ms, 0.50),
            "success_rate": f"{fan_success}/{runs}",
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="DecisionsAI offline voice-to-action speed benchmark")
    parser.add_argument("--runs", type=int, default=15)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    report = run_benchmarks(runs=args.runs, seed=args.seed)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print("DecisionsAI Offline Voice-to-Action Speed Benchmark")
        print(f"  Instant command dispatch p50 / p95 : {report['instant_scroll_ms']['p50']} / {report['instant_scroll_ms']['p95']} ms (0 LLM calls)")
        print(f"  EarlyTranscriber post-release p50  : {report['early_stt_post_release_wait_ms']['p50']} ms")
        print(f"  Streaming AX fast-path 3-step p50  : {report['streaming_ax_fast_path_ms']['total_3_actions_p50']} ms")
        bs = report["busy_screen_banner"]
        print(f"  Busy-screen animated banner frames : {bs['frames_sent_to_model']}/{bs['input_frames']} sent ({bs['frames_suppressed']} suppressed)")
        fn = report["fan_noise_vad"]
        print(f"  Steady fan-noise VAD endpoint p50  : {fn['endpoint_p50_ms']} ms ({fn['success_rate']} closed)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
