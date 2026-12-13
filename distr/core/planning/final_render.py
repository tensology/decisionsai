"""Review a storyboard video request, then assemble its output and original soundtrack."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from threading import Lock

from distr.core.planning.frame_regen import _resolve_reference_files
from distr.core.planning.gen_models import GEN_MODEL_CATALOG, run_generative_node

_RUN_ID = re.compile(r"[a-f0-9]{32}")
_SHOT_ID = re.compile(r"[A-Za-z][\w-]{0,63}", re.ASCII)
_guard = Lock()
_running: set[tuple[Path, int]] = set()


def latest_final_render(planning_dir: Path, board_id: int) -> dict | None:
    records = sorted(planning_dir.glob(f"final-{board_id}-*.final.json"), key=lambda path: path.stat().st_mtime, reverse=True)
    for record in records:
        try:
            data = json.loads(record.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        key = record.name.removesuffix(".final.json")
        if isinstance(data, dict) and data.get("screen_key") == key and (planning_dir / f"{key}.mp4").is_file():
            return data
    return None


def _assemble(
    raw: Path, destination: Path, duration: float, audio: Path | None,
    closing: Path | None, closing_at: float | None,
    audio_layers: list[dict] | None = None,
) -> None:
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        raise RuntimeError("FFmpeg and ffprobe are required to finish the video.")
    probe = subprocess.run(
        [ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=duration:format=duration", "-of", "json", str(raw)],
        check=True, capture_output=True, text=True, timeout=30,
    )
    inspected = json.loads(probe.stdout)
    try:
        motion_duration = float(inspected["streams"][0].get("duration") or inspected["format"]["duration"])
    except (IndexError, KeyError, ValueError) as exc:
        raise ValueError("The model returned a video without a readable duration.") from exc
    if motion_duration + 0.125 < (closing_at if closing_at is not None else duration):
        raise ValueError("The supplied video is too short for the storyboard. The raw model output was saved.")

    fit = "scale=1280:720:force_original_aspect_ratio=decrease,pad=1280:720:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=24,format=yuv420p"
    cmd = [ffmpeg, "-y", "-v", "error", "-i", str(raw)]
    has_closing = bool(closing and closing_at is not None)
    if has_closing:
        cmd += ["-loop", "1", "-framerate", "24", "-i", str(closing)]
        filters = (
            f"[0:v]{fit},tpad=stop_mode=clone:stop_duration=0.125,trim=duration={closing_at:.3f},setpts=PTS-STARTPTS[m];"
            f"[1:v]{fit},trim=duration={duration - closing_at:.3f},setpts=PTS-STARTPTS[c];[m][c]concat=n=2:v=1:a=0[v]"
        )
    else:
        filters = f"[0:v]{fit},tpad=stop_mode=clone:stop_duration=0.125[v]"

    audio_tracks: list[tuple[Path, float, float | None]] = []
    if audio and Path(audio).is_file():
        audio_tracks.append((Path(audio), 0.0, None))
    for layer in audio_layers or []:
        lp = Path(layer["path"]) if layer.get("path") else None
        if not lp or not lp.is_file():
            continue
        start_s = max(0.0, float(layer.get("start_s") or 0.0))
        raw_dur = layer.get("duration_s")
        dur_s = float(raw_dur) if raw_dur is not None and float(raw_dur) > 0 else None
        audio_tracks.append((lp, start_s, dur_s))

    first_audio_idx = 2 if has_closing else 1
    for track_path, _, _ in audio_tracks:
        cmd += ["-i", str(track_path)]

    audio_map: list[str] = []
    if len(audio_tracks) == 1 and audio_tracks[0][1] == 0.0 and audio_tracks[0][2] is None:
        audio_map = ["-map", f"{first_audio_idx}:a:0", "-af", "apad", "-c:a", "aac", "-b:a", "192k", "-ar", "48000"]
    elif audio_tracks:
        audio_filters: list[str] = []
        for idx, (_, start_s, dur_s) in enumerate(audio_tracks):
            in_idx = first_audio_idx + idx
            chain = ["aformat=sample_rates=48000:channel_layouts=stereo"]
            if dur_s is not None:
                chain.append(f"atrim=0:{dur_s:.3f}")
                chain.append("asetpts=PTS-STARTPTS")
            if start_s > 0:
                delay_ms = int(round(start_s * 1000))
                chain.append(f"adelay={delay_ms}|{delay_ms}")
            audio_filters.append(f"[{in_idx}:a]{','.join(chain)}[a{idx}]")
        if len(audio_tracks) == 1:
            audio_filters.append("[a0]apad[aout]")
        else:
            inputs = "".join(f"[a{i}]" for i in range(len(audio_tracks)))
            audio_filters.append(f"{inputs}amix=inputs={len(audio_tracks)}:duration=longest:dropout_transition=0:normalize=0,apad[aout]")
        filters = f"{filters};{';'.join(audio_filters)}"
        audio_map = ["-map", "[aout]", "-c:a", "aac", "-b:a", "192k", "-ar", "48000"]

    cmd += ["-filter_complex", filters, "-map", "[v]", *audio_map]
    staged = destination.with_suffix(".tmp.mp4")
    try:
        cmd += ["-t", f"{duration:.3f}", "-c:v", "libx264", "-preset", "veryfast", "-movflags", "+faststart", str(staged)]
        subprocess.run(cmd, check=True, capture_output=True, timeout=180)
        staged.replace(destination)
    except subprocess.CalledProcessError as exc:
        raise RuntimeError("Could not assemble the final MP4. The raw model output was saved.") from exc
    finally:
        staged.unlink(missing_ok=True)


def render_final_video(
    planning_dir: Path, *, board_id: int, run_id: str, model_id: str, prompt: str,
    references: list[str], duration: float, audio: Path | None, closing_frame: str | None,
    closing_at: float | None, dry_run: bool, audio_layers: list[dict] | None = None,
) -> dict:
    if not _RUN_ID.fullmatch(run_id):
        raise ValueError("Invalid render request ID.")
    model = next((row for row in GEN_MODEL_CATALOG if row["id"] == model_id and row["kind"] == "video"), None)
    if not model or model["duration_s"] < duration:
        raise ValueError("Choose a video model that can cover the target duration.")
    if len(set(references)) != len(references) or not all(_SHOT_ID.fullmatch(ref) for ref in references):
        raise ValueError("Choose distinct saved frame images.")
    if (closing_frame is None) != (closing_at is None):
        raise ValueError("Choose both a closing image and its start time.")
    closing = None
    if closing_frame:
        if not _SHOT_ID.fullmatch(closing_frame) or not 0 < closing_at < duration:
            raise ValueError("The closing image must start within the video.")
        closing = next(iter(_resolve_reference_files(planning_dir, "", [closing_frame])), None)
        if closing is None:
            raise ValueError("The saved closing image could not be found.")
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        raise RuntimeError("FFmpeg and ffprobe are required to finish the video.")
    key = f"final-{board_id}-{run_id}"
    raw_key = f"{key}-motion"
    args = dict(screen_key=raw_key, model_id=model_id, prompt=prompt, reference_screens=references)
    quote = run_generative_node(planning_dir, **args, dry_run=True)
    if [Path(name).stem for name in quote["reference_files"]] != references:
        raise ValueError("Some of the reviewed images are unavailable or exceed this model's input limit.")
    valid_layers = [l for l in (audio_layers or []) if l.get("path") and Path(l["path"]).is_file()]
    result = {
        **quote, "screen_key": key, "duration_s": duration,
        "has_audio": bool(audio or valid_layers), "audio_layer_count": len(valid_layers),
        "closing_frame": closing_frame,
    }
    if dry_run:
        return result
    if not quote["available"]:
        raise ValueError("The selected video model is unavailable.")
    record = planning_dir / f"{key}.final.json"
    requested = planning_dir / f"{key}.requested"
    destination = planning_dir / f"{key}.mp4"
    raw = planning_dir / f"{raw_key}.mp4"
    scope = (planning_dir, board_id)
    with _guard:
        if scope in _running:
            raise ValueError("This storyboard already has a render in progress.")
        _running.add(scope)
    try:
        if record.is_file() and destination.is_file():
            saved = json.loads(record.read_text(encoding="utf-8"))
            if any(saved.get(field) != result[field] for field in ("model_id", "reference_files", "duration_s", "closing_frame")) or saved.get("prompt") != prompt or saved.get("closing_at_s") != closing_at:
                raise ValueError("Changes to the reviewed inputs require a new render request.")
            return saved
        if not raw.is_file():
            if requested.exists():
                raise ValueError("The previous model request has no confirmed result. Review its status before submitting another render.")
            requested.touch(exist_ok=False)
            run_generative_node(planning_dir, **args)
        else:
            recorded = json.loads((planning_dir / f"{raw_key}.video.json").read_text(encoding="utf-8"))
            if recorded.get("model") != model_id or recorded.get("prompt") != prompt or recorded.get("reference_assets") != quote["reference_files"]:
                raise ValueError("Changes to the reviewed inputs require a new render request.")
        _assemble(raw, destination, duration, audio, closing, closing_at, audio_layers=valid_layers)
        result.update(ok=True, dry_run=False, prompt=prompt, closing_at_s=closing_at)
        staged = record.with_suffix(".tmp")
        staged.write_text(json.dumps(result, indent=2), encoding="utf-8")
        staged.replace(record)
        return result
    finally:
        with _guard:
            _running.remove(scope)
