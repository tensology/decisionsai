"""Unified sound, music, SFX, and voiceover generation across DecisionsAI's vendor supply chain.

Supports:
- Best-value aggregators: Kie.ai (Suno music, ElevenLabs SFX), Pixazo (Music, VoxCPM/ElevenLabs TTS), fal.ai
- Direct cloud providers: Google (Lyria music, Gemini TTS), ElevenLabs (SFX v2, TTS), AssemblyAI (TTS-1.1)
- Premium / BYOK direct: Suno Direct
- Free / Local offline fallback: FFmpeg procedural SFX/beds and Kokoro TTS

Every entry carries explicit cost-tier metadata so UIs and preflight checks can surface transparent
pricing and prevent accidental overspend on expensive direct providers.
"""

from __future__ import annotations

import base64
import json
import logging
import math
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

COST_TIER_FREE = "free_local"
COST_TIER_AGGREGATOR = "aggregator_value"
COST_TIER_DIRECT = "direct_cloud"
COST_TIER_PREMIUM = "premium_high_cost"


@dataclass
class SoundGenerationRequest:
    prompt: str
    kind: str = "sfx"  # "music" | "sfx" | "voiceover"
    duration_sec: float = 8.0
    instrumental: bool = True
    lyrics: str = ""
    style: str = ""
    voice: str = ""
    language: str = "en"
    provider: str = ""
    model: str = ""
    output_path: Optional[Path | str] = None
    normalize_lufs: Optional[float] = -14.0
    allow_fallback: bool = True


@dataclass
class SoundGenerationResult:
    ok: bool
    path: Optional[str] = None
    kind: str = "sfx"
    provider: str = ""
    model: str = ""
    duration_s: float = 0.0
    mime: str = "audio/mpeg"
    cost_usd: Optional[float] = None
    cost_tier: str = COST_TIER_FREE
    fallback_used: bool = False
    summary: str = ""
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "path": self.path,
            "kind": self.kind,
            "provider": self.provider,
            "model": self.model,
            "duration_s": self.duration_s,
            "mime": self.mime,
            "cost_usd": self.cost_usd,
            "cost_tier": self.cost_tier,
            "fallback_used": self.fallback_used,
            "summary": self.summary,
            "warnings": list(self.warnings),
        }


