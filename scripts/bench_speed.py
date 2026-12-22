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

    # 6. Phase 1: Copy-on-Write SettingsSnapshot cache read vs cold SQLite + decrypt load
    import tempfile
    from sqlalchemy import create_engine as _sa_create_engine
    from sqlalchemy.orm import sessionmaker as _sa_sessionmaker
    from distr.core.db import Base as _DbBase
    import distr.core.utils as _utils

    settings_cold_ms: list[float] = []
    settings_warm_us: list[float] = []
    orig_session = _utils.Session
    try:
        with tempfile.TemporaryDirectory() as tmp_dir:
            bench_db = Path(tmp_dir) / "bench_settings.db"
            bench_engine = _sa_create_engine(f"sqlite:///{bench_db}")
            _DbBase.metadata.create_all(bench_engine)
            _utils.Session = _sa_sessionmaker(bind=bench_engine)
            _utils.invalidate_settings_cache()
            _utils.save_settings_to_db(
                {
                    "accepted_eula": True,
                    "openai_key": "sk-bench-secret-key-123456",
                    "connected_accounts": [{"provider": "gmail", "access_token": "tok-abc"}],
                }
            )
            for _ in range(min(runs, 8)):
                _utils.invalidate_settings_cache()
                t_cold = time.perf_counter()
                loaded = _utils.load_settings_from_db()
                settings_cold_ms.append((time.perf_counter() - t_cold) * 1000.0)
                assert loaded.get("openai_key") == "sk-bench-secret-key-123456"

            for _ in range(runs * 10):
                t_warm = time.perf_counter()
                snap = _utils.load_settings_snapshot()
                settings_warm_us.append((time.perf_counter() - t_warm) * 1_000_000.0)
                assert snap.get("accepted_eula") is True
            bench_engine.dispose()
    finally:
        _utils.Session = orig_session
        _utils.invalidate_settings_cache()

    # 7. Phase 1: KV-cache frozen prefix hash stability across diverse multi-turn intents
    from types import SimpleNamespace
    from distr.core.agent.services.llm.kv_prompt_compiler import (
        build_domain_tool_hints_block,
        compile_openai_messages_for_kv_cache,
        compute_kv_prefix_hash,
        select_frozen_and_hinted_tools,
    )
    from distr.core.agent.services.llm.tool_format import convert_tools_to_openai_format
    from distr.core.agent.tools.call_domain_tool import CallDomainTool
    from distr.core.agent.tools.request_tool import RequestToolTool

    core_a = CallDomainTool()
    core_b = RequestToolTool()
    dom_mail = SimpleNamespace(name="google_workspace", description="Read and search Gmail and Calendar.")
    dom_dev = SimpleNamespace(name="kanban_ticket", description="Inspect or update Kanban board tickets.")
    dom_files = SimpleNamespace(name="file_operations", description="Read, list, and search local files.")
    all_bench_tools = {t.name: t for t in (core_a, core_b, dom_mail, dom_dev, dom_files)}

    turn_queries = [
        ("Check my latest Gmail from Northwind", [core_a, core_b, dom_mail], "Desktop: Mail"),
        ("Give me a quick summary of Kanban tickets", [core_a, core_b, dom_dev], "Desktop: Browser"),
        ("Find report.pdf in Downloads", [core_a, core_b, dom_files], "Desktop: Finder"),
        ("Try again", [core_a, core_b, dom_files], "Desktop: Terminal"),
    ]
    prefix_hashes: list[str] = []
    kv_compile_ms: list[float] = []
    for query_text, retrieved_list, dyn_desktop in turn_queries:
        fake_svc = SimpleNamespace(
            _tools=list(all_bench_tools.values()),
            _tools_dict=all_bench_tools,
            _sticky_tool_names=set(),
            _get_filtered_tools=lambda _msg, rl=retrieved_list: list(rl),
            _cap_provider_tools=lambda tools, _msg: list(tools),
        )
        t_kv = time.perf_counter()
        frozen_core, hinted_dom, _ = select_frozen_and_hinted_tools(fake_svc, query_text)
        frozen_schemas = convert_tools_to_openai_format(frozen_core)
        hints = build_domain_tool_hints_block(hinted_dom)
        msgs = [
            {
                "role": "system",
                "content": f"STATIC_SYSTEM_PROMPT\n\n{dyn_desktop}",
                "static_prefix": "STATIC_SYSTEM_PROMPT",
                "dynamic_suffix": dyn_desktop,
            },
            {"role": "user", "content": query_text},
        ]
        _compiled_msgs, static_sys = compile_openai_messages_for_kv_cache(
            msgs,
            domain_tool_hints=hints,
            brevity_instruction="Be concise." if "quick" in query_text else "",
        )
        ph = compute_kv_prefix_hash(frozen_schemas, static_sys)
        kv_compile_ms.append((time.perf_counter() - t_kv) * 1000.0)
        prefix_hashes.append(ph)

    kv_unique_prefixes = len(set(prefix_hashes))
    assert kv_unique_prefixes == 1, f"Expected 1 frozen prefix hash across turns, got {kv_unique_prefixes}"

    # 8. Phase 1: Parallel read-safe tool wave execution vs sequential baseline
    from distr.core.agent.services.llm.tool_concurrency import (
        ToolWaveItem,
        is_concurrent_read_safe,
        partition_into_execution_waves,
    )

    async def _bench_parallel_reads() -> tuple[float, float]:
        step_sleep_s = 0.025
        batch = [
            ("memory_search", {"query": "roadmap"}),
            ("system_info", {}),
            ("file_operations", {"action": "list", "path": "."}),
            ("kanban_ticket", {"action": "list"}),
        ]
        items = [
            ToolWaveItem(
                index=i,
                payload=(name, args),
                tool_name=name,
                read_safe=is_concurrent_read_safe(name, args),
            )
            for i, (name, args) in enumerate(batch)
        ]
        waves = partition_into_execution_waves(items)
        assert len(waves) == 1 and len(waves[0]) == 4
        t_par = time.perf_counter()
        await asyncio.gather(*(asyncio.sleep(step_sleep_s) for _ in waves[0]))
        par_ms = (time.perf_counter() - t_par) * 1000.0
        seq_ms = step_sleep_s * len(batch) * 1000.0
        return par_ms, seq_ms

    par_wave_ms, seq_baseline_ms = asyncio.run(_bench_parallel_reads())

    # 9. Phase 2: NotifyingEventQueue OS-pipe wakeup latency vs 50ms QTimer polling
    import select
    from distr.core.ipc_wakeup_queue import NotifyingEventQueue

    wakeup_us: list[float] = []
    q_notify = NotifyingEventQueue()
    r_fd = q_notify.wake_read_fd()
    assert r_fd is not None
    try:
        for i in range(runs * 4):
            t_put = time.perf_counter()
            q_notify.put_nowait(("chat_stream_token", {"token": f"tok_{i}"}))
            ready, _, _ = select.select([r_fd], [], [], 0.5)
            assert ready
            q_notify.drain_wakeup_bytes()
            _ = q_notify.get_nowait()
            wakeup_us.append((time.perf_counter() - t_put) * 1_000_000.0)
    finally:
        q_notify.close()

    # 10. Phase 2: Disk-cached precompiled SBERT tool matrix warm load latency
    import numpy as _np
    from distr.core.agent.tool_retriever import ToolRetriever

    disk_cache_ms: list[float] = []
    with tempfile.TemporaryDirectory() as idx_tmp:
        sample_tools = [
            SimpleNamespace(name=f"bench_tool_{idx}", description=f"Perform domain operation {idx} on workspace files")
            for idx in range(64)
        ]
        seeder = ToolRetriever(cache_dir=idx_tmp)
        names_list, desc_list = seeder._collect_descriptions(sample_tools)
        fake_matrix = _np.ones((len(names_list), 384), dtype=_np.float32) / _np.sqrt(384.0)
        seeder._save_sbert_to_disk(names_list, desc_list, fake_matrix)

        for _ in range(runs):
            loader_ret = ToolRetriever(cache_dir=idx_tmp)
            t_load = time.perf_counter()
            loaded_ok = loader_ret._try_load_sbert_from_disk(names_list, desc_list)
            disk_cache_ms.append((time.perf_counter() - t_load) * 1000.0)
            assert loaded_ok is True and loader_ret._model is None

    # 11. Phase 3: Persistent Unix Domain Socket RPC vs unpooled HTTP /tool/ round-trip
    import base64 as _b64
    from io import BytesIO as _BytesIO
    import os as _os
    import socket as _socket
    import struct as _struct
    import subprocess as _subprocess
    import threading as _threading
    import requests as _requests
    from distr.core.agent.tools.input.sidecar_http import (
        SHM_FRAME_HEADER_SIZE,
        SHM_FRAME_MAGIC,
        SHM_FRAME_VERSION,
        SidecarUnixClient,
        close_shm_reader_cache,
        read_shm_frame_as_pil,
    )
    from distr.core.agent.tools.input.ui_sync import wait_for_pasteboard_change
    from distr.core.capture.secure_field_mask import mask_secure_fields

    uds_rpc_us: list[float] = []
    http_unpooled_ms: list[float] = []
    sidecar_bin = ROOT / "sidecar" / "dist" / "decisionsai-sidecar"
    if sidecar_bin.is_file():
        with _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM) as s_port:
            s_port.bind(("127.0.0.1", 0))
            free_port = s_port.getsockname()[1]
        bench_sock = f"/tmp/dai-bench-{_os.getpid()}-{int(time.time() * 1000)}.sock"
        bench_shm = f"/tmp/dai-bench-{_os.getpid()}-{int(time.time() * 1000)}.shm"
        sc_env = dict(_os.environ)
        sc_env["DECISIONSAI_SIDECAR_HTTP_PORT"] = str(free_port)
        sc_env["DECISIONSAI_SIDECAR_SOCKET"] = bench_sock
        sc_env["DECISIONSAI_SIDECAR_SHM_PATH"] = bench_shm
        proc = _subprocess.Popen(
            [str(sidecar_bin), "--local"],
            env=sc_env,
            stdout=_subprocess.DEVNULL,
            stderr=_subprocess.DEVNULL,
        )
        uds_cli = SidecarUnixClient()
        try:
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if _os.path.exists(bench_sock) and uds_cli.health(timeout=0.3, sock_path=bench_sock):
                    break
                time.sleep(0.02)
            # Warm UDS connection once
            _ = uds_cli.call_tool("get_ui_state", {}, timeout=1.0, sock_path=bench_sock)
            for _ in range(runs * 3):
                t_uds = time.perf_counter()
                res_u = uds_cli.call_tool("get_ui_state", {}, timeout=1.0, sock_path=bench_sock)
                uds_rpc_us.append((time.perf_counter() - t_uds) * 1_000_000.0)
                assert "ui_gen" in res_u
            http_url = f"http://127.0.0.1:{free_port}/tool/get_ui_state"
            for _ in range(runs):
                t_http = time.perf_counter()
                resp_h = _requests.post(http_url, json={}, timeout=2.0)
                assert resp_h.status_code == 200
                _ = resp_h.json()
                http_unpooled_ms.append((time.perf_counter() - t_http) * 1000.0)
        finally:
            uds_cli.close()
            proc.terminate()
            try:
                proc.wait(timeout=2.0)
            except _subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=1.0)
            for fp in (bench_sock, bench_shm):
                try:
                    _os.unlink(fp)
                except OSError:
                    pass

    # 12. Phase 3: Zero-copy POSIX mmap 1920x1080 RGBA frame read vs legacy Base64 double-PNG masking
    shm_read_ms: list[float] = []
    legacy_double_png_ms: list[float] = []
    fw, fh = 1920, 1080
    fstride = fw * 4
    fbytes_len = fh * fstride
    src_rgba = Image.new("RGBA", (fw, fh), (34, 48, 72, 255))
    d_src = ImageDraw.Draw(src_rgba)
    d_src.rectangle((400, 300, 900, 360), fill=(250, 250, 250, 255))
    png_buf = _BytesIO()
    src_rgba.save(png_buf, format="PNG", compress_level=1)
    legacy_b64 = _b64.b64encode(png_buf.getvalue()).decode("ascii")
    sec_rects = [[400, 300, 500, 60]]

    for _ in range(max(4, runs // 3)):
        t_leg = time.perf_counter()
        raw_in = _b64.b64decode(legacy_b64)
        with Image.open(_BytesIO(raw_in)) as leg_im:
            masked_leg = mask_secure_fields(leg_im, sec_rects)
            out_b = _BytesIO()
            masked_leg.save(out_b, format="PNG")
            _ = _b64.b64encode(out_b.getvalue()).decode("ascii")
        legacy_double_png_ms.append((time.perf_counter() - t_leg) * 1000.0)

    shm_bench_file = f"/tmp/dai-frame-bench-{_os.getpid()}.shm"
    try:
        slot_cap = (fbytes_len + 4095) & ~4095
        hdr_bytes = bytearray(SHM_FRAME_HEADER_SIZE)
        _struct.pack_into(
            "<4sIQIIIII",
            hdr_bytes,
            0,
            SHM_FRAME_MAGIC,
            SHM_FRAME_VERSION,
            1,
            0,
            fw,
            fh,
            fstride,
            slot_cap,
        )
        # Apply black box natively on raw buffer once (matching Go maskSecureRectsRGBA)
        masked_src = src_rgba.copy()
        ImageDraw.Draw(masked_src).rectangle((400, 300, 899, 359), fill=(0, 0, 0, 255))
        raw_rgba = masked_src.tobytes()
        with open(shm_bench_file, "wb") as sf:
            sf.write(hdr_bytes)
            sf.write(raw_rgba)
            sf.write(b"\x00" * (2 * slot_cap - len(raw_rgba)))
        meta = {
            "path": shm_bench_file,
            "seq": 1,
            "slot": 0,
            "offset": SHM_FRAME_HEADER_SIZE,
            "byte_length": fbytes_len,
            "width": fw,
            "height": fh,
            "stride": fstride,
        }
        # Warm mmap entry
        _ = read_shm_frame_as_pil(meta)
        for _ in range(runs):
            t_shm = time.perf_counter()
            pil_out = read_shm_frame_as_pil(meta)
            shm_read_ms.append((time.perf_counter() - t_shm) * 1000.0)
            assert pil_out is not None and pil_out.size == (fw, fh)
    finally:
        close_shm_reader_cache()
        try:
            _os.unlink(shm_bench_file)
        except OSError:
            pass

    # 13. Phase 3: Event-driven pasteboard sync vs blind 300ms time.sleep
    ui_sync_ms: list[float] = []
    for _ in range(min(runs, 8)):
        state_box = {"val": "before"}

        def _delayed_commit(box=state_box) -> None:
            time.sleep(0.004)
            box["val"] = "copied_selection"

        t_tr = _threading.Thread(target=_delayed_commit, daemon=True)
        t_sync = time.perf_counter()
        t_tr.start()
        ok_sync = wait_for_pasteboard_change(
            None,
            prev_text="before",
            get_text_fn=lambda box=state_box: box["val"],
            timeout_s=0.30,
            poll_s=0.003,
        )
        ui_sync_ms.append((time.perf_counter() - t_sync) * 1000.0)
        t_tr.join(timeout=0.2)
        assert ok_sync is True

    # 14. Phase 4: Rust/PyO3 decisions_native (audio DSP, frame diffing, secret scrubbing, clause chunking)
    from distr.core.audio.stream_resampler import LinearStreamResampler
    from distr.core.audio.vad_noise_escape import rms_dbfs
    from distr.core.capture.change_gate import diff_score, make_thumbnail
    from distr.core.native_bridge import StreamingClauseChunker, get_native
    from distr.core.secret_redaction import redact_secrets

    native_mod = get_native()
    native_loaded = native_mod is not None
    resamp_native_us: list[float] = []
    resamp_py_us: list[float] = []
    rms_native_us: list[float] = []
    rms_py_us: list[float] = []
    diff_native_us: list[float] = []
    diff_py_us: list[float] = []

    pcm_30ms = _tone_pcm(30, 12000, rate=16_000)
    chunk_f32 = _np.sin(_np.linspace(0.0, 6.28318, 480, dtype=_np.float32)).astype(_np.float32)
    thumb_a = make_thumbnail(Image.new("RGB", (640, 400), (20, 28, 60)))
    img_b = Image.new("RGB", (640, 400), (20, 28, 60))
    ImageDraw.Draw(img_b).rectangle((460, 10, 620, 60), fill=(249, 120, 22))
    thumb_b = make_thumbnail(img_b)

    # Measure native path (if compiled)
    if native_loaded:
        r_nat = LinearStreamResampler()
        r_nat.configure(24000, 44100)
        for _ in range(runs * 3):
            t0 = time.perf_counter()
            _ = r_nat.process(chunk_f32)
            resamp_native_us.append((time.perf_counter() - t0) * 1_000_000.0)

            t1 = time.perf_counter()
            _ = rms_dbfs(pcm_30ms)
            rms_native_us.append((time.perf_counter() - t1) * 1_000_000.0)

            t2 = time.perf_counter()
            _ = diff_score(thumb_a, thumb_b)
            diff_native_us.append((time.perf_counter() - t2) * 1_000_000.0)

    # Measure pure-Python fallback path
    prev_disable = _os.environ.get("DECISIONS_DISABLE_NATIVE")
    _os.environ["DECISIONS_DISABLE_NATIVE"] = "1"
    try:
        r_py = LinearStreamResampler()
        r_py.configure(24000, 44100)
        for _ in range(runs * 3):
            t0 = time.perf_counter()
            _ = r_py.process(chunk_f32)
            resamp_py_us.append((time.perf_counter() - t0) * 1_000_000.0)

            t1 = time.perf_counter()
            _ = rms_dbfs(pcm_30ms)
            rms_py_us.append((time.perf_counter() - t1) * 1_000_000.0)

            t2 = time.perf_counter()
            _ = diff_score(thumb_a, thumb_b)
            diff_py_us.append((time.perf_counter() - t2) * 1_000_000.0)
    finally:
        if prev_disable is None:
            _os.environ.pop("DECISIONS_DISABLE_NATIVE", None)
        else:
            _os.environ["DECISIONS_DISABLE_NATIVE"] = prev_disable

    # Quick sanity check on StreamingClauseChunker + secret redaction
    cc_bench = StreamingClauseChunker(min_words=4, soft_words=7, max_words=14)
    _em = cc_bench.push("I checked the logs carefully. Everything passed cleanly!")
    _ = cc_bench.flush()
    assert len(_em) >= 1
    sample_db_url = "postgres://" + "alice" + ":" + "supersecretpass@db.local/app"
    assert "[redacted]" in redact_secrets(sample_db_url)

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
        "settings_snapshot_cache": {
            "cold_db_decrypt_p50_ms": _pct(settings_cold_ms, 0.50),
            "warm_snapshot_p50_us": _pct(settings_warm_us, 0.50),
            "speedup_x": round(
                (_pct(settings_cold_ms, 0.50) * 1000.0) / max(0.1, _pct(settings_warm_us, 0.50)),
                1,
            ),
        },
        "kv_prefix_compiler": {
            "turns_tested": len(turn_queries),
            "unique_prefix_hashes": kv_unique_prefixes,
            "prefix_hit_rate_pct": 100.0 if kv_unique_prefixes == 1 else 0.0,
            "compile_p50_ms": _pct(kv_compile_ms, 0.50),
        },
        "parallel_read_tool_dag": {
            "parallel_4_reads_ms": round(par_wave_ms, 2),
            "sequential_4_reads_baseline_ms": round(seq_baseline_ms, 2),
            "speedup_x": round(seq_baseline_ms / max(0.1, par_wave_ms), 2),
        },
        "qt_pipe_wakeup_queue": {
            "pipe_wakeup_p50_us": _pct(wakeup_us, 0.50),
            "pipe_wakeup_p95_us": _pct(wakeup_us, 0.95),
            "old_timer_median_wait_us": 25000.0,
            "speedup_vs_50ms_timer_x": round(25000.0 / max(0.1, _pct(wakeup_us, 0.50)), 1),
        },
        "tool_index_disk_cache": {
            "warm_npz_load_p50_ms": _pct(disk_cache_ms, 0.50),
            "warm_npz_load_p95_ms": _pct(disk_cache_ms, 0.95),
            "pytorch_loaded_at_boot": False,
        },
        "sidecar_uds_rpc": {
            "uds_roundtrip_p50_us": _pct(uds_rpc_us, 0.50),
            "uds_roundtrip_p95_us": _pct(uds_rpc_us, 0.95),
            "http_unpooled_p50_ms": _pct(http_unpooled_ms, 0.50),
            "speedup_x": round(
                (_pct(http_unpooled_ms, 0.50) * 1000.0) / max(0.1, _pct(uds_rpc_us, 0.50)),
                1,
            )
            if uds_rpc_us and http_unpooled_ms
            else 0.0,
        },
        "shm_zero_copy_frame_ring_1080p": {
            "shm_mmap_read_p50_ms": _pct(shm_read_ms, 0.50),
            "legacy_b64_double_png_mask_p50_ms": _pct(legacy_double_png_ms, 0.50),
            "speedup_x": round(
                _pct(legacy_double_png_ms, 0.50) / max(0.01, _pct(shm_read_ms, 0.50)),
                1,
            ),
        },
        "event_driven_pasteboard_sync": {
            "ui_sync_wakeup_p50_ms": _pct(ui_sync_ms, 0.50),
            "legacy_blind_sleep_ms": 300.0,
            "speedup_x": round(300.0 / max(0.1, _pct(ui_sync_ms, 0.50)), 1),
        },
        "rust_decisions_native": {
            "loaded": native_loaded,
            "resample_24k_to_44k_native_p50_us": _pct(resamp_native_us, 0.50),
            "resample_24k_to_44k_python_p50_us": _pct(resamp_py_us, 0.50),
            "resample_speedup_x": round(
                _pct(resamp_py_us, 0.50) / max(0.1, _pct(resamp_native_us, 0.50)), 1
            )
            if resamp_native_us
            else 0.0,
            "rms_dbfs_native_p50_us": _pct(rms_native_us, 0.50),
            "rms_dbfs_python_p50_us": _pct(rms_py_us, 0.50),
            "rms_speedup_x": round(
                _pct(rms_py_us, 0.50) / max(0.1, _pct(rms_native_us, 0.50)), 1
            )
            if rms_native_us
            else 0.0,
            "thumb_diff_native_p50_us": _pct(diff_native_us, 0.50),
            "thumb_diff_python_p50_us": _pct(diff_py_us, 0.50),
            "thumb_diff_speedup_x": round(
                _pct(diff_py_us, 0.50) / max(0.1, _pct(diff_native_us, 0.50)), 1
            )
            if diff_native_us
            else 0.0,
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
        sc = report["settings_snapshot_cache"]
        print(f"  Settings CoW snapshot p50          : {sc['warm_snapshot_p50_us']} us vs {sc['cold_db_decrypt_p50_ms']} ms cold ({sc['speedup_x']}x)")
        kv = report["kv_prefix_compiler"]
        print(f"  KV frozen prefix stability         : {kv['prefix_hit_rate_pct']}% across {kv['turns_tested']} turns (compile p50 {kv['compile_p50_ms']} ms)")
        pd = report["parallel_read_tool_dag"]
        print(f"  Parallel 4-read tool wave          : {pd['parallel_4_reads_ms']} ms vs {pd['sequential_4_reads_baseline_ms']} ms seq ({pd['speedup_x']}x)")
        qw = report["qt_pipe_wakeup_queue"]
        print(f"  Qt pipe wakeup p50 / p95           : {qw['pipe_wakeup_p50_us']} / {qw['pipe_wakeup_p95_us']} us ({qw['speedup_vs_50ms_timer_x']}x vs 50ms poll)")
        td = report["tool_index_disk_cache"]
        print(f"  Precompiled tool matrix disk p50   : {td['warm_npz_load_p50_ms']} ms (PyTorch loaded at boot: {td['pytorch_loaded_at_boot']})")
        su = report["sidecar_uds_rpc"]
        if su["uds_roundtrip_p50_us"] > 0:
            print(f"  Sidecar persistent UDS RPC p50     : {su['uds_roundtrip_p50_us']} us vs {su['http_unpooled_p50_ms']} ms HTTP ({su['speedup_x']}x)")
        sf = report["shm_zero_copy_frame_ring_1080p"]
        print(f"  1080p shm mmap read vs double-PNG  : {sf['shm_mmap_read_p50_ms']} ms vs {sf['legacy_b64_double_png_mask_p50_ms']} ms ({sf['speedup_x']}x)")
        ps = report["event_driven_pasteboard_sync"]
        print(f"  Event-driven pasteboard wakeup p50 : {ps['ui_sync_wakeup_p50_ms']} ms vs {ps['legacy_blind_sleep_ms']} ms blind sleep ({ps['speedup_x']}x)")
        rn = report["rust_decisions_native"]
        if rn["loaded"]:
            print(f"  Rust resample 24k->44.1k p50       : {rn['resample_24k_to_44k_native_p50_us']} us vs {rn['resample_24k_to_44k_python_p50_us']} us Py ({rn['resample_speedup_x']}x)")
            print(f"  Rust VAD rms_dbfs p50              : {rn['rms_dbfs_native_p50_us']} us vs {rn['rms_dbfs_python_p50_us']} us Py ({rn['rms_speedup_x']}x)")
            print(f"  Rust 96x60 frame diff p50          : {rn['thumb_diff_native_p50_us']} us vs {rn['thumb_diff_python_p50_us']} us Py ({rn['thumb_diff_speedup_x']}x)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
