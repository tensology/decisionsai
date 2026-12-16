"""Small, non-mutating proposals for the selected Cutroom element."""
import io
import json
import math
import secrets
import wave

from distr.core.planning import runtime
from distr.core.settings import load_settings_from_db


def propose(fields, instruction, provider, model, workspace):
    allowed = {
        "title", "subtitle", "body", "text", "x", "y", "w", "h", "width_pct",
        "opacity", "volume", "accent_color", "card_style", "bg_style", "animation", "exit_animation",
    }
    if not isinstance(fields, dict) or not fields or fields.keys() - allowed:
        raise ValueError("Select a supported layer.")
    if not instruction.strip() or len(instruction) > 2000 or len(json.dumps(fields)) > 6000:
        raise ValueError("Enter a short instruction for the selection.")
    title_limit = 30 if "body" in fields else 140
    messages = [
        {"role": "system", "content": "Return a single JSON object with only changed fields of this selection. "
         "No tools, markdown or file edits. x,y,w,h,width_pct are percentages. Opacity and volume range from zero to one. "
         f"Keep titles under {title_limit} characters and body text under 105. Preserve all unrequested fields."},
        {"role": "user", "content": json.dumps({"selection": fields, "instruction": instruction}) +
         '\nRespond with raw JSON only. For example, a heading change is {"title":"New heading"}. '
         'The first character must be { and the last }. Never wrap in backticks.'},
    ]
    # The turn registry uses integer chat IDs. Keep previews isolated from saved chats.
    try:
        answer = "".join(runtime.create_stream(
            provider, model, messages, load_settings_from_db(),
            project_id=workspace.get("project_id"), project_name=workspace["board_name"],
            chat_id=-(1 + secrets.randbits(52)), turn_id=None,
        ))
    except runtime.PlanningRuntimeError as exc:
        raise ValueError(str(exc)) from exc
    patch = json.loads(answer.strip().removeprefix("```json").removesuffix("```").strip())
    if not isinstance(patch, dict) or not patch or patch.keys() - fields.keys():
        raise ValueError("The proposal changed fields outside this selection.")
    for key, value in patch.items():
        if key in {"text", "title", "subtitle", "body", "accent_color", "card_style", "bg_style", "animation", "exit_animation"}:
            max_len = {"title": title_limit, "subtitle": 120, "body": 105, "text": 600}.get(key, 80)
            if not isinstance(value, str) or not value.strip() or len(value) > max_len:
                raise ValueError("The proposed text does not fit.")
        elif type(value) not in (float, int) or not 0 <= value <= (1 if key in {"volume", "opacity"} else 100):
            raise ValueError("The proposed value is outside the available range.")
    merged = {**fields, **patch}
    for k, dim in (("x", "w"), ("y", "h")):
        if dim in merged and (merged[dim] < 8 or merged.get(k, 0) + merged[dim] > 100):
            raise ValueError("The proposed layer would extend outside the frame.")
    return patch


