"""Phase 4 (WS-6: Rust/PyO3 `decisions_native` In-Process Core) parity & verification tests.

Verifies exact numerical and behavioral parity between the compiled Rust `decisions_native`
extension and the pure-Python fallbacks (`DECISIONS_DISABLE_NATIVE=1`) across:
1. Audio DSP (`rms_dbfs`, `LinearStreamResampler`, `ReferenceBuffer.pull`, `apply_fade_out_pcm16`)
2. Index & Redaction (`top_k_cosine_f32`, `bm25_top_k`, `redact_secrets` literal + URL scrubbing)
3. Stream & Frame Core (`diff_score`, `BusyScreenFilter`, `normalize_stream_token_dashes`, `StreamingClauseChunker`)
"""

from __future__ import annotations

import array
import math

import numpy as np
from PIL import Image, ImageDraw
import pytest

from distr.core.agent.services.llm.text_utils import normalize_stream_token_dashes
from distr.core.audio.echo_canceller import ReferenceBuffer
from distr.core.audio.stream_resampler import LinearStreamResampler
from distr.core.audio.vad_noise_escape import EnergyVAD, rms_dbfs
from distr.core.capture.change_gate import BusyScreenFilter, ChangeGate, diff_score, make_thumbnail
from distr.core.native_bridge import StreamingClauseChunker, get_native, is_native_available
from distr.core.secret_redaction import redact_secrets


def _sine_pcm16(n_samples: int = 480, amp: int = 12000) -> bytes:
    return array.array(
        "h", (int(amp * math.sin(2.0 * math.pi * 440.0 * i / 16000.0)) for i in range(n_samples))
    ).tobytes()


def test_decisions_native_extension_is_compiled_and_importable():
    assert is_native_available() is True
    mod = get_native()
    assert mod is not None
    assert getattr(mod, "__version__", "") == "0.1.0"


def test_audio_rms_and_resampler_rust_vs_python_parity(monkeypatch):
    pcm = _sine_pcm16(480, 14000)

    # 1. Native Rust path
    monkeypatch.delenv("DECISIONS_DISABLE_NATIVE", raising=False)
    native_db = rms_dbfs(pcm)

    r_nat = LinearStreamResampler()
    r_nat.configure(24000, 44100)
    c1 = np.linspace(-0.5, 0.5, 240, dtype=np.float32)
    c2 = np.linspace(0.5, -0.25, 240, dtype=np.float32)
    out_nat = np.concatenate([r_nat.process(c1), r_nat.process(c2)])

    # 2. Pure-Python fallback path
    monkeypatch.setenv("DECISIONS_DISABLE_NATIVE", "1")
    py_db = rms_dbfs(pcm)

    r_py = LinearStreamResampler()
    r_py.configure(24000, 44100)
    out_py = np.concatenate([r_py.process(c1), r_py.process(c2)])

    assert abs(native_db - py_db) < 1e-6
    assert out_nat.shape == out_py.shape
    assert np.allclose(out_nat, out_py, atol=1e-5)

    # 3. ReferenceBuffer wraparound pull & native barge-in fade-out
    monkeypatch.delenv("DECISIONS_DISABLE_NATIVE", raising=False)
    rb = ReferenceBuffer(max_duration_secs=0.01, sample_rate=1000)  # 10 samples
    rb.push(np.arange(13, dtype=np.float32))
    pulled = rb.pull(4, delay_samples=0)
    assert np.allclose(pulled, np.array([9.0, 10.0, 11.0, 12.0], dtype=np.float32))

    faded = get_native().apply_fade_out_pcm16(pcm, 10.0, 16000)
    assert len(faded) == len(pcm)
    tail_sample = int.from_bytes(faded[-2:], "little", signed=True)
    assert abs(tail_sample) < 250

    # 4. EnergyVAD still closes cleanly
    vad = EnergyVAD(rate=16000)
    assert vad.feed(_sine_pcm16(480, 10)) == []


