"""Video and LLM models for generative-board nodes (Kie.ai and Pixazo), with catalog cost data.

Image nodes keep using frame_regen's catalog and /regenerate-frame. This module adds the video and LLM node models.
Every endpoint, model id and price below comes from the provider's own docs (checked 2026-12-07):

Kie.ai (Authorization: Bearer <kie_key>, https://api.kie.ai)
  Kling 2.6 text/image to video  POST /api/v1/jobs/createTask  model kling-2.6/text-to-video | kling-2.6/image-to-video
      https://docs.kie.ai/market/kling/text-to-video  .../image-to-video   price https://kie.ai/kling-2-6
      (5 s without sound: 63 credits = $0.315)
  Veo 3.1 (Lite / Fast)          POST /api/v1/jobs/createTask  model veo-3-1, input.model veo3_lite | veo3_fast,
      generation_type TEXT_2_VIDEO or FIRST_AND_LAST_FRAMES_2_VIDEO (1 image = first frame, 2 = first + last)
      https://docs.kie.ai/veo3-api/generate-veo-3-video   price https://kie.ai/veo-3-1 (8 s 720p: Lite $0.15, Fast $0.30)
  Task result                    GET /api/v1/jobs/recordInfo?taskId=  https://docs.kie.ai/market/common/get-task-detail
  Local frame upload             POST /api/file-base64-upload  https://docs.kie.ai/file-upload-api/upload-file-base-64
  DeepSeek V4.1 Flash (chat)     POST /openai/v1/responses  model deepseek-v4-1-flash
      https://docs.kie.ai/market/deepseek-v4-1-flash   price https://kie.ai/deepseek-v4-1-Flash
      (input $0.12 / 1M tokens, output $0.475 / 1M tokens)

Pixazo (Ocp-Apim-Subscription-Key: <pixazo_key>, https://gateway.pixazo.ai; reuses pixazo_client auth + polling)
  Seedance 2.5 Flash  POST /seedance-2-5-flash/v1/text-to-video | /seedance-2-5-flash/v1/first-last-frame-to-video
      https://www.pixazo.ai/models/seedance   price https://www.pixazo.ai/api/pricing-plan (480p $0.070616 / s)
  Nemotron 3.5 Super Text  POST /nemotron-3-5-super-text/v1/text-to-text  (async, answer in output.output)
      https://github.com/Pixazo-AI/skills/blob/main/skills/nemotron/SKILL.md   price: not published (unknown)
"""
from __future__ import annotations
import base64
import json
import mimetypes
import shutil
import subprocess
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4
KIE_BASE = "https://api.kie.ai"
PIXAZO_SEEDANCE_FLASH = "https://gateway.pixazo.ai/seedance-2-5-flash/v1"
PIXAZO_NEMOTRON_TEXT = "https://gateway.pixazo.ai/nemotron-3-5-super-text/v1/text-to-text"
GEN_MODEL_CATALOG: list[dict[str, Any]] = [
    {
        "id": "kie:kling-2.6/text-to-video", "provider": "kie", "kind": "video", "model": "kling-2.6/text-to-video",
        "name": "Kie.ai · Kling 2.6 text to video (5 s)", "cost_usd": 0.315, "cost_label": "$0.315 / 5 s video",
        "min_images": 0, "max_images": 0, "setting_key": "kie_key", "duration_s": 5,
        "supported_durations": [5, 10], "supports_last_frame": False, "supports_video_guide": False, "supports_tail_extend": False,
        "notes": "Text only, 16:9, no sound.", "source": "https://kie.ai/kling-2-6",
    },
    {
        "id": "kie:kling-2.6/image-to-video", "provider": "kie", "kind": "video", "model": "kling-2.6/image-to-video",
        "name": "Kie.ai · Kling 2.6 image to video (5 s)", "cost_usd": 0.315, "cost_label": "$0.315 / 5 s video",
        "min_images": 1, "max_images": 1, "setting_key": "kie_key", "duration_s": 5,
        "supported_durations": [5, 10], "supports_last_frame": False, "supports_video_guide": False, "supports_tail_extend": True,
        "notes": "Animates one wired image, no sound.", "source": "https://kie.ai/kling-2-6",
    },
    {
        "id": "kie:veo-3-1:veo3_lite", "provider": "kie", "kind": "video", "model": "veo-3-1", "tier": "veo3_lite",
        "name": "Kie.ai · Veo 3.1 Lite (8 s, 720p)", "cost_usd": 0.15, "cost_label": "$0.15 / 8 s video",
        "min_images": 0, "max_images": 2, "setting_key": "kie_key", "duration_s": 8,
        "supported_durations": [8], "supports_last_frame": True, "supports_video_guide": False, "supports_tail_extend": True,
        "notes": "Text to video, or first frame / first + last frame from wired images.", "source": "https://kie.ai/veo-3-1",
    },
    {
        "id": "kie:veo-3-1:veo3_fast", "provider": "kie", "kind": "video", "model": "veo-3-1", "tier": "veo3_fast",
        "name": "Kie.ai · Veo 3.1 Fast (8 s, 720p)", "cost_usd": 0.30, "cost_label": "$0.30 / 8 s video",
        "min_images": 0, "max_images": 2, "setting_key": "kie_key", "duration_s": 8,
        "supported_durations": [8], "supports_last_frame": True, "supports_video_guide": False, "supports_tail_extend": True,
        "notes": "Text to video, or first frame / first + last frame from wired images.", "source": "https://kie.ai/veo-3-1",
    },
    {
        "id": "kie:wan/2-7-videoedit:720p", "provider": "kie", "kind": "video", "model": "wan/2-7-videoedit",
        "name": "Kie.ai · Wan 2.7 VideoEdit (10 s, 720p, frame-locked pre-vis restyle)", "cost_usd": 0.80,
        "cost_label": "$0.80 / 10 s frame-locked video edit (720p)", "resolution": "720p", "accepts_video": True,
        "min_images": 0, "max_images": 1, "setting_key": "kie_key", "duration_s": 10,
        "supported_durations": [5, 10], "supports_last_frame": False, "supports_video_guide": True, "supports_tail_extend": False,
        "notes": "True frame-locked video editing conditioned on the board's Blender pre-vis + optional canonical character reference image.", "source": "https://kie.ai/wan-2-7",
    },
    {
        "id": "kie:wan/2-7-videoedit:1080p", "provider": "kie", "kind": "video", "model": "wan/2-7-videoedit",
        "name": "Kie.ai · Wan 2.7 VideoEdit (10 s, 1080p, frame-locked pre-vis restyle)", "cost_usd": 1.20,
        "cost_label": "$1.20 / 10 s frame-locked video edit (1080p)", "resolution": "1080p", "accepts_video": True,
        "min_images": 0, "max_images": 1, "setting_key": "kie_key", "duration_s": 10,
        "supported_durations": [5, 10], "supports_last_frame": False, "supports_video_guide": True, "supports_tail_extend": False,
        "notes": "True frame-locked 1080p video editing conditioned on the board's Blender pre-vis + optional canonical character reference image.", "source": "https://kie.ai/wan-2-7",
    },
    {
        "id": "kie:kling-4.0/flash-reference-to-video:720p", "provider": "kie", "kind": "video", "model": "kling-4.0/flash-reference-to-video",
        "name": "Kie.ai · Kling 4.0 Flash Reference-to-Video (10 s, 720p, pre-vis + up to 10 storyboard refs)", "cost_usd": 0.565,
        "cost_label": "$0.565 / 10 s multi-ref video (720p)", "resolution": "720p", "accepts_video": True,
        "min_images": 0, "max_images": 10, "setting_key": "kie_key", "duration_s": 10,
        "supported_durations": [3, 5, 10], "supports_last_frame": True, "supports_video_guide": True, "supports_tail_extend": False,
        "notes": "Single-take 3-20 s video conditioned on @video_1 (pre-vis) plus up to 10 @image_1..@image_10 storyboard keyframes.", "source": "https://kie.ai/kling-4-0",
    },
    {
        "id": "pixazo:seedance-2-5-flash/text-to-video", "provider": "pixazo", "kind": "video", "model": "seedance-2-5-flash",
        "endpoint": f"{PIXAZO_SEEDANCE_FLASH}/text-to-video",
        "name": "Pixazo · Seedance 2.5 Flash text to video (4 s, 480p)", "cost_usd": 0.282, "cost_label": "~$0.282 / 4 s video",
        "min_images": 0, "max_images": 0, "setting_key": "pixazo_key", "duration_s": 4,
        "supported_durations": [4, 8], "supports_last_frame": False, "supports_video_guide": False, "supports_tail_extend": False,
        "notes": "Text only, 16:9, 480p ($0.070616 / s).", "source": "https://www.pixazo.ai/api/pricing-plan",
    },
    {
        "id": "pixazo:seedance-2-5-flash/first-last-frame-to-video", "provider": "pixazo", "kind": "video", "model": "seedance-2-5-flash",
        "endpoint": f"{PIXAZO_SEEDANCE_FLASH}/first-last-frame-to-video",
        "name": "Pixazo · Seedance 2.5 Flash image to video (4 s, 480p)", "cost_usd": 0.282, "cost_label": "~$0.282 / 4 s video",
        "min_images": 1, "max_images": 2, "setting_key": "pixazo_key", "duration_s": 4,
        "supported_durations": [4, 8], "supports_last_frame": True, "supports_video_guide": False, "supports_tail_extend": True,
        "notes": "First frame, or first + last frame, from wired images; 480p ($0.070616 / s).", "source": "https://www.pixazo.ai/api/pricing-plan",
    },
    {
        "id": "kie:deepseek-v4-1-flash", "provider": "kie", "kind": "llm", "model": "deepseek-v4-1-flash",
        "name": "Kie.ai · DeepSeek V4.1 Flash", "cost_usd": 0.002, "cost_label": "under $0.002 / run (≤4k in, ≤2k out tokens)",
        "min_images": 0, "max_images": 0, "setting_key": "kie_key",
        "notes": "$0.12 / 1M input, $0.475 / 1M output tokens.", "source": "https://kie.ai/deepseek-v4-1-Flash",
    },
    {
        "id": "pixazo:nemotron-3-5-super-text", "provider": "pixazo", "kind": "llm", "model": "nemotron-3-5-super-text",
        "endpoint": PIXAZO_NEMOTRON_TEXT,
        "name": "Pixazo · Nemotron 3.5 Super", "cost_usd": None, "cost_label": "price unknown",
        "min_images": 0, "max_images": 0, "setting_key": "pixazo_key",
        "notes": "Pixazo does not publish a price for this model.", "source": "https://github.com/Pixazo-AI/skills/blob/main/skills/nemotron/SKILL.md",
    },
    {
        "id": "pixazo:voxcpm", "provider": "pixazo", "kind": "audio", "model": "voxcpm",
        "name": "Pixazo · VoxCPM 2 TTS (free)", "cost_usd": 0.0, "cost_label": "Free",
        "min_images": 0, "max_images": 0, "setting_key": "pixazo_key",
        "notes": "Text-to-speech voiceover (WAV).", "source": "https://www.pixazo.ai/api/pricing-plan",
    },
    {
        "id": "pixazo:elevenlabs-tts", "provider": "pixazo", "kind": "audio", "model": "elevenlabs-tts",
        "name": "Pixazo · ElevenLabs TTS", "cost_usd": None, "cost_label": "price per Pixazo plan",
        "min_images": 0, "max_images": 0, "setting_key": "pixazo_key",
        "notes": "Text-to-speech via Pixazo gateway.", "source": "https://www.pixazo.ai/api/pricing-plan",
    },
    {
        "id": "pixazo:vibevoice", "provider": "pixazo", "kind": "audio", "model": "vibevoice",
        "name": "Pixazo · VibeVoice TTS", "cost_usd": None, "cost_label": "price per Pixazo plan",
        "min_images": 0, "max_images": 0, "setting_key": "pixazo_key",
        "notes": "Text-to-speech via Pixazo gateway.", "source": "https://www.pixazo.ai/api/pricing-plan",
    },
    {
        "id": "kie:suno-v4-5", "provider": "kie", "kind": "music", "model": "suno/v4.5",
        "name": "Kie.ai · Suno v4.5 (Music · Best Value)", "cost_usd": 0.06, "cost_label": "~$0.06 / track",
        "min_images": 0, "max_images": 0, "setting_key": "kie_key", "duration_s": 30,
        "supported_durations": [15, 30, 60, 120],
        "notes": "Instrumental beds or full tracks via Kie.ai aggregator pricing.", "source": "https://kie.ai",
    },
    {
        "id": "pixazo:music-gen", "provider": "pixazo", "kind": "music", "model": "music-gen",
        "name": "Pixazo · Music Generation", "cost_usd": 0.04, "cost_label": "~$0.04 / clip",
        "min_images": 0, "max_images": 0, "setting_key": "pixazo_key", "duration_s": 20,
        "supported_durations": [10, 20, 30],
        "notes": "Background music tracks and loops via Pixazo gateway.", "source": "https://www.pixazo.ai/api/pricing-plan",
    },
    {
        "id": "gemini:lyria-002", "provider": "gemini", "kind": "music", "model": "lyria-002",
        "name": "Google · Lyria 2 (Music)", "cost_usd": 0.06, "cost_label": "~$0.06 / 30 s clip",
        "min_images": 0, "max_images": 0, "setting_key": "gemini_key", "duration_s": 30,
        "supported_durations": [30],
        "notes": "Google instrumental music generation.", "source": "https://cloud.google.com/vertex-ai/generative-ai/docs/music/generate-music",
    },
    {
        "id": "suno:chirp-v4-5", "provider": "suno", "kind": "music", "model": "chirp-v4-5",
        "name": "Suno · Direct API (Premium / High Cost)", "cost_usd": 0.15, "cost_label": "~$0.15+ / track (premium)",
        "min_images": 0, "max_images": 0, "setting_key": "suno_key", "duration_s": 30,
        "supported_durations": [30, 60, 120],
        "notes": "Direct Suno BYOK key. More expensive than Kie.ai aggregator.", "source": "https://suno.com",
    },
    {
        "id": "kie:elevenlabs-sfx", "provider": "kie", "kind": "sfx", "model": "elevenlabs/sound-effect-v2",
        "name": "Kie.ai · ElevenLabs SFX v2 (Best Value)", "cost_usd": 0.015, "cost_label": "~$0.015 / clip",
        "min_images": 0, "max_images": 0, "setting_key": "kie_key", "duration_s": 5,
        "supported_durations": [2, 5, 10, 22],
        "notes": "Foley, risers, UI clicks, and ambience via Kie.ai.", "source": "https://kie.ai",
    },
    {
        "id": "elevenlabs:sound-effects-v2", "provider": "elevenlabs", "kind": "sfx", "model": "eleven_sound_effects_v2",
        "name": "ElevenLabs · Sound Effects v2 (Direct)", "cost_usd": 0.03, "cost_label": "~$0.03 / clip",
        "min_images": 0, "max_images": 0, "setting_key": "elevenlabs_key", "duration_s": 5,
        "supported_durations": [1, 3, 5, 10, 22],
        "notes": "Direct ElevenLabs /v1/sound-generation endpoint.", "source": "https://elevenlabs.io/sound-effects",
    },
    {
        "id": "fal:stable-audio", "provider": "fal", "kind": "sfx", "model": "fal-ai/stable-audio",
        "name": "fal.ai · Stable Audio (SFX & Beds)", "cost_usd": 0.02, "cost_label": "~$0.02 / clip",
        "min_images": 0, "max_images": 0, "setting_key": "fal_key", "duration_s": 10,
        "supported_durations": [5, 10, 30, 45],
        "notes": "Sound effects and short ambient beds via fal.ai.", "source": "https://fal.ai",
    },
    {
        "id": "assemblyai:assemblyai-tts-1-1", "provider": "assemblyai", "kind": "audio", "model": "assemblyai-tts-1-1",
        "name": "AssemblyAI · TTS-1.1 (60ms, 25 languages)", "cost_usd": 0.002, "cost_label": "$15 / 1M chars",
        "min_images": 0, "max_images": 0, "setting_key": "assemblyai_key",
        "notes": "AssemblyAI TTS-1.1 with voice cloning and inaudible watermarking.", "source": "https://www.assemblyai.com",
    },
    {
        "id": "local:ffmpeg-sfx", "provider": "local", "kind": "sfx", "model": "ffmpeg-procedural",
        "name": "Local · FFmpeg Procedural SFX (Free)", "cost_usd": 0.0, "cost_label": "Free (local offline)",
        "min_images": 0, "max_images": 0, "setting_key": "", "duration_s": 4,
        "supported_durations": [1, 2, 5, 10, 30],
        "notes": "Zero-cost local procedural sound synthesis.", "source": "https://ffmpeg.org/ffmpeg-filters.html",
    },
    {
        "id": "kling:kling-v2-6", "provider": "kling", "kind": "video", "model": "kling-v2-6",
        "name": "Kling AI · Direct v2.6 (5 s)", "cost_usd": 0.45, "cost_label": "~$0.45 / 5 s video (direct)",
        "min_images": 0, "max_images": 1, "setting_key": "kling_key", "duration_s": 5,
        "supported_durations": [5, 10], "supports_last_frame": False, "supports_video_guide": False, "supports_tail_extend": True,
        "notes": "Direct Kling AI key for text/image-to-video and avatar motion.", "source": "https://klingai.com",
    },
    {
        "id": "fal:veo-3-fast", "provider": "fal", "kind": "video", "model": "fal-ai/veo3/fast",
        "name": "fal.ai · Veo 3 Fast (8 s)", "cost_usd": 0.40, "cost_label": "~$0.40 / 8 s video",
        "min_images": 0, "max_images": 1, "setting_key": "fal_key", "duration_s": 8,
        "supported_durations": [8], "supports_last_frame": False, "supports_video_guide": False, "supports_tail_extend": False,
        "notes": "Veo 3 Fast video generation with audio via fal.ai.", "source": "https://fal.ai",
    },
    {
        "id": "higgsfield:dop-turbo", "provider": "higgsfield", "kind": "video", "model": "dop-turbo",
        "name": "Higgsfield · DoP Turbo (Premium / High Cost)", "cost_usd": 1.25, "cost_label": "~$1.25+ / 5 s clip (high cost)",
        "min_images": 0, "max_images": 1, "setting_key": "higgsfield_key", "duration_s": 5,
        "supported_durations": [5], "supports_last_frame": False, "supports_video_guide": False, "supports_tail_extend": False,
        "notes": "Premium direct Higgsfield cinematic video. Expensive per render; prefer Kie.ai or Pixazo for iterative drafts.", "source": "https://higgsfield.ai",
    },
]
_PUBLIC_FIELDS = (
    "id", "provider", "kind", "model", "name", "cost_usd", "cost_label",
    "min_images", "max_images", "duration_s", "supported_durations",
    "supports_last_frame", "supports_video_guide", "supports_tail_extend", "notes",
)
LLM_MAX_TOKENS = 2048
_KIE_BALANCE_CACHE: dict[str, tuple[float, float | None]] = {}
def get_kie_credit_balance(api_key: str, *, ttl_s: float = 60.0) -> float | None:
    """Fetch Kie.ai remaining credit balance with a short in-memory cache (returns None on network failure)."""
    key = str(api_key or "").strip()
    if not key:
        return None
    now = time.time()
    cached = _KIE_BALANCE_CACHE.get(key)
    if cached and (now - cached[0]) < ttl_s:
        return cached[1]
    balance: float | None = None
    try:
        body = _http_json("GET", f"{KIE_BASE}/api/v1/chat/credit", _kie_headers(key), timeout=10)
        data = body.get("data")
        if isinstance(data, (int, float)):
            balance = float(data)
        elif isinstance(data, dict):
            for field in ("credit", "credits", "balance", "remaining"):
                if data.get(field) is not None:
                    balance = float(data[field])
                    break
    except Exception:
        balance = None
    _KIE_BALANCE_CACHE[key] = (now, balance)
    return balance