def _ensure_wav_bytes(data: bytes) -> tuple[bytes, float]:
    """Return `(riff_wav_bytes, duration_s)`, transcoding non-WAV payloads cleanly via FFmpeg if needed."""
    try:
        with wave.open(io.BytesIO(data), "rb") as f:
            frames = f.readframes(f.getnframes())
            seconds = len(frames) / (f.getframerate() * f.getnchannels() * f.getsampwidth())
        return data, seconds
    except wave.Error:
        import shutil
        import subprocess

        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise ValueError("TTS provider returned non-WAV audio and FFmpeg is unavailable to decode it.")
        proc = subprocess.run(
            [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-i", "pipe:0", "-ac", "1", "-ar", "24000", "-f", "wav", "pipe:1"],
            input=data,
            capture_output=True,
            timeout=30,
            check=True,
        )
        wav_bytes = proc.stdout or b""
        with wave.open(io.BytesIO(wav_bytes), "rb") as f:
            frames = f.readframes(f.getnframes())
            seconds = len(frames) / (f.getframerate() * f.getnchannels() * f.getsampwidth())
        return wav_bytes, seconds


def _synthesize_kokoro_wav(text: str, settings: dict, *, voice_id: str | None = None, speed: float = 1.0) -> bytes:
    """Synthesize offline 24 kHz 16-bit WAV via DecisionsAI's local Kokoro ONNX voice."""
    import numpy as np
    from distr.core.paths import user_data_root
    from kokoro_onnx import Kokoro

    models_dir = user_data_root() / "models"
    model_path = models_dir / "kokoro-v1.0.onnx"
    voices_path = models_dir / "voices-v1.0.bin"
    if not model_path.is_file() or not voices_path.is_file():
        raise ValueError("Local Kokoro voice weights are not installed. Download Kokoro from Speech engine menu or choose Fish Audio.")
    kokoro = Kokoro(str(model_path), str(voices_path))
    voice = str(voice_id or settings.get("kokoro_voice") or "af_heart")
    samples, sample_rate = kokoro.create(text, voice=voice, speed=max(0.6, min(1.6, float(speed or 1.0))), lang="en-us")
    pcm = (np.clip(np.asarray(samples, dtype=np.float32), -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(int(sample_rate))
        wf.writeframes(pcm)
    return buf.getvalue()


def voice_preview_with_provider(
    text: str,
    duration: float,
    *,
    allow_overflow: bool = False,
    provider: str = "auto",
    voice_id: str | None = None,
    speed: float = 1.0,
) -> tuple[bytes, float, float, str]:
    """Synthesize one spoken line via Kokoro ONNX (local) or Fish Audio / cloud TTS and return `(wav, actual_s, delta_s, provider)`."""
    if not text.strip() or len(text) > 600 or not 0.2 <= duration <= 90:
        raise ValueError("Choose one spoken line of up to 90 seconds.")
    settings = load_settings_from_db() or {}
    req_prov = str(provider or "auto").strip().lower()
    fish_key = str(settings.get("fishaudio_key") or "").strip()

    chosen = req_prov
    if chosen == "auto":
        # Preserve Fish Audio when configured; fall back seamlessly to local offline Kokoro ONNX when zero-key.
        chosen = "fishaudio" if fish_key else "kokoro"

    if chosen == "kokoro":
        raw = _synthesize_kokoro_wav(text, settings, voice_id=voice_id, speed=speed)
    elif chosen == "fishaudio":
        from distr.core.agent.services.tts.fishaudio_client import synthesize_audio

        if not fish_key:
            raise ValueError("Set your Fish Audio key in Third Party Vendors, or switch Voice engine to Kokoro ONNX.")
        raw = synthesize_audio(
            fish_key,
            text,
            reference_id=str(voice_id or settings.get("fishaudio_voice") or ""),
            model=settings.get("fishaudio_tts_model"),
        )
    elif chosen == "openai":
        import httpx

        oai_key = str(settings.get("openai_key") or "").strip()
        if not oai_key:
            raise ValueError("Set your OpenAI API key in Settings to use OpenAI TTS.")
        resp = httpx.post(
            "https://api.openai.com/v1/audio/speech",
            headers={"Authorization": f"Bearer {oai_key}"},
            json={"model": "gpt-4o-mini-tts", "voice": str(voice_id or "alloy"), "input": text, "response_format": "wav"},
            timeout=45.0,
        )
        if resp.status_code >= 400:
            raise ValueError(f"OpenAI TTS failed ({resp.status_code}).")
        raw = resp.content
    elif chosen == "elevenlabs":
        import httpx

        el_key = str(settings.get("elevenlabs_key") or "").strip()
        if not el_key:
            raise ValueError("Set your ElevenLabs API key in Settings to use ElevenLabs TTS.")
        vid = str(voice_id or settings.get("elevenlabs_voice_id") or "21m00Tcm4TlvDq8ikWAM")
        resp = httpx.post(
            f"https://api.elevenlabs.io/v1/text-to-speech/{vid}",
            headers={"xi-api-key": el_key, "Accept": "audio/mpeg"},
            json={"text": text, "model_id": "eleven_turbo_v2_5"},
            timeout=45.0,
        )
        if resp.status_code >= 400:
            raise ValueError(f"ElevenLabs TTS failed ({resp.status_code}).")
        raw = resp.content
    else:
        raise ValueError(f"Unsupported voice provider {provider!r}.")

    wav_bytes, seconds = _ensure_wav_bytes(raw)
    if not math.isfinite(seconds) or seconds < 0.05:
        raise ValueError(f"{chosen} returned {seconds:.2f}s for a {duration:.2f}s slot. Shorten the line and retry.")
    if seconds > duration and not allow_overflow:
        raise ValueError(f"{chosen} returned {seconds:.2f}s for a {duration:.2f}s slot. Shorten the line and retry.")
    return wav_bytes, round(seconds, 3), round(seconds - float(duration), 3), chosen


def voice_preview_with_meta(
    text,
    duration,
    *,
    allow_overflow: bool = False,
    provider: str = "auto",
    voice_id: str | None = None,
    speed: float = 1.0,
):
    """Synthesize one spoken line and return `(wav_bytes, actual_duration_s, delta_s)`."""
    wav_bytes, seconds, delta, _ = voice_preview_with_provider(
        text, duration, allow_overflow=allow_overflow, provider=provider, voice_id=voice_id, speed=speed
    )
    return wav_bytes, seconds, delta


def voice_preview(text, duration, *, allow_overflow: bool = False):
    data, _, _ = voice_preview_with_meta(text, duration, allow_overflow=allow_overflow)
    return data


def ripple_voice_slot(content: str, layer_id: str, new_duration_s: float) -> tuple[str, float]:
    """Extend a voice audio layer to `new_duration_s` and ripple downstream layers, markers, shots, and duration."""
    dur_val = round(max(0.2, float(new_duration_s)), 3)
    lines = str(content or "").splitlines()
    layers_idx = next((i for i, ln in enumerate(lines) if ln.startswith("# decisions-board-layers: ")), None)
    if layers_idx is None:
        raise ValueError("Storyboard has no Cutroom layers.")
    layers = json.loads(lines[layers_idx][len("# decisions-board-layers: "):])
    target = next((l for l in layers if str(l.get("id")) == str(layer_id)), None)
    if target is None or target.get("kind") != "audio":
        raise ValueError(f"Voice layer {layer_id!r} not found.")
    old_start = float(target.get("start") or 0.0)
    old_dur = max(0.05, float(target.get("duration") or 0.2))
    old_end = old_start + old_dur
    delta = round(dur_val - old_dur, 3)
    target["duration"] = dur_val
    if abs(delta) < 1e-4:
        return content, 0.0
    for ly in layers:
        if str(ly.get("id")) == str(layer_id):
            continue
        l_start = float(ly.get("start") or 0.0)
        l_dur = float(ly.get("duration") or 0.0)
        if ly.get("kind") in {"captions", "audio"} and l_start <= old_start + 1e-4 and l_start + l_dur >= old_end - 1e-4 and str(ly.get("stem") or "").lower() == "music":
            ly["duration"] = round(max(0.2, l_dur + delta), 3)
        elif ly.get("kind") == "captions" and l_start <= old_start + 1e-4 and l_start + l_dur >= old_end - 1e-4:
            ly["duration"] = round(max(0.2, l_dur + delta), 3)
        elif l_start >= old_end - 0.05:
            ly["start"] = round(max(0.0, l_start + delta), 3)
    lines[layers_idx] = "# decisions-board-layers: " + json.dumps(layers, ensure_ascii=False, separators=(",", ":"))
    for idx, ln in enumerate(lines):
        if ln.startswith("# decisions-board-markers: "):
            markers = json.loads(ln[len("# decisions-board-markers: "):])
            for m in markers:
                if float(m.get("time") or 0.0) >= old_end - 0.05:
                    m["time"] = round(max(0.0, float(m.get("time") or 0.0) + delta), 3)
            lines[idx] = "# decisions-board-markers: " + json.dumps(markers, ensure_ascii=False, separators=(",", ":"))
        elif ln.startswith("# decisions-board-duration: "):
            prev_total = float(ln.split(":", 1)[1].strip() or 0.0)
            lines[idx] = f"# decisions-board-duration: {round(max(0.5, prev_total + delta), 2):.2f}"
        elif ln.startswith("# decisions-flow: "):
            flow = json.loads(ln[len("# decisions-flow: "):])
            for node in (flow.get("nodes") or {}).values():
                if not isinstance(node, dict):
                    continue
                s0 = float(node.get("start_s") or 0.0)
                e0 = float(node.get("end_s") or 0.0)
                if s0 >= old_end - 0.05:
                    node["start_s"] = round(max(0.0, s0 + delta), 3)
                    node["end_s"] = round(max(0.2, e0 + delta), 3)
                elif s0 <= old_start + 1e-4 <= e0 + 0.05 and e0 >= old_end - 0.05:
                    node["end_s"] = round(max(s0 + 0.2, e0 + delta), 3)
            lines[idx] = "# decisions-flow: " + json.dumps(flow, ensure_ascii=False, separators=(",", ":"))
    return "\n".join(lines).rstrip("\n") + "\n", delta