def test_index_core_cosine_bm25_and_secret_redaction_parity(monkeypatch):
    mod = get_native()
    assert mod is not None

    # 1. Top-K cosine similarity
    mat = np.array(
        [
            [1.0, 0.0, 0.0, 0.0],
            [0.0, 1.0, 0.0, 0.0],
            [0.6, 0.8, 0.0, 0.0],
            [0.0, 0.0, 1.0, 0.0],
        ],
        dtype=np.float32,
    )
    q = np.array([0.0, 1.0, 0.0, 0.0], dtype=np.float32)
    top = mod.top_k_cosine_f32(mat.tobytes(), 4, 4, q.tobytes(), 2)
    assert [idx for idx, _ in top] == [1, 2]
    assert abs(top[0][1] - 1.0) < 1e-5
    assert abs(top[1][1] - 0.8) < 1e-5

    # 2. BM25 lexical top-K
    docs = [
        "Search Gmail inbox and send calendar invites",
        "Execute local bash terminal commands",
        "Inspect Kanban board cards and sprint backlog",
    ]
    bm = mod.bm25_top_k(docs, "gmail calendar inbox", 2)
    assert bm[0][0] == 0

    # 3. Secret redaction parity (longest-first literals + linear URL creds + support ID preservation)
    sample = (
        "req=req_abc12345 url=" + "postgres://" + "alice" + ":" + "p@ss/word@db.internal:5432/prod "
        "lit=my_super_secret_token_extra and " + "https://" + "bob" + ":" + "hunter2@api.example.com/v1"
    )
    extras = ("my_super_secret_token", "my_super_secret_token_extra")

    monkeypatch.delenv("DECISIONS_DISABLE_NATIVE", raising=False)
    res_native = redact_secrets(sample, extra=extras)

    monkeypatch.setenv("DECISIONS_DISABLE_NATIVE", "1")
    res_python = redact_secrets(sample, extra=extras)

    assert res_native == res_python
    assert "req_abc12345" in res_native
    assert "p@ss/word" not in res_native
    assert "hunter2" not in res_native
    assert "my_super_secret_token" not in res_native
    assert "_extra" not in res_native


def test_stream_core_frame_diff_dashes_and_clause_chunker_parity(monkeypatch):
    # 1. Grayscale diff_score & BusyScreenFilter parity
    im1 = Image.new("RGB", (320, 200), (30, 40, 50))
    im2 = Image.new("RGB", (320, 200), (30, 40, 50))
    ImageDraw.Draw(im2).rectangle((180, 20, 290, 90), fill=(240, 100, 30))
    t1, t2 = make_thumbnail(im1), make_thumbnail(im2)

    monkeypatch.delenv("DECISIONS_DISABLE_NATIVE", raising=False)
    score_nat = diff_score(t1, t2)
    bf_nat = BusyScreenFilter()
    assert bf_nat.should_send_to_model(im1, ax_hash="h1") is True
    assert bf_nat.should_send_to_model(im2, ax_hash="h1") is True
    # Third frame animating inside the exact same banner rect is suppressed
    im3 = Image.new("RGB", (320, 200), (30, 40, 50))
    ImageDraw.Draw(im3).rectangle((190, 25, 280, 85), fill=(80, 220, 90))
    assert bf_nat.should_send_to_model(im3, ax_hash="h1") is False

    monkeypatch.setenv("DECISIONS_DISABLE_NATIVE", "1")
    score_py = diff_score(t1, t2)
    bf_py = BusyScreenFilter()
    assert bf_py.should_send_to_model(im1, ax_hash="h1") is True
    assert bf_py.should_send_to_model(im2, ax_hash="h1") is True
    assert bf_py.should_send_to_model(im3, ax_hash="h1") is False

    assert abs(score_nat - score_py) < 1e-6

    # 2. ChangeGate works cleanly on native path
    monkeypatch.delenv("DECISIONS_DISABLE_NATIVE", raising=False)
    cg = ChangeGate()
    keep1, _, _ = cg.check(im1, 1.0)
    keep2, _, _ = cg.check(im1, 1.2)
    assert keep1 is True and keep2 is False

    # 3. Stream dash normalization & incremental StreamingClauseChunker parity
    raw_stream = [
        "I checked the **deploy** \u2014 ",
        "all tests passed cleanly. ",
        "```python\nprint('skip code')\n``` ",
        "Next, we can ship the release safely!",
    ]
    monkeypatch.delenv("DECISIONS_DISABLE_NATIVE", raising=False)
    assert normalize_stream_token_dashes("a\u2014b\u2013c") == "a-b-c"
    cc_nat = StreamingClauseChunker(min_words=4, soft_words=7, max_words=14)
    assert cc_nat.using_native is True
    clauses_nat = []
    for tok in raw_stream:
        clauses_nat.extend(cc_nat.push(tok))
    tail_nat = cc_nat.flush()
    if tail_nat:
        clauses_nat.append(tail_nat)

    monkeypatch.setenv("DECISIONS_DISABLE_NATIVE", "1")
    cc_py = StreamingClauseChunker(min_words=4, soft_words=7, max_words=14)
    assert cc_py.using_native is False
    clauses_py = []
    for tok in raw_stream:
        clauses_py.extend(cc_py.push(tok))
    tail_py = cc_py.flush()
    if tail_py:
        clauses_py.append(tail_py)

    assert clauses_nat == clauses_py
    assert len(clauses_nat) == 2
    assert "skip code" not in " ".join(clauses_nat)
    assert "\u2014" not in " ".join(clauses_nat)


