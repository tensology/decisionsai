"""Visual verification receipts: Playwright screenshots + short video packaged for harnesses and mobile review."""

from __future__ import annotations

import json
import logging
import mimetypes
import shutil
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_VIEWPORTS = (
    {"name": "desktop", "width": 1280, "height": 800},
    {"name": "mobile", "width": 390, "height": 844},
)


@dataclass
class VisualVerificationReceipt:
    receipt_id: str
    url: str
    created_at: str
    project_folder: str
    output_dir: str
    screenshots: list[dict[str, Any]] = field(default_factory=list)
    video_path: str = ""
    console_errors: list[str] = field(default_factory=list)
    page_errors: list[str] = field(default_factory=list)
    ok: bool = True
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def receipts_root(project_folder: str | Path) -> Path:
    root = Path(project_folder).expanduser().resolve() / ".decisions" / "visual-receipts"
    root.mkdir(parents=True, exist_ok=True)
    return root


def package_visual_receipt(
    *,
    url: str,
    project_folder: str | Path,
    screenshot_paths: list[str | Path] | None = None,
    video_path: str | Path | None = None,
    console_errors: list[str] | None = None,
    page_errors: list[str] | None = None,
    run_id: str | int | None = None,
) -> VisualVerificationReceipt:
    """Package existing screenshot and video files into a durable visual verification receipt."""
    receipt_id = f"vr_{run_id}_{uuid.uuid4().hex[:8]}" if run_id is not None else f"vr_{uuid.uuid4().hex[:10]}"
    out_dir = receipts_root(project_folder) / receipt_id
    out_dir.mkdir(parents=True, exist_ok=True)

    shots: list[dict[str, Any]] = []
    for idx, src in enumerate(screenshot_paths or []):
        src_path = Path(src).expanduser().resolve()
        if not src_path.is_file():
            continue
        dst_path = out_dir / src_path.name
        if src_path != dst_path:
            shutil.copy2(src_path, dst_path)
        shots.append(
            {
                "label": src_path.stem or f"shot_{idx + 1}",
                "path": str(dst_path),
                "mime": mimetypes.guess_type(str(dst_path))[0] or "image/png",
                "bytes": dst_path.stat().st_size,
            }
        )

    final_video = ""
    if video_path:
        vsrc = Path(video_path).expanduser().resolve()
        if vsrc.is_file():
            vdst = out_dir / vsrc.name
            if vsrc != vdst:
                shutil.copy2(vsrc, vdst)
            final_video = str(vdst)

    c_errs = [str(e) for e in (console_errors or []) if str(e).strip()]
    p_errs = [str(e) for e in (page_errors or []) if str(e).strip()]
    ok = bool(shots or final_video) and not p_errs
    summary = (
        f"Captured {len(shots)} screenshot(s)"
        + (" and 1 walkthrough video" if final_video else "")
        + f" for {url}"
        + (f" ({len(c_errs)} console error(s), {len(p_errs)} page error(s))" if (c_errs or p_errs) else " (0 errors)")
    )

    receipt = VisualVerificationReceipt(
        receipt_id=receipt_id,
        url=url,
        created_at=datetime.now(timezone.utc).isoformat(),
        project_folder=str(Path(project_folder).expanduser().resolve()),
        output_dir=str(out_dir),
        screenshots=shots,
        video_path=final_video,
        console_errors=c_errs,
        page_errors=p_errs,
        ok=ok,
        summary=summary,
    )
    (out_dir / "receipt.json").write_text(json.dumps(receipt.to_dict(), indent=2), encoding="utf-8")
    return receipt


def capture_visual_receipt(
    *,
    url: str,
    project_folder: str | Path,
    run_id: str | int | None = None,
    viewports: list[dict[str, Any]] | None = None,
    record_video: bool = True,
    wait_ms: int = 800,
    timeout_ms: int = 20000,
) -> VisualVerificationReceipt:
    """Render a live URL in headless Playwright, capturing screenshots and optional walkthrough video."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError("Playwright is not installed in this environment") from exc

    receipt_id = f"vr_{run_id}_{uuid.uuid4().hex[:8]}" if run_id is not None else f"vr_{uuid.uuid4().hex[:10]}"
    out_dir = receipts_root(project_folder) / receipt_id
    out_dir.mkdir(parents=True, exist_ok=True)

    vps = viewports or list(DEFAULT_VIEWPORTS)
    shots: list[dict[str, Any]] = []
    console_errors: list[str] = []
    page_errors: list[str] = []
    video_file = ""

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            for idx, vp in enumerate(vps):
                name = str(vp.get("name") or f"viewport_{idx + 1}")
                width = int(vp.get("width") or 1280)
                height = int(vp.get("height") or 800)
                ctx_kwargs: dict[str, Any] = {"viewport": {"width": width, "height": height}}
                if record_video and idx == 0:
                    ctx_kwargs["record_video_dir"] = str(out_dir)
                    ctx_kwargs["record_video_size"] = {"width": width, "height": height}
                context = browser.new_context(**ctx_kwargs)
                page = context.new_page()
                page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
                page.on("pageerror", lambda err: page_errors.append(str(err)))
                page.goto(url, wait_until="networkidle", timeout=timeout_ms)
                if wait_ms > 0:
                    page.wait_for_timeout(wait_ms)
                shot_path = out_dir / f"{name}.png"
                page.screenshot(path=str(shot_path), full_page=True)
                shots.append(
                    {
                        "label": name,
                        "path": str(shot_path),
                        "mime": "image/png",
                        "bytes": shot_path.stat().st_size,
                        "viewport": {"width": width, "height": height},
                    }
                )
                video_obj = page.video if (record_video and idx == 0) else None
                context.close()
                if video_obj is not None:
                    try:
                        video_file = str(video_obj.path())
                    except Exception:
                        pass
        finally:
            browser.close()

    ok = bool(shots) and not page_errors
    summary = (
        f"Verified {url}: {len(shots)} screenshot(s)"
        + (" + walkthrough video" if video_file else "")
        + f", {len(console_errors)} console error(s), {len(page_errors)} page error(s)."
    )
    receipt = VisualVerificationReceipt(
        receipt_id=receipt_id,
        url=url,
        created_at=datetime.now(timezone.utc).isoformat(),
        project_folder=str(Path(project_folder).expanduser().resolve()),
        output_dir=str(out_dir),
        screenshots=shots,
        video_path=video_file,
        console_errors=console_errors,
        page_errors=page_errors,
        ok=ok,
        summary=summary,
    )
    (out_dir / "receipt.json").write_text(json.dumps(receipt.to_dict(), indent=2), encoding="utf-8")
    return receipt


def visual_receipt_media_paths(receipt: VisualVerificationReceipt) -> list[dict[str, Any]]:
    """Return normalized artifact entries ready for harness feedback or Telegram/Remote delivery."""
    artifacts: list[dict[str, Any]] = []
    for shot in receipt.screenshots:
        artifacts.append(
            {
                "path": shot["path"],
                "kind": "image",
                "mime": shot.get("mime", "image/png"),
                "bytes": shot.get("bytes", 0),
                "label": shot.get("label", ""),
            }
        )
    if receipt.video_path:
        vp = Path(receipt.video_path)
        artifacts.append(
            {
                "path": str(vp),
                "kind": "video",
                "mime": mimetypes.guess_type(str(vp))[0] or "video/webm",
                "bytes": vp.stat().st_size if vp.exists() else 0,
                "label": "walkthrough",
            }
        )
    return artifacts