def quantize_model_duration(spec: dict[str, Any], requested_s: float) -> tuple[int, float]:
    """Return (legal_provider_duration_s, delta_s) for a video model spec."""
    req = max(0.5, float(requested_s or spec.get("duration_s") or 5.0))
    supported = sorted(int(d) for d in (spec.get("supported_durations") or [spec.get("duration_s") or 5]))
    for cand in supported:
        if cand >= req - 1e-6:
            return cand, round(cand - req, 3)
    return supported[-1], round(supported[-1] - req, 3)
def check_provider_preflight(
    model_id: str,
    *,
    duration_s: float,
    image_count: int = 0,
    has_video_guide: bool = False,
    check_balance: bool = True,
    settings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run a $0 local pre-spend capability, duration quantization, and balance check."""
    spec = next((m for m in GEN_MODEL_CATALOG if m["id"] == model_id), None)
    if not spec:
        return {
            "ok": False,
            "model_id": model_id,
            "blockers": [f"Unknown model: {model_id}"],
            "warnings": [],
            "estimated_cost_usd": 0.0,
        }
    cfg = settings if settings is not None else _load_settings()
    key = str(cfg.get(spec["setting_key"]) or "").strip() if settings is not None else _api_key(spec["setting_key"], cfg)
    blockers: list[str] = []
    warnings: list[str] = []
    if not key:
        blockers.append(f"API key ({spec['setting_key']}) is not configured in Settings.")
    min_img = int(spec.get("min_images") or 0)
    max_img = int(spec.get("max_images") or 0)
    if image_count < min_img:
        blockers.append(f"{spec['name']} requires at least {min_img} reference image(s); got {image_count}.")
    if max_img == 0 and image_count > 0:
        warnings.append(f"{spec['name']} ignores image references ({image_count} supplied).")
    elif image_count > max_img:
        warnings.append(f"{spec['name']} accepts at most {max_img} reference images; extra {image_count - max_img} will be trimmed.")
    if has_video_guide and not spec.get("supports_video_guide"):
        warnings.append(f"{spec['name']} does not support @video_1 pre-vis guidance; only image/prompt conditioning will be sent.")
    quantized_s, delta_s = quantize_model_duration(spec, duration_s)
    if abs(delta_s) > 0.05:
        warnings.append(
            f"Requested {duration_s:.2f}s quantizes to provider duration {quantized_s}s "
            f"({'trim' if delta_s > 0 else 'pad'} {abs(delta_s):.2f}s in FFmpeg post-assembly)."
        )
    base_dur = float(spec.get("duration_s") or quantized_s or 5.0)
    base_cost = spec.get("cost_usd")
    est_cost = round(float(base_cost) * (quantized_s / max(1.0, base_dur)), 4) if base_cost is not None else None

    balance_credits: float | None = None
    if check_balance and key and spec.get("provider") == "kie":
        balance_credits = get_kie_credit_balance(key)
        if balance_credits is not None and est_cost is not None:
            # Kie.ai credits are ~$0.005 each (200 credits = $1.00)
            needed_credits = est_cost * 200.0
            if balance_credits < needed_credits:
                blockers.append(
                    f"Insufficient Kie.ai credits: {balance_credits:.1f} available, ~{needed_credits:.1f} needed (${est_cost:.3f})."
                )

    return {
        "ok": len(blockers) == 0,
        "model_id": model_id,
        "model_name": spec["name"],
        "provider": spec["provider"],
        "requested_duration_s": round(float(duration_s), 3),
        "quantized_duration_s": quantized_s,
        "duration_delta_s": delta_s,
        "estimated_cost_usd": est_cost,
        "cost_label": f"${est_cost:.3f} ({quantized_s}s)" if est_cost is not None else str(spec.get("cost_label") or "price unknown"),
        "balance_credits": balance_credits,
        "supports_video_guide": bool(spec.get("supports_video_guide")),
        "supports_last_frame": bool(spec.get("supports_last_frame")),
        "supports_tail_extend": bool(spec.get("supports_tail_extend")),
        "blockers": blockers,
        "warnings": warnings,
    }


def _load_settings() -> dict[str, Any]:
    try:
        from distr.core.settings import load_settings_from_db

        return load_settings_from_db() or {}
    except Exception:
        return {}


def _api_key(setting_key: str, cfg: dict[str, Any]) -> str:
    value = str(cfg.get(setting_key) or "").strip()
    if value:
        return value
    try:
        from distr.core import third_party_keys as keys

        return (keys.kie_api_key() if setting_key == "kie_key" else keys.pixazo_api_key() if setting_key == "pixazo_key" else "") or ""
    except Exception:
        return ""


def list_generative_models(settings: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Image models (frame_regen catalog, kind=image) plus the video and LLM models, each with `available`."""
    from distr.core.planning.frame_regen import list_frame_models

    explicit = settings is not None
    cfg = settings if explicit else _load_settings()
    out = [{**m, "kind": "image"} for m in list_frame_models(cfg)]
    extra = []
    for entry in GEN_MODEL_CATALOG:
        row = {k: entry.get(k) for k in _PUBLIC_FIELDS}
        if explicit:
            row["available"] = bool(str(cfg.get(entry["setting_key"]) or "").strip())
        else:
            row["available"] = bool(_api_key(entry["setting_key"], cfg))
        extra.append(row)
    extra.sort(key=lambda m: (m["kind"], not m["available"], m["cost_usd"] is None, m["cost_usd"] or 0))
    return out + extra


# ---- HTTP helpers (module level so tests can stub them; nothing here is called by a dry run) ---------------------
def _http_json(method: str, url: str, headers: dict[str, str], body: dict[str, Any] | None = None, timeout: float = 120) -> dict[str, Any]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    return json.loads(raw) if raw else {}


def _download(url: str, timeout: float = 300) -> bytes:
    from distr.core.pixazo_client import download_url_to_bytes

    return download_url_to_bytes(url, timeout=int(timeout))


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


def _kie_headers(api_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}


def _kie_check(body: dict[str, Any], what: str) -> dict[str, Any]:
    # Kie returns HTTP 200 with an error code in the body (docs.kie.ai "Required Request Headers").
    code = body.get("code")
    if code not in (None, 200):
        raise RuntimeError(f"Kie.ai {what} failed ({code}): {str(body.get('msg') or '')[:200]}")
    return body.get("data") or {}


def _data_uri(path: Path) -> str:
    mime = mimetypes.guess_type(path.name)[0] or "image/png"
    return f"data:{mime};base64,{base64.b64encode(path.read_bytes()).decode()}"


def _kie_upload(api_key: str, path: Path) -> str:
    mime = mimetypes.guess_type(path.name)[0] or "image/png"
    prefix = "videos" if mime.startswith("video/") else "images"
    timeout = 180 if mime.startswith("video/") else 60
    data = _kie_check(_http_json("POST", "https://kieai.redpandaai.co/api/file-base64-upload", _kie_headers(api_key),
                                 {"base64Data": _data_uri(path), "uploadPath": f"{prefix}/decisions-genboard/{uuid4().hex}", "fileName": path.name},
                                 timeout=timeout), "file upload")
    url = data.get("downloadUrl") or data.get("fileUrl")
    if not url:
        raise RuntimeError("Kie.ai file upload returned no URL.")
    return str(url)


def _kie_poll_once(api_key: str, task_id: str) -> dict[str, Any]:
    try:
        body = _http_json("GET", f"{KIE_BASE}/api/v1/jobs/recordInfo?taskId={task_id}", _kie_headers(api_key), timeout=30)
    except Exception:
        return {"state": "pending", "urls": [], "error": ""}
    data = body.get("data") or {}
    state = str(data.get("state") or "").lower()
    if state == "success":
        raw = data.get("resultJson") or "{}"
        parsed = json.loads(raw) if isinstance(raw, str) else (raw or {})
        nested = parsed.get("data") if isinstance(parsed.get("data"), dict) else {}
        urls = parsed.get("resultUrls") or nested.get("result_urls") or nested.get("origin_urls") or []
        if not urls:
            return {"state": "failed", "urls": [], "error": "Kie.ai task succeeded without result URLs."}
        return {"state": "completed", "urls": [str(u) for u in urls], "error": ""}
    if state in {"fail", "failed", "error"}:
        return {"state": "failed", "urls": [], "error": str(data.get("failMsg") or "Kie.ai generation failed.")}
    return {"state": "pending", "urls": [], "error": ""}


def _kie_wait(api_key: str, task_id: str, timeout_s: float = 900, poll_s: float = 5) -> list[str]:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        _sleep(poll_s)
        res = _kie_poll_once(api_key, task_id)
        if res["state"] == "completed":
            return res["urls"]
        if res["state"] == "failed":
            raise RuntimeError(res["error"])
    raise TimeoutError("Kie.ai video timed out.")


def _kie_submit_video(spec: dict[str, Any], prompt: str, images: list[Path], api_key: str, *, videos: list[Path] | None = None) -> str:
    urls = [_kie_upload(api_key, p) for p in images]
    if spec["model"] == "wan/2-7-videoedit":
        video_urls = [_kie_upload(api_key, p) for p in (videos or [])]
        if not video_urls:
            raise ValueError(f"{spec['name']} requires a pre-vis video reference.")
        inp: dict[str, Any] = {
            "prompt": prompt[:1500],
            "video_url": video_urls[0],
            "resolution": str(spec.get("resolution") or "1080p"),
            "aspect_ratio": "16:9",
            "duration": 0,
            "audio_setting": "origin",
            "prompt_extend": False,
            "watermark": False,
            "nsfw_checker": False,
        }
        if urls:
            inp["reference_image"] = urls[0]
    elif spec["model"] == "kling-4.0/flash-reference-to-video":
        video_urls = [_kie_upload(api_key, p) for p in (videos or [])]
        inp = {
            "prompt": prompt[:8000],
            "duration": int(spec.get("duration_s") or 10),
            "resolution": str(spec.get("resolution") or "720p"),
            "aspect_ratio": "16:9",
            "keep_original_sound": False,
        }
        if urls:
            inp["image_urls"] = urls[:10]
        if video_urls:
            inp["video_urls"] = video_urls[:5]
    elif spec["model"] == "veo-3-1":
        inp = {"prompt": prompt, "model": spec["tier"], "aspect_ratio": "16:9", "resolution": "720p",
               "generation_type": "FIRST_AND_LAST_FRAMES_2_VIDEO" if urls else "TEXT_2_VIDEO"}
        if urls:
            inp["image_urls"] = urls
    elif spec["model"] == "kling-2.6/image-to-video":
        inp = {"prompt": prompt, "image_urls": urls[:1], "sound": False, "duration": str(spec["duration_s"])}
    else:
        inp = {"prompt": prompt, "sound": False, "aspect_ratio": "16:9", "duration": str(spec["duration_s"])}
    data = _kie_check(_http_json("POST", f"{KIE_BASE}/api/v1/jobs/createTask", _kie_headers(api_key),
                                 {"model": spec["model"], "input": inp}), "createTask")
    task_id = data.get("taskId")
    if not task_id:
        raise RuntimeError("Kie.ai returned no taskId.")
    return str(task_id)


def _kie_video(spec: dict[str, Any], prompt: str, images: list[Path], api_key: str) -> bytes:
    task_id = _kie_submit_video(spec, prompt, images, api_key)
    return _download(_kie_wait(api_key, task_id)[0])


def _kie_llm(spec: dict[str, Any], prompt: str, api_key: str) -> str:
    body = _http_json("POST", f"{KIE_BASE}/openai/v1/responses", _kie_headers(api_key),
                      {"model": spec["model"], "stream": False, "input": [{"role": "user", "content": [{"type": "input_text", "text": prompt}]}]}, timeout=300)
    if isinstance(body.get("code"), int) and body["code"] != 200 and "output" not in body:
        raise RuntimeError(f"Kie.ai chat failed ({body['code']}): {str(body.get('msg') or '')[:200]}")
    if isinstance(body.get("output_text"), str) and body["output_text"].strip():
        return body["output_text"].strip()
    parts = [c.get("text", "") for item in (body.get("output") or []) if isinstance(item, dict) and item.get("type") == "message"
             for c in (item.get("content") or []) if isinstance(c, dict) and c.get("type") == "output_text"]
    text = "".join(parts).strip()
    if not text:
        raise RuntimeError("Kie.ai chat returned no text.")
    return text


def _pixazo_wait(api_key: str, request_id: str, timeout_s: float = 900) -> dict[str, Any]:
    from distr.core.pixazo_client import pixazo_poll_status

    deadline = time.time() + timeout_s
    while time.time() < deadline:
        _sleep(5)
        data = pixazo_poll_status(api_key, request_id)
        status = str(data.get("status") or "").upper()
        if status == "COMPLETED":
            return data.get("output") or {}
        if status in {"FAILED", "ERROR"}:
            raise RuntimeError(str(data.get("error") or "Pixazo generation failed."))
    raise TimeoutError("Pixazo request timed out.")


def _pixazo_submit(api_key: str, url: str, body: dict[str, Any]) -> str:
    from distr.core.pixazo_client import _auth_headers

    res = _http_json("POST", url, _auth_headers(api_key), body)
    rid = res.get("request_id") or res.get("job_id")
    if not rid:
        raise RuntimeError("Pixazo submit returned no request_id.")
    return str(rid)


def _pixazo_submit_video(spec: dict[str, Any], prompt: str, images: list[Path], api_key: str) -> str:
    content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
    if spec["max_images"]:
        for i, p in enumerate(images):
            if p.stat().st_size > 30 * 1024 * 1024:
                raise ValueError(f"{p.name} is over Pixazo's 30 MB frame limit.")
            item: dict[str, Any] = {"type": "image_url", "image_url": {"url": _data_uri(p)}}
            if len(images) == 2:
                item["role"] = "first_frame" if i == 0 else "last_frame"
            content.append(item)
        body = {"content": content, "resolution": "480p", "ratio": "adaptive", "duration": spec["duration_s"]}
    else:
        body = {"content": content, "resolution": "480p", "ratio": "16:9", "duration": spec["duration_s"]}
    return _pixazo_submit(api_key, spec["endpoint"], body)


def _pixazo_poll_once(api_key: str, request_id: str) -> dict[str, Any]:
    from distr.core.pixazo_client import pixazo_poll_status

    try:
        data = pixazo_poll_status(api_key, request_id)
    except Exception:
        return {"state": "pending", "urls": [], "error": ""}
    status = str(data.get("status") or "").upper()
    if status == "COMPLETED":
        out = data.get("output") or {}
        urls = out.get("media_url") or out.get("media_urls") or []
        urls = [urls] if isinstance(urls, str) else urls
        if not urls:
            return {"state": "failed", "urls": [], "error": "Pixazo finished without a video URL."}
        return {"state": "completed", "urls": [str(u) for u in urls], "error": ""}
    if status in {"FAILED", "ERROR"}:
        return {"state": "failed", "urls": [], "error": str(data.get("error") or "Pixazo generation failed.")}
    return {"state": "pending", "urls": [], "error": ""}


def _pixazo_video(spec: dict[str, Any], prompt: str, images: list[Path], api_key: str) -> bytes:
    out = _pixazo_wait(api_key, _pixazo_submit_video(spec, prompt, images, api_key))
    urls = out.get("media_url") or out.get("media_urls") or []
    urls = [urls] if isinstance(urls, str) else urls
    if not urls:
        raise RuntimeError("Pixazo finished without a video URL.")
    return _download(urls[0])


def submit_video_task(
    *,
    model_id: str,
    prompt: str,
    image_paths: list[Path],
    video_paths: list[Path] | None = None,
    settings: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Create a provider video task without blocking on polling, returning provider + task_id."""
    spec = next((e for e in GEN_MODEL_CATALOG if e["id"] == model_id and e["kind"] == "video"), None)
    if not spec:
        raise ValueError("Choose a supported video model.")
    cfg = settings if settings is not None else _load_settings()
    api_key = _api_key(spec["setting_key"], cfg)
    if not api_key:
        raise ValueError(f"{spec['name']} is not configured in DecisionsAI Settings.")
    if spec["provider"] == "kie":
        task_id = _kie_submit_video(spec, prompt, image_paths, api_key, videos=video_paths)
    else:
        task_id = _pixazo_submit_video(spec, prompt, image_paths, api_key)
    return {"provider": spec["provider"], "task_id": task_id}


def poll_video_task_once(
    *,
    model_id: str,
    task_id: str,
    settings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Check one submitted video task once and return state ('pending'|'completed'|'failed'), urls, error."""
    spec = next((e for e in GEN_MODEL_CATALOG if e["id"] == model_id and e["kind"] == "video"), None)
    if not spec:
        raise ValueError("Choose a supported video model.")
    cfg = settings if settings is not None else _load_settings()
    api_key = _api_key(spec["setting_key"], cfg)
    if not api_key:
        raise ValueError(f"{spec['name']} is not configured in DecisionsAI Settings.")
    if spec["provider"] == "kie":
        return _kie_poll_once(api_key, task_id)
    return _pixazo_poll_once(api_key, task_id)


def download_video_url(url: str) -> bytes:
    return _download(url)


def _pixazo_llm(spec: dict[str, Any], prompt: str, api_key: str) -> str:
    out = _pixazo_wait(api_key, _pixazo_submit(api_key, spec["endpoint"], {"prompt": prompt, "max_tokens": LLM_MAX_TOKENS}))
    text = out.get("output")
    if isinstance(text, str) and text.strip():
        return text.strip()
    urls = out.get("media_url") or []
    urls = [urls] if isinstance(urls, str) else urls
    if urls:
        return _download(urls[0], timeout=60).decode("utf-8", errors="replace").strip()
    raise RuntimeError("Pixazo returned no text.")


_AUDIO_EXTS = (".wav", ".mp3", ".m4a", ".ogg")


def _detect_audio_ext(blob: bytes) -> str:
    if blob[:4] == b"RIFF" and blob[8:12] == b"WAVE":
        return ".wav"
    if blob[:3] == b"ID3" or (len(blob) >= 2 and blob[0] == 0xFF and (blob[1] & 0xE0) == 0xE0):
        return ".mp3"
    if blob[:4] == b"OggS":
        return ".ogg"
    if len(blob) >= 8 and blob[4:8] == b"ftyp":
        return ".m4a"
    return ".wav"


def _probe_audio_duration(path: Path) -> float | None:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return None
    try:
        proc = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "json", str(path)],
            check=True, capture_output=True, text=True, timeout=15,
        )
        dur = float(json.loads(proc.stdout)["format"]["duration"])
        return round(dur, 2) if dur > 0 else None
    except Exception:
        return None