SOUND_MODEL_CATALOG: list[dict[str, Any]] = [
    # ---- Best-value aggregators ----
    {
        "id": "kie:suno-v4-5",
        "provider": "kie",
        "model": "suno/v4.5",
        "kind": "music",
        "name": "Kie.ai · Suno v4.5 (Music)",
        "cost_usd": 0.06,
        "cost_label": "~$0.06 / track (aggregator)",
        "cost_tier": COST_TIER_AGGREGATOR,
        "setting_key": "kie_key",
        "supported_durations": [15, 30, 60, 120],
        "notes": "Full songs or instrumental beds via Kie.ai Suno endpoint at aggregator pricing.",
    },
    {
        "id": "kie:elevenlabs-sfx",
        "provider": "kie",
        "model": "elevenlabs/sound-effect-v2",
        "kind": "sfx",
        "name": "Kie.ai · ElevenLabs Sound Effects v2",
        "cost_usd": 0.015,
        "cost_label": "~$0.015 / clip (aggregator)",
        "cost_tier": COST_TIER_AGGREGATOR,
        "setting_key": "kie_key",
        "supported_durations": [2, 5, 10, 22],
        "notes": "Foley, UI clicks, risers, and ambient sound effects via Kie.ai.",
    },
    {
        "id": "pixazo:music-gen",
        "provider": "pixazo",
        "model": "music-gen",
        "kind": "music",
        "name": "Pixazo · Music Generation",
        "cost_usd": 0.04,
        "cost_label": "~$0.04 / clip (aggregator)",
        "cost_tier": COST_TIER_AGGREGATOR,
        "setting_key": "pixazo_key",
        "supported_durations": [10, 20, 30],
        "notes": "Instrumental background tracks and loops via Pixazo gateway.",
    },
    {
        "id": "fal:stable-audio",
        "provider": "fal",
        "model": "fal-ai/stable-audio",
        "kind": "sfx",
        "name": "fal.ai · Stable Audio (SFX & Beds)",
        "cost_usd": 0.02,
        "cost_label": "~$0.02 / clip",
        "cost_tier": COST_TIER_AGGREGATOR,
        "setting_key": "fal_key",
        "supported_durations": [5, 10, 30, 45],
        "notes": "Sound effects and short instrumental beds via fal.ai.",
    },
    # ---- Direct cloud providers ----
    {
        "id": "gemini:lyria-002",
        "provider": "gemini",
        "model": "lyria-002",
        "kind": "music",
        "name": "Google · Lyria 2 (Music)",
        "cost_usd": 0.06,
        "cost_label": "~$0.06 / 30 s clip",
        "cost_tier": COST_TIER_DIRECT,
        "setting_key": "gemini_key",
        "supported_durations": [30],
        "notes": "High-fidelity instrumental music generation via Google Gemini / Vertex Lyria.",
    },
    {
        "id": "elevenlabs:sound-effects-v2",
        "provider": "elevenlabs",
        "model": "eleven_sound_effects_v2",
        "kind": "sfx",
        "name": "ElevenLabs · Sound Effects v2 (Direct)",
        "cost_usd": 0.03,
        "cost_label": "~$0.03 / clip",
        "cost_tier": COST_TIER_DIRECT,
        "setting_key": "elevenlabs_key",
        "supported_durations": [1, 3, 5, 10, 22],
        "notes": "Direct ElevenLabs /v1/sound-generation endpoint for foley, ambience, and SFX.",
    },
    {
        "id": "assemblyai:assemblyai-tts-1-1",
        "provider": "assemblyai",
        "model": "assemblyai-tts-1-1",
        "kind": "voiceover",
        "name": "AssemblyAI · TTS-1.1 (60ms, 25 languages)",
        "cost_usd": 0.002,
        "cost_label": "$15 / 1M chars (~$0.002 / clip)",
        "cost_tier": COST_TIER_DIRECT,
        "setting_key": "assemblyai_key",
        "supported_durations": [5, 15, 30, 60],
        "notes": "AssemblyAI TTS-1.1: 60ms time-to-first-audio, 25 languages, voice cloning, inaudible watermark.",
    },
    # ---- Premium / BYOK direct ----
    {
        "id": "suno:chirp-v4-5",
        "provider": "suno",
        "model": "chirp-v4-5",
        "kind": "music",
        "name": "Suno · Direct API (Premium / BYOK)",
        "cost_usd": 0.15,
        "cost_label": "~$0.15+ / track (premium direct)",
        "cost_tier": COST_TIER_PREMIUM,
        "setting_key": "suno_key",
        "supported_durations": [30, 60, 120],
        "notes": "Direct Suno BYOK endpoint. Higher cost than Kie.ai aggregator; use when direct Suno account features are needed.",
    },
    # ---- Free / Local offline ----
    {
        "id": "local:ffmpeg-sfx",
        "provider": "local",
        "model": "ffmpeg-procedural",
        "kind": "sfx",
        "name": "Local · FFmpeg Procedural SFX & Ambient Bed (Free)",
        "cost_usd": 0.0,
        "cost_label": "Free (local offline)",
        "cost_tier": COST_TIER_FREE,
        "setting_key": "",
        "supported_durations": [1, 2, 5, 10, 30],
        "notes": "Zero-cost local procedural sound synthesis (chimes, whooshes, pulses, ambient beds) via FFmpeg.",
    },
    {
        "id": "local:kokoro-tts",
        "provider": "local",
        "model": "kokoro",
        "kind": "voiceover",
        "name": "Local · Kokoro Voiceover (Free)",
        "cost_usd": 0.0,
        "cost_label": "Free (local offline)",
        "cost_tier": COST_TIER_FREE,
        "setting_key": "",
        "supported_durations": [5, 15, 30, 60],
        "notes": "Offline local voiceover synthesis with zero cloud API fees.",
    },
]


def _load_settings() -> dict[str, Any]:
    try:
        from distr.core.settings import load_settings_from_db

        return load_settings_from_db() or {}
    except Exception:
        return {}