@pytest.mark.asyncio
async def test_ws7_clause_streaming_tts_in_voice_and_openai_consume_stream():
    from types import SimpleNamespace
    from distr.core.agent.services.llm.mixins.voice import VoiceDictationMixin
    from distr.core.agent.services.llm.openai_compat import OpenAICompatibleLLMService

    # 1. VoiceDictationMixin._speak_text chunks long readouts into multiple TextFrames
    pushed_voice: list[str] = []

    class _VoiceHost(VoiceDictationMixin):
        async def push_frame(self, frame, direction=None):
            if hasattr(frame, "text"):
                pushed_voice.append(frame.text)

    vh = _VoiceHost()
    long_text = (
        "First I checked all the build logs across the repository carefully. "
        "Second every single unit test passed with zero regressions today. "
        "Finally the release package is ready for deployment."
    )
    await vh._speak_text(long_text, direction=None)
    assert len(pushed_voice) >= 3

    # 2. OpenAICompatibleLLMService._consume_stream emits clause-chunked TextFrames
    svc = OpenAICompatibleLLMService.__new__(OpenAICompatibleLLMService)
    svc.SERVICE_NAME = "TestStream"
    svc._cancelled = False
    svc._response_generation = 0
    svc._speaker_enabled = True
    svc._is_telegram_request = False
    svc._MAX_GENERATION_TIME_WITHOUT_TOOL = 30.0
    svc.event_queue = None
    emitted_tts: list[str] = []

    async def fake_push(frame):
        if hasattr(frame, "text"):
            emitted_tts.append(frame.text)

    svc._push_pipeline_frame = fake_push

    async def fake_stream():
        for piece in [
            "I finished auditing the deployment ",
            "pipeline for your project today. ",
            "Everything is green and ready!",
        ]:
            yield SimpleNamespace(
                usage=None,
                choices=[SimpleNamespace(delta=SimpleNamespace(content=piece, tool_calls=None))],
            )

    content, tcs = await svc._consume_stream(fake_stream(), my_generation=0)
    assert tcs == []
    assert "deployment pipeline" in content
    assert len(emitted_tts) == 2
    assert emitted_tts[0] == "I finished auditing the deployment pipeline for your project today."
    assert emitted_tts[1] == "Everything is green and ready!"


def test_ws8_content_addressed_workflow_step_memoization(tmp_path):
    from distr.core.workflow.step_executor import StepExecutorMixin

    src_file = tmp_path / "app.py"
    src_file.write_text("print('v1')\n", encoding="utf-8")
    cache_dir = tmp_path / "step_cache"

    calls = {"n": 0}

    class _MemoHarness(StepExecutorMixin):
        def _apply_pending_correction_context(self, step_data, run_id):
            return step_data

        def _build_config(self, step_data):
            return dict(step_data.get("config") or {})

        def _should_capture_ui_evidence(self, step_data, action_type, config=None, run_id=None):
            return False

        def _resolve_step_repo_dir(self, step_data, config, run_id):
            return str(tmp_path)

        def _consume_power_budget_after_step(self, run_id, step_data, result):
            return None

        def _run_command(self, config, run_id=None):
            calls["n"] += 1
            return {"output": f"lint ok run #{calls['n']}", "passed": True}

    h = _MemoHarness()
    step = {
        "id": 7,
        "action_type": "run_command",
        "config": {
            "command": "ruff check app.py",
            "cacheable": True,
            "cache_dir": str(cache_dir),
            "cache_watch_globs": ["*.py"],
        },
    }

    r1 = h._execute(step, run_id=1)
    assert r1["passed"] is True
    assert r1.get("cache_hit") is not True
    assert calls["n"] == 1

    # Second identical execution replays verified evidence in < 1 ms without re-running command
    r2 = h._execute(step, run_id=2)
    assert r2["passed"] is True
    assert r2["cache_hit"] is True
    assert r2["output"] == "lint ok run #1"
    assert calls["n"] == 1

    # Mutating watched source file invalidates content-addressed cache automatically
    src_file.write_text("print('v2_changed')\n", encoding="utf-8")
    r3 = h._execute(step, run_id=3)
    assert r3["passed"] is True
    assert r3.get("cache_hit") is not True
    assert calls["n"] == 2