def _pixazo_audio(spec: dict[str, Any], prompt: str, api_key: str, cfg: dict[str, Any]) -> bytes:
    from distr.core.pixazo_client import GENERIC_GENERATE_URL, voxcpm_synthesize_bytes

    if spec["model"] == "voxcpm":
        return voxcpm_synthesize_bytes(api_key, prompt, settings=cfg)
    rid = _pixazo_submit(api_key, GENERIC_GENERATE_URL, {"model": spec["model"], "prompt": prompt})
    out = _pixazo_wait(api_key, rid)
    urls = out.get("audio_url") or out.get("media_url") or out.get("media_urls") or out.get("url") or []
    urls = [urls] if isinstance(urls, str) else urls
    if not urls:
        raise RuntimeError("Pixazo finished without an audio URL.")
    return _download(urls[0])


def video_path(planning_dir: Path, screen_key: str) -> Path:
    from distr.core.planning.frame_regen import _safe_screen_key

    return planning_dir / f"{_safe_screen_key(screen_key)}.mp4"


def audio_path(planning_dir: Path, screen_key: str) -> Path:
    from distr.core.planning.frame_regen import _safe_screen_key

    key = _safe_screen_key(screen_key)
    for ext in _AUDIO_EXTS:
        candidate = planning_dir / f"{key}{ext}"
        if candidate.is_file():
            return candidate
    return planning_dir / f"{key}.wav"