def _provider_key(provider: str, settings: dict[str, Any]) -> str:
    p = (provider or "").strip().lower()
    if p == "local":
        return "local"
    from distr.core import third_party_keys as tpk

    lookup: dict[str, Callable[[], str]] = {
        "kie": tpk.kie_api_key,
        "pixazo": tpk.pixazo_api_key,
        "fal": tpk.fal_api_key,
        "suno": tpk.suno_api_key,
        "elevenlabs": tpk.elevenlabs_api_key,
        "assemblyai": tpk.assemblyai_api_key,
        "gemini": tpk.gemini_api_key,
    }
    fn = lookup.get(p)
    if fn is not None:
        val = fn()
        if val:
            return val
    return str(settings.get(f"{p}_key") or "").strip()


def list_sound_models(
    kind: Optional[str] = None,
    *,
    settings: Optional[dict[str, Any]] = None,
) -> list[dict[str, Any]]:
    """Return sound/music/SFX/voiceover models annotated with local key readiness."""
    cfg = settings if settings is not None else _load_settings()
    want = (kind or "").strip().lower()
    rows: list[dict[str, Any]] = []
    for entry in SOUND_MODEL_CATALOG:
        if want and entry["kind"] != want:
            continue
        key_ok = entry["provider"] == "local" or bool(_provider_key(entry["provider"], cfg))
        rows.append({**entry, "available": key_ok})
    return rows


