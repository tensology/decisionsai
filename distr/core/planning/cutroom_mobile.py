"""Phase 3: Mobile Cutroom Director & <=18 MB Cellular Preview Loop for Telegram."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
from typing import Any, Callable, Optional

from distr.core.integrations.telegram.life_sniffers import MobileConfirmationStore, mobile_confirmation_store

DEFAULT_MOBILE_PREVIEW_MB = 18.0


@dataclass(frozen=True)
class MobilePreviewResult:
    ok: bool
    preview_path: str = ""
    size_mb: float = 0.0
    error: str = ""


def render_mobile_preview(
    source_video_path: Path | str,
    *,
    max_mb: float = DEFAULT_MOBILE_PREVIEW_MB,
    output_dir: Optional[Path | str] = None,
    runner: Optional[Callable[..., subprocess.CompletedProcess]] = None,
) -> MobilePreviewResult:
    """Transcode a Cutroom render into a faststart 720p H.264 MP4 sized for instant Telegram playback."""
    src = Path(source_video_path).expanduser()
    if not src.is_file():
        return MobilePreviewResult(ok=False, error=f"Source video not found: {src}")

    ffmpeg = shutil.which("ffmpeg") if runner is None else "ffmpeg"
    if not ffmpeg:
        return MobilePreviewResult(ok=False, error="ffmpeg is not installed on this machine.")

    dest_dir = Path(output_dir).expanduser() if output_dir else (Path(tempfile.gettempdir()) / "decisions_ai_telegram")
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"{src.stem}_mobile_{int(time.time() * 1000)}.mp4"

    # Compute a conservative video bitrate cap to stay under max_mb (assuming up to 180s clip)
    target_kbps = max(450, min(2200, int((max_mb * 8192.0) / 180.0)))
    cmd = [
        ffmpeg,
        "-y",
        "-i",
        str(src),
        "-vf",
        "scale='min(1280,iw)':-2",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "26",
        "-maxrate",
        f"{target_kbps}k",
        "-bufsize",
        f"{target_kbps * 2}k",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-movflags",
        "+faststart",
        str(dest),
    ]
    exec_fn = runner if runner is not None else subprocess.run
    proc = exec_fn(cmd, capture_output=True, text=True, timeout=300)
    if proc.returncode != 0:
        return MobilePreviewResult(ok=False, error=(proc.stderr or proc.stdout or "ffmpeg preview failed").strip()[:400])

    size_mb = round(dest.stat().st_size / (1024 * 1024), 2) if dest.is_file() else 0.0
    return MobilePreviewResult(ok=True, preview_path=str(dest), size_mb=size_mb)


def build_cutroom_review_card(
    project_name: str,
    preview_path: Path | str,
    *,
    duration_s: float = 0.0,
    aspect: str = "16:9",
    confirmation_store: Optional[MobileConfirmationStore] = None,
) -> dict[str, Any]:
    """Build a Telegram video preview payload with single-use inline approval and export buttons."""
    store = confirmation_store if confirmation_store is not None else mobile_confirmation_store
    tok_4k, _ = store.propose(f"Cutroom 4K Export ({project_name})", {"project": project_name, "action": "export_4k"})
    tok_soc, _ = store.propose(f"Cutroom Social Export ({project_name})", {"project": project_name, "action": "export_social"})
    tok_cut, _ = store.propose(f"Cutroom Tighter Cut ({project_name})", {"project": project_name, "action": "tighter_cut"})
    tok_mus, _ = store.propose(f"Cutroom Swap Music ({project_name})", {"project": project_name, "action": "swap_music"})

    dur_label = f"{duration_s:.1f}s" if duration_s > 0 else "preview"
    caption = (
        f"Cutroom Preview: {project_name} ({aspect}, {dur_label})\n"
        "Tap below to approve full export or request a quick revision."
    )
    reply_markup = {
        "inline_keyboard": [
            [
                {"text": "Approve & Export 4K", "callback_data": f"mobconfirm:ok:{tok_4k}"},
                {"text": "Export 9:16 + 16:9", "callback_data": f"mobconfirm:ok:{tok_soc}"},
            ],
            [
                {"text": "Tighter Cut", "callback_data": f"mobconfirm:ok:{tok_cut}"},
                {"text": "Swap Music", "callback_data": f"mobconfirm:ok:{tok_mus}"},
            ],
        ]
    }
    return {
        "caption": caption,
        "video_path": str(preview_path),
        "reply_markup": reply_markup,
        "tokens": {"export_4k": tok_4k, "export_social": tok_soc, "tighter_cut": tok_cut, "swap_music": tok_mus},
    }


def dispatch_cutroom_mobile_action(payload: dict[str, Any]) -> dict[str, Any]:
    """Translate an approved Telegram Cutroom inline button payload into a structured Cutroom job spec."""
    project = str(payload.get("project") or "Cutroom Edit")
    action = str(payload.get("action") or "").strip().lower()
    plans = {
        "export_4k": {"preset": "4k_master", "formats": ["16:9"], "summary": f"Queued 4K master export for {project}."},
        "export_social": {"preset": "social_broadcast", "formats": ["16:9", "9:16", "1:1"], "summary": f"Queued 16:9 + 9:16 + 1:1 broadcast export for {project}."},
        "tighter_cut": {"preset": "tighten_pacing", "formats": [], "summary": f"Queued tighter-cut pacing pass for {project}."},
        "swap_music": {"preset": "swap_music_bed", "formats": [], "summary": f"Queued music-bed swap for {project}."},
    }
    spec = plans.get(action)
    if spec is None:
        return {"ok": False, "error": f"Unknown Cutroom mobile action: {action!r}"}
    return {"ok": True, "project": project, "action": action, **spec}


__all__ = [
    "DEFAULT_MOBILE_PREVIEW_MB",
    "MobilePreviewResult",
    "build_cutroom_review_card",
    "dispatch_cutroom_mobile_action",
    "render_mobile_preview",
]