def run_generative_node(
    planning_dir: Path,
    *,
    screen_key: str,
    model_id: str,
    prompt: str,
    reference_screens: list[str] | None = None,
    dry_run: bool = False,
    settings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run (or with dry_run, only price) one video or LLM node. Video saves <key>.mp4 in the planning folder."""
    from distr.core.planning.frame_regen import _resolve_reference_files, _safe_screen_key

    key = _safe_screen_key(screen_key)
    spec = next((e for e in GEN_MODEL_CATALOG if e["id"] == model_id), None)
    if not spec:
        raise ValueError("That model is not in the video/LLM catalog.")
    text = str(prompt or "").strip()
    if not text:
        raise ValueError("Add an instruction, or wire a prompt node in.")
    cfg = settings if settings is not None else _load_settings()
    images = []
    if spec["max_images"]:
        # Losing a reference here can silently turn a closing plate into the first frame.
        refs = list(dict.fromkeys(reference_screens or []))
        if len(refs) > spec["max_images"]:
            raise ValueError(f"{spec['name']} accepts at most {spec['max_images']} images. Select the intended frames in order.")
        images = _resolve_reference_files(planning_dir, key, refs)
        if len(images) != len(refs):
            raise ValueError("A linked frame is missing or invalid. Check the image inputs before generating.")
    if len(images) < spec["min_images"]:
        raise ValueError(f"{spec['name']} needs {spec['min_images']} wired image input{'s' if spec['min_images'] > 1 else ''} with an output.")
    api_key = _api_key(spec["setting_key"], cfg)
    base = {"screen_key": key, "kind": spec["kind"], "model_id": spec["id"], "model_name": spec["name"],
            "estimated_cost_usd": spec["cost_usd"], "cost_label": spec["cost_label"], "reference_files": [p.name for p in images]}
    if dry_run:
        return {"dry_run": True, "available": bool(api_key), **base}
    if not api_key:
        raise ValueError(f"{spec['name']} is not configured in DecisionsAI Settings.")

    now_iso = datetime.now(timezone.utc).isoformat()
    if spec["kind"] == "llm":
        answer = _kie_llm(spec, text, api_key) if spec["provider"] == "kie" else _pixazo_llm(spec, text, api_key)
        return {"ok": True, "captured_at": now_iso, "text": answer[:8000], **base}

    if spec["kind"] == "audio":
        blob = _pixazo_audio(spec, text, api_key, cfg)
        if not blob:
            raise RuntimeError("The provider returned empty audio.")
        planning_dir.mkdir(parents=True, exist_ok=True)
        ext = _detect_audio_ext(blob)
        for old_ext in _AUDIO_EXTS:
            if old_ext != ext:
                (planning_dir / f"{key}{old_ext}").unlink(missing_ok=True)
        out = planning_dir / f"{key}{ext}"
        out.write_bytes(blob)
        duration_s = _probe_audio_duration(out)
        (planning_dir / f"{key}.audio.json").write_text(json.dumps({
            "screen_id": key, "captured_at": now_iso, "prompt": text, "model": spec["id"],
            "ext": ext, "duration_s": duration_s,
        }, indent=2), encoding="utf-8")
        return {"ok": True, "captured_at": now_iso, "ext": ext, "duration_s": duration_s, **base}

    blob = _kie_video(spec, text, images, api_key) if spec["provider"] == "kie" else _pixazo_video(spec, text, images, api_key)
    if not blob:
        raise RuntimeError("The provider returned an empty video.")
    planning_dir.mkdir(parents=True, exist_ok=True)
    out = planning_dir / f"{key}.mp4"
    out.write_bytes(blob)
    (planning_dir / f"{key}.video.json").write_text(json.dumps({
        "screen_id": key, "captured_at": now_iso, "prompt": text, "model": spec["id"],
        "estimated_cost_usd": spec["cost_usd"], "reference_assets": [p.name for p in images],
    }, indent=2), encoding="utf-8")
    return {"ok": True, "captured_at": now_iso, **base}