def resolve_sound_provider(
    kind: str = "sfx",
    *,
    preferred_provider: str = "",
    preferred_model: str = "",
    settings: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Select the best available sound/music/SFX/voiceover model spec for the given kind."""
    cfg = settings if settings is not None else _load_settings()
    want_kind = (kind or "sfx").strip().lower()
    pref_p = (preferred_provider or "").strip().lower()
    pref_m = (preferred_model or "").strip()

    if not pref_p:
        if want_kind == "music":
            pref_p = str(cfg.get("music_llm_provider") or cfg.get("sound_llm_provider") or "").strip().lower()
            pref_m = pref_m or str(cfg.get("music_llm_model") or cfg.get("sound_llm_model") or "").strip()
        elif want_kind == "sfx":
            pref_p = str(cfg.get("sfx_llm_provider") or cfg.get("sound_llm_provider") or "").strip().lower()
            pref_m = pref_m or str(cfg.get("sfx_llm_model") or cfg.get("sound_llm_model") or "").strip()
        elif want_kind == "voiceover":
            pref_p = str(cfg.get("voice_provider") or "").strip().lower()
            pref_m = pref_m or str(cfg.get("voice_model") or "").strip()

    candidates = list_sound_models(want_kind, settings=cfg)
    if pref_p:
        for row in candidates:
            if row["provider"] == pref_p and row["available"]:
                if not pref_m or pref_m in (row["id"], row["model"]):
                    return row
        for row in candidates:
            if row["provider"] == pref_p and row["available"]:
                return row

    # Prefer aggregator value -> direct cloud -> free local -> premium
    tier_rank = {
        COST_TIER_AGGREGATOR: 0,
        COST_TIER_DIRECT: 1,
        COST_TIER_FREE: 2,
        COST_TIER_PREMIUM: 3,
    }
    available = [c for c in candidates if c["available"]]
    if available:
        available.sort(key=lambda r: tier_rank.get(r["cost_tier"], 9))
        return available[0]
    return candidates[-1] if candidates else SOUND_MODEL_CATALOG[-1]


def _probe_duration_s(path: Path) -> float:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe or not path.is_file():
        return 0.0
    try:
        proc = subprocess.run(
            [
                ffprobe, "-v", "error", "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1", str(path),
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        return round(float((proc.stdout or "0").strip() or 0.0), 3)
    except Exception:
        return 0.0


def _normalize_audio_lufs(path: Path, target_lufs: float = -14.0) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not path.is_file():
        return
    tmp = path.with_name(f".{path.stem}.norm{path.suffix}")
    try:
        proc = subprocess.run(
            [
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(path),
                "-af", f"loudnorm=I={float(target_lufs):.1f}:TP=-1.5:LRA=11",
                str(tmp),
            ],
            capture_output=True,
            timeout=60,
            check=False,
        )
        if proc.returncode == 0 and tmp.is_file() and tmp.stat().st_size > 0:
            tmp.replace(path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _http_request_bytes(
    url: str,
    *,
    method: str = "GET",
    headers: Optional[dict[str, str]] = None,
    payload: Optional[dict[str, Any]] = None,
    timeout: int = 120,
) -> bytes:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _generate_elevenlabs_sfx(req: SoundGenerationRequest, api_key: str, out_path: Path) -> Path:
    body: dict[str, Any] = {
        "text": req.prompt.strip(),
        "duration_seconds": max(0.5, min(22.0, float(req.duration_sec or 5.0))),
        "prompt_influence": 0.35,
    }
    audio = _http_request_bytes(
        "https://api.elevenlabs.io/v1/sound-generation",
        method="POST",
        headers={
            "xi-api-key": api_key,
            "Content-Type": "application/json",
            "Accept": "audio/mpeg",
        },
        payload=body,
        timeout=120,
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(audio)
    return out_path


def _generate_assemblyai_tts(req: SoundGenerationRequest, api_key: str, out_path: Path) -> Path:
    """AssemblyAI TTS-1.1 (60ms first audio, 25 languages, model_id=assemblyai-tts-1-1)."""
    body: dict[str, Any] = {
        "model_id": req.model or "assemblyai-tts-1-1",
        "text": req.prompt.strip(),
        "language": req.language or "en",
    }
    if req.voice:
        body["voice_id"] = req.voice
    audio = _http_request_bytes(
        "https://api.assemblyai.com/v2/tts",
        method="POST",
        headers={
            "Authorization": api_key,
            "Content-Type": "application/json",
            "Accept": "audio/mpeg",
        },
        payload=body,
        timeout=120,
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(audio)
    return out_path


def _generate_kie_sound(req: SoundGenerationRequest, api_key: str, model: str, out_path: Path) -> Path:
    from distr.gui.utils.get_kie_models import kie_generate_media_url

    media_url = kie_generate_media_url(
        api_key,
        model,
        req.prompt.strip(),
        kind="audio",
        duration_sec=int(round(req.duration_sec or 15)),
        timeout_sec=300,
    )
    audio = _http_request_bytes(media_url, timeout=180)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(audio)
    return out_path


def _generate_pixazo_sound(req: SoundGenerationRequest, api_key: str, model: str, out_path: Path) -> Path:
    from distr.core.pixazo_client import download_url_to_bytes, pixazo_generate_media_urls

    extra: dict[str, Any] = {"duration": int(round(req.duration_sec or 15))}
    if req.instrumental:
        extra["instrumental"] = True
    urls = pixazo_generate_media_urls(api_key, model, req.prompt.strip(), extra=extra, timeout_sec=300)
    if not urls:
        raise RuntimeError("Pixazo returned no audio URL.")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(download_url_to_bytes(urls[0], timeout=180))
    return out_path


def _generate_google_lyria(req: SoundGenerationRequest, api_key: str, model: str, out_path: Path) -> Path:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model or 'lyria-002'}:predict?key={api_key}"
    raw = _http_request_bytes(
        url,
        method="POST",
        headers={"Content-Type": "application/json"},
        payload={"instances": [{"prompt": req.prompt.strip()}], "parameters": {}},
        timeout=180,
    )
    body = json.loads(raw.decode("utf-8"))
    preds = body.get("predictions") or []
    b64 = ""
    if preds and isinstance(preds[0], dict):
        b64 = str(preds[0].get("bytesBase64Encoded") or preds[0].get("audioContent") or "")
    if not b64:
        raise RuntimeError("Google Lyria returned no audio payload.")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(base64.b64decode(b64))
    return out_path


def _generate_suno_direct(req: SoundGenerationRequest, api_key: str, model: str, out_path: Path) -> Path:
    raw = _http_request_bytes(
        "https://api.suno.ai/v1/generate",
        method="POST",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        payload={
            "prompt": req.prompt.strip(),
            "model": model or "chirp-v4-5",
            "make_instrumental": bool(req.instrumental),
            "style": req.style or "",
        },
        timeout=180,
    )
    body = json.loads(raw.decode("utf-8"))
    audio_url = ""
    if isinstance(body, dict):
        audio_url = str(body.get("audio_url") or "")
        if not audio_url and isinstance(body.get("clips"), list) and body["clips"]:
            audio_url = str(body["clips"][0].get("audio_url") or "")
    if not audio_url:
        raise RuntimeError("Suno Direct returned no audio_url.")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(_http_request_bytes(audio_url, timeout=180))
    return out_path


def _generate_fal_sound(req: SoundGenerationRequest, api_key: str, model: str, out_path: Path) -> Path:
    endpoint = f"https://fal.run/{model or 'fal-ai/stable-audio'}"
    raw = _http_request_bytes(
        endpoint,
        method="POST",
        headers={"Authorization": f"Key {api_key}", "Content-Type": "application/json"},
        payload={
            "prompt": req.prompt.strip(),
            "seconds_total": max(1, min(47, int(round(req.duration_sec or 8)))),
        },
        timeout=180,
    )
    body = json.loads(raw.decode("utf-8"))
    audio_obj = body.get("audio_file") or body.get("audio") or {}
    audio_url = audio_obj.get("url") if isinstance(audio_obj, dict) else str(audio_obj or "")
    if not audio_url:
        raise RuntimeError("fal.ai returned no audio URL.")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(_http_request_bytes(audio_url, timeout=180))
    return out_path


def _generate_local_ffmpeg_sfx(req: SoundGenerationRequest, out_path: Path) -> Path:
    """Zero-cost local procedural sound/bed synthesis using FFmpeg's aevalsrc/sine/anoisesrc filters."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("FFmpeg is required for local procedural sound generation.")
    dur = max(0.5, min(60.0, float(req.duration_sec or 4.0)))
    prompt_l = (req.prompt or "").lower()
    if any(k in prompt_l for k in ("whoosh", "wind", "ocean", "rain", "ambient", "swell", "noise")):
        filt = f"anoisesrc=d={dur:.2f}:c=pink:a=0.22,lowpass=f=900,afade=t=in:st=0:d={min(0.4, dur/4):.2f},afade=t=out:st={max(0.1, dur - min(0.5, dur/3)):.2f}:d={min(0.5, dur/3):.2f}"
    elif any(k in prompt_l for k in ("click", "pop", "tap", "ui", "chime", "ding", "bell")):
        freq = 880 if "chime" in prompt_l or "bell" in prompt_l else 520
        filt = f"sine=f={freq}:d={min(dur, 1.5):.2f},afade=t=in:st=0:d=0.02,afade=t=out:st=0.05:d={max(0.1, min(dur, 1.5) - 0.05):.2f}"
    else:
        # Warm harmonic chord pad for generic music/bed fallback
        fade_in = min(0.6, dur / 4.0)
        fade_out = min(0.8, dur / 3.0)
        filt = (
            f"aevalsrc=0.14*sin(2*PI*220*t)+0.10*sin(2*PI*277.18*t)+0.10*sin(2*PI*329.63*t):s=44100:d={dur:.2f},"
            f"afade=t=in:st=0:d={fade_in:.2f},afade=t=out:st={max(0.1, dur - fade_out):.2f}:d={fade_out:.2f}"
        )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", filt, str(out_path)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if proc.returncode != 0 or not out_path.is_file():
        raise RuntimeError(f"FFmpeg local synthesis failed: {(proc.stderr or '').strip()[:300]}")
    return out_path


def _generate_local_kokoro_tts(req: SoundGenerationRequest, out_path: Path) -> Path:
    from distr.core.agent.services.tts.kokoro_descriptor import KokoroTTSDescriptor

    desc = KokoroTTSDescriptor()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    desc.generate_audio(req.prompt.strip(), req.voice or desc.default_voice, 1.0, str(out_path))
    if not out_path.is_file():
        raise RuntimeError("Kokoro TTS did not produce an output audio file.")
    return out_path


def generate_sound(
    req: SoundGenerationRequest,
    *,
    settings: Optional[dict[str, Any]] = None,
) -> SoundGenerationResult:
    """Generate music, SFX, or voiceover with cost metadata and optional safe failover."""
    if not (req.prompt or "").strip():
        return SoundGenerationResult(ok=False, kind=req.kind, summary="prompt is required")

    cfg = settings if settings is not None else _load_settings()
    spec = resolve_sound_provider(
        req.kind,
        preferred_provider=req.provider,
        preferred_model=req.model,
        settings=cfg,
    )

    out_path = Path(req.output_path) if req.output_path else Path(f"sound_{int(time.time())}.wav")
    if out_path.suffix.lower() not in (".wav", ".mp3", ".ogg", ".m4a"):
        out_path = out_path.with_suffix(".wav" if spec["provider"] == "local" else ".mp3")

    warnings: list[str] = []
    if spec["cost_tier"] == COST_TIER_PREMIUM:
        warnings.append(f"{spec['name']} is a premium direct provider ({spec['cost_label']}). Consider Kie.ai or Pixazo for lower cost.")

    def _run_spec(target_spec: dict[str, Any], target_out: Path) -> Path:
        prov = target_spec["provider"]
        mod = req.model or target_spec["model"]
        key = _provider_key(prov, cfg)
        if prov != "local" and not key:
            raise RuntimeError(f"API key for '{prov}' is not configured.")
        if prov == "kie":
            return _generate_kie_sound(req, key, mod, target_out)
        if prov == "pixazo":
            return _generate_pixazo_sound(req, key, mod, target_out)
        if prov == "fal":
            return _generate_fal_sound(req, key, mod, target_out)
        if prov == "gemini":
            return _generate_google_lyria(req, key, mod, target_out)
        if prov == "elevenlabs":
            return _generate_elevenlabs_sfx(req, key, target_out)
        if prov == "assemblyai":
            return _generate_assemblyai_tts(req, key, target_out)
        if prov == "suno":
            return _generate_suno_direct(req, key, mod, target_out)
        if prov == "local":
            if req.kind == "voiceover":
                return _generate_local_kokoro_tts(req, target_out)
            return _generate_local_ffmpeg_sfx(req, target_out)
        raise RuntimeError(f"Unsupported sound provider: {prov}")

    used_spec = spec
    fallback_used = False
    try:
        written = _run_spec(spec, out_path)
    except Exception as exc:
        if not req.allow_fallback or spec["provider"] == "local":
            return SoundGenerationResult(
                ok=False,
                kind=req.kind,
                provider=spec["provider"],
                model=spec["model"],
                cost_tier=spec["cost_tier"],
                summary=f"Sound generation failed ({spec['name']}): {exc}",
                warnings=warnings,
            )
        warnings.append(f"Primary provider {spec['name']} failed ({exc}); fell back to local free engine.")
        fallback_spec = next(
            (m for m in SOUND_MODEL_CATALOG if m["provider"] == "local" and m["kind"] == ("voiceover" if req.kind == "voiceover" else "sfx")),
            SOUND_MODEL_CATALOG[-2],
        )
        used_spec = fallback_spec
        fallback_used = True
        fallback_out = out_path.with_suffix(".wav")
        try:
            written = _run_spec(fallback_spec, fallback_out)
        except Exception as fb_exc:
            return SoundGenerationResult(
                ok=False,
                kind=req.kind,
                provider=fallback_spec["provider"],
                model=fallback_spec["model"],
                cost_tier=COST_TIER_FREE,
                fallback_used=True,
                summary=f"Primary ({exc}) and local fallback ({fb_exc}) both failed.",
                warnings=warnings,
            )

    if req.normalize_lufs is not None:
        _normalize_audio_lufs(written, req.normalize_lufs)

    dur = _probe_duration_s(written) or float(req.duration_sec or 0.0)
    ext = written.suffix.lower()
    mime = {".wav": "audio/wav", ".mp3": "audio/mpeg", ".ogg": "audio/ogg", ".m4a": "audio/mp4"}.get(ext, "audio/wav")
    return SoundGenerationResult(
        ok=True,
        path=str(written),
        kind=req.kind,
        provider=used_spec["provider"],
        model=used_spec["model"],
        duration_s=dur,
        mime=mime,
        cost_usd=used_spec.get("cost_usd"),
        cost_tier=used_spec.get("cost_tier", COST_TIER_FREE),
        fallback_used=fallback_used,
        summary=f"Audio saved to {written} ({used_spec['name']}, {dur:.2f}s)",
        warnings=warnings,
    )
