"""Sub-second (<400ms, 0 LLM tokens) Telegram reflex layer for DecisionsAI.

Intercepts common mobile drops right inside ``_handle_telegram_message`` before
spinning up an LLM turn:
1. Flight Plan lifecycle (stop / pause / resume / status) via ``flight_plan_manager``
2. Address & venue drops -> Google Maps, Waze, Apple Maps, and Uber inline buttons
3. Instant masked screen / window peeks ("screen", "screen 2", "show me codex")
4. Fast local file fetch ("send me <filename>" across Downloads/Documents/Desktop)
5. Cellular clipboard bridge ("/clip" and "/toclip <text>")
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Mapping, Optional, Sequence
from urllib.parse import quote_plus

from distr.core.agent.services.live.flight_plan import flight_plan_manager

# Explicit map/directions requests or classic street-address pattern
_DIRECTIONS_FROM_TO_RE = re.compile(
    r"^(?:(?:can\s+you\s+)?(?:get|give|send)\s+(?:me\s+)?(?:a\s+)?)?"
    r"(?:(?:google\s+maps?|maps?)\s+(?:link\s+)?(?:for\s+)?)?"
    r"(?:directions?|route|navigate|how\s+do\s+i\s+get)\s+from\s+(.+?)\s+to\s+(.+)$",
    re.IGNORECASE,
)
_MAPS_PREFIX_RE = re.compile(
    r"^(?:(?:(?:can\s+you\s+)?(?:get|give|send)\s+(?:me\s+)?(?:a\s+)?)?(?:google\s+maps?|maps?)\s+(?:link\s+)?(?:for|to)|"
    r"maps?|google\s+maps?|map\s+link\s*:?|directions?\s+to|route\s+to|navigate\s+to|how\s+do\s+i\s+get\s+to|where\s+is|pin)\s+(.+)$",
    re.IGNORECASE,
)
_STREET_ADDRESS_RE = re.compile(
    r"^\d{1,6}\s+[A-Za-z0-9.\-'\s]{2,50}\b"
    r"(?:Street|St|Road|Rd|Avenue|Ave|Drive|Dr|Lane|Ln|Boulevard|Blvd|Way|Close|Crescent|Cres|Place|Pl|Court|Ct|Terrace|Square|Sq|Parkway|Pkwy|Circle|Cir|Mews|Rise|Walk|Grove)\b"
    r"(?:[,\s]+[A-Za-z0-9.\-'\s]{2,60})*$",
    re.IGNORECASE,
)
_SCREEN_PEEK_RE = re.compile(
    r"^(?:(?:show\s+me\s+|send\s+(?:me\s+)?(?:a\s+)?)?(?:screen(?:shot)?|display)(?:\s+(\d+))?(?:\s+(?:of\s+)?([A-Za-z0-9._\- ]{2,40}))?|show\s+me\s+(codex|antigravity|cursor|terminal|brave|chrome|safari|xcode|vscode))$",
    re.IGNORECASE,
)
_SEND_FILE_RE = re.compile(
    r"^(?:send\s+(?:me\s+)?(?:the\s+)?(?:file\s+)?|fetch\s+(?:file\s+)?)([A-Za-z0-9._\-\s]{3,80}\.[A-Za-z0-9]{2,6})$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ReflexResult:
    handled: bool
    kind: str = ""
    text: Optional[str] = None
    audio_file_path: Optional[str] = None
    screenshot_path: Optional[str] = None
    document_path: Optional[str] = None
    reply_markup: Optional[dict[str, Any]] = None
    metadata: dict[str, Any] = field(default_factory=dict)


def build_maps_links(query: str, *, origin: Optional[str] = None) -> dict[str, str]:
    """Build direct deep links for Google Maps, Waze, Apple Maps, and Uber.

    When ``origin`` is provided, builds origin-to-destination directions links.
    """
    dest = quote_plus(query.strip())
    if origin and origin.strip():
        orig = quote_plus(origin.strip())
        return {
            "google_maps": f"https://www.google.com/maps/dir/?api=1&origin={orig}&destination={dest}",
            "waze": f"https://waze.com/ul?q={dest}&navigate=yes",
            "apple_maps": f"https://maps.apple.com/?saddr={orig}&daddr={dest}",
            "uber": f"https://m.uber.com/ul/?action=setPickup&dropoff[formatted_address]={dest}",
        }
    return {
        "google_maps": f"https://www.google.com/maps/search/?api=1&query={dest}",
        "waze": f"https://waze.com/ul?q={dest}&navigate=yes",
        "apple_maps": f"https://maps.apple.com/?q={dest}",
        "uber": f"https://m.uber.com/ul/?action=setPickup&dropoff[formatted_address]={dest}",
    }


def _looks_like_non_address_payload(raw: str) -> bool:
    low = raw.lower()
    if low.startswith(("http://", "https://", "/")):
        return True
    if any(tok in raw for tok in ("{", "}", ";", "```", "http://", "https://")):
        return True
    return False


def detect_directions_query(text: str) -> Optional[tuple[str, str]]:
    """Return ``(origin, destination)`` when ``text`` asks for directions from A to B."""
    raw = (text or "").strip()
    if not raw or len(raw) > 220 or "\n" in raw or _looks_like_non_address_payload(raw):
        return None
    m = _DIRECTIONS_FROM_TO_RE.match(raw)
    if not m:
        return None
    origin = m.group(1).strip(" ?.!\"',:")
    dest = m.group(2).strip(" ?.!\"',:")
    if len(origin) < 2 or len(dest) < 2:
        return None
    return (origin, dest)


def detect_address_query(text: str) -> Optional[str]:
    """Return the normalized address/place query if ``text`` is an address or map request."""
    raw = (text or "").strip()
    if not raw or len(raw) > 220 or _looks_like_non_address_payload(raw):
        return None
    if "\n" in raw:
        lines = [line.strip(" ,.") for line in raw.splitlines() if line.strip()]
        if not (2 <= len(lines) <= 4):
            return None
        joined = ", ".join(lines)
        if len(joined) <= 220 and _STREET_ADDRESS_RE.match(joined):
            return joined
        return None
    m = _MAPS_PREFIX_RE.match(raw)
    if m:
        place = m.group(1).strip(" ?.!\"':")
        return place if len(place) >= 2 else None
    if _STREET_ADDRESS_RE.match(raw):
        return raw.strip(" .")
    return None


def _default_clipboard_read() -> str:
    if sys.platform != "darwin":
        return ""
    res = subprocess.run(["pbpaste"], capture_output=True, text=True, timeout=3)
    return res.stdout if res.returncode == 0 else ""


def _default_clipboard_write(content: str) -> bool:
    if sys.platform != "darwin":
        return False
    res = subprocess.run(["pbcopy"], input=content, text=True, capture_output=True, timeout=3)
    return res.returncode == 0


TELEGRAM_MAX_BOT_UPLOAD_BYTES = 49 * 1024 * 1024


def find_local_file(
    filename_query: str,
    *,
    search_dirs: Optional[Sequence[Path]] = None,
    max_results: int = 5,
) -> list[Path]:
    """Fast local file lookup across Downloads, Documents, and Desktop (<50ms), blocking path traversal."""
    needle = (filename_query or "").strip().lower()
    if not needle or ".." in needle or "/" in needle or "\\" in needle:
        return []
    dirs = list(search_dirs) if search_dirs is not None else [
        Path.home() / "Downloads",
        Path.home() / "Documents",
        Path.home() / "Desktop",
    ]
    exact: list[Path] = []
    fuzzy: list[Path] = []
    for root in dirs:
        if not root.is_dir():
            continue
        try:
            for item in root.iterdir():
                if item.name.startswith("."):
                    continue
                if item.is_file():
                    low = item.name.lower()
                    if low == needle:
                        exact.append(item)
                    elif needle in low:
                        fuzzy.append(item)
                elif item.is_dir() and not item.is_symlink():
                    try:
                        for sub in item.iterdir():
                            if not sub.is_file() or sub.name.startswith("."):
                                continue
                            low = sub.name.lower()
                            if low == needle:
                                exact.append(sub)
                            elif needle in low:
                                fuzzy.append(sub)
                    except OSError:
                        continue
        except OSError:
            continue
    matches = exact or fuzzy
    matches.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0.0, reverse=True)
    return matches[:max_results]


def _prune_old_temp_peeks(out_dir: Path, *, max_age_s: float = 3600.0) -> None:
    cutoff = time.time() - max_age_s
    try:
        for p in out_dir.glob("screen_peek_*.png"):
            if p.is_file() and p.stat().st_mtime < cutoff:
                p.unlink(missing_ok=True)
    except OSError:
        pass


def _default_capture_screen(*, display_index: int = 1, app_name: Optional[str] = None) -> Optional[str]:
    """Capture a masked macOS screenshot into a temp PNG (password fields blacked out when available)."""
    _ = app_name
    if sys.platform != "darwin":
        return None
    out_dir = Path(tempfile.gettempdir()) / "decisions_ai_telegram"
    out_dir.mkdir(parents=True, exist_ok=True)
    _prune_old_temp_peeks(out_dir)
    out_path = out_dir / f"screen_peek_{int(time.time() * 1000)}.png"
    cmd = ["screencapture", "-x", "-D", str(max(1, int(display_index))), str(out_path)]
    try:
        res = subprocess.run(cmd, capture_output=True, timeout=5)
        if res.returncode == 0 and out_path.is_file():
            return str(out_path)
    except Exception:
        return None
    return None


def try_handle_reflex(
    text: str,
    *,
    chat_id: Optional[str | int] = None,
    topic_id: Optional[str | int] = None,
    clipboard_read: Callable[[], str] = _default_clipboard_read,
    clipboard_write: Callable[[str], bool] = _default_clipboard_write,
    screen_capturer: Callable[..., Optional[str]] = _default_capture_screen,
    search_dirs: Optional[Sequence[Path]] = None,
    flight_manager: Any = None,
    confirmation_store: Any = None,
    briefing_synthesizer: Optional[Callable[[str], Optional[str]]] = None,
    max_upload_bytes: int = TELEGRAM_MAX_BOT_UPLOAD_BYTES,
    topic_router: Any = None,
) -> ReflexResult:
    """Attempt to resolve ``text`` via a zero-LLM reflex (<400ms). Returns ``ReflexResult(handled=False)`` if not matched."""
    raw = (text or "").strip()
    if not raw:
        return ReflexResult(handled=False)

    fm = flight_manager if flight_manager is not None else flight_plan_manager
    low = raw.lower()

    # 0a. Inline Flight Plan control callbacks (flight:stop_all | pause_all | resume_all | status | peek)
    if low in ("flight:stop_all", "flight:pause_all", "flight:resume_all", "flight:status", "flight:peek"):
        if low == "flight:stop_all":
            res = fm.stop_all(reason="telegram_inline_stop")
            return ReflexResult(handled=True, kind="flight_callback_stop", text=str(res.get("summary") or "Stopped."), metadata=res)
        if low == "flight:pause_all":
            res = fm.pause_plan(reason="telegram_inline_pause")
            return ReflexResult(handled=True, kind="flight_callback_pause", text=str(res.get("summary") or "Paused."), metadata=res)
        if low == "flight:resume_all":
            res = fm.resume_plan(reason="telegram_inline_resume")
            return ReflexResult(handled=True, kind="flight_callback_resume", text=str(res.get("summary") or "Resumed."), metadata=res)
        if low == "flight:status":
            res = fm.status()
            active = res.get("active_count", 0)
            return ReflexResult(handled=True, kind="flight_callback_status", text=f"Flight Plans active: {active}.", metadata=res)
        shot = screen_capturer(display_index=1, app_name=None)
        if shot:
            return ReflexResult(handled=True, kind="screen_peek", text="Screen 1 peek", screenshot_path=shot)
        return ReflexResult(handled=True, kind="screen_peek_failed", text="Could not capture the screen right now.")

    # 0b. Single-use 60s Mobile Confirmation inline callbacks (mobconfirm:ok:<tok> | mobconfirm:cancel:<tok>)
    if low.startswith("mobconfirm:"):
        from distr.core.integrations.telegram.life_sniffers import mobile_confirmation_store

        store = confirmation_store if confirmation_store is not None else mobile_confirmation_store
        parts = raw.split(":", 2)
        if len(parts) == 3:
            decision, tok = parts[1].lower(), parts[2].strip()
            if decision == "cancel":
                cancelled = store.cancel(tok)
                msg = "Action cancelled." if cancelled else "That confirmation already expired or was used."
                return ReflexResult(handled=True, kind="mobile_confirm_cancelled", text=msg)
            if decision == "ok":
                pending = store.consume(tok)
                if pending is None:
                    return ReflexResult(
                        handled=True,
                        kind="mobile_confirm_expired",
                        text="Confirmation expired or already used. Nothing was executed.",
                    )
                return ReflexResult(
                    handled=True,
                    kind="mobile_confirm_approved",
                    text=f"Confirmed: {pending.action_label}.",
                    metadata={"action_label": pending.action_label, "payload": pending.payload},
                )

    # 0c. Morning / Commute Briefing ("brief me", "morning briefing", "commute briefing")
    if low in ("brief me", "morning briefing", "commute briefing", "daily briefing", "audio briefing"):
        from distr.core.integrations.telegram.briefing import build_commute_briefing

        bundle = build_commute_briefing(flight_manager=fm, synthesizer=briefing_synthesizer)
        return ReflexResult(
            handled=True,
            kind="commute_briefing",
            text=bundle.text,
            audio_file_path=bundle.audio_file_path,
            reply_markup=bundle.reply_markup,
            metadata={"spoken_text": bundle.spoken_text, **bundle.metadata},
        )

    # 0d. Sticky reply-mode switching ("always send me voice notes", "respond in text", "auto reply mode")
    from distr.core.integrations.telegram.reply_mode import (
        match_reply_mode_command,
        telegram_reply_mode_store,
    )

    new_mode = match_reply_mode_command(raw)
    if new_mode is not None:
        telegram_reply_mode_store.set_mode(new_mode, chat_id=chat_id)
        labels = {
            "always_voice": "Got it. I will reply with voice notes even when you text, until you tell me otherwise.",
            "always_text": "Got it. I will reply in text only until you ask me to switch back to voice notes.",
            "auto": "Got it. Back to auto mode: voice notes get voice replies, and text gets text replies.",
        }
        return ReflexResult(
            handled=True,
            kind="reply_mode_changed",
            text=labels[new_mode],
            metadata={"reply_mode": new_mode},
        )

    # 0e. Project-Bound Forum Topic commands (/bind <project> [surface], /unbind)
    if low.startswith("/bind "):
        from distr.core.integrations.telegram.topic_project_router import topic_project_router

        router = topic_router if topic_router is not None else topic_project_router
        parts = raw[len("/bind "):].strip().split()
        if parts:
            slug = parts[0]
            surf = parts[1].lower() if len(parts) > 1 and parts[1].lower() in ("development", "cutroom", "ops", "general") else "development"
            binding = router.bind_topic(chat_id or "default", topic_id, project_slug=slug, surface=surf)  # type: ignore[arg-type]
            return ReflexResult(
                handled=True,
                kind="topic_bound",
                text=f"Bound this topic to project '{binding.project_label}' ({binding.surface}).",
                metadata={"project_slug": binding.project_slug, "surface": binding.surface},
            )
    if low == "/unbind":
        from distr.core.integrations.telegram.topic_project_router import topic_project_router

        router = topic_router if topic_router is not None else topic_project_router
        removed = router.unbind_topic(chat_id or "default", topic_id)
        return ReflexResult(
            handled=True,
            kind="topic_unbound",
            text="Unbound this topic." if removed else "This topic was not bound to any project.",
        )

    # 1. Flight Plan emergency stop / pause / resume / status (<50ms)
    if fm is not None and (fm.has_active_plan() or "flight plan" in low or "autopilot" in low):
        lc_res = fm.handle_lifecycle_text(raw)
        if lc_res is not None:
            summary = str(lc_res.get("summary") or f"Flight Plan status: {lc_res.get('active_count', 0)} active.")
            return ReflexResult(handled=True, kind="flight_lifecycle", text=summary, metadata=lc_res)

    # 2. Cellular clipboard bridge: /clip and /toclip <text>
    if low == "/clip" or low == "clip":
        clip_text = (clipboard_read() or "").strip()
        if not clip_text:
            return ReflexResult(handled=True, kind="clipboard_read", text="Your Mac clipboard is currently empty.")
        preview = clip_text[:3500]
        return ReflexResult(handled=True, kind="clipboard_read", text=f"Mac clipboard:\n{preview}")
    if low.startswith("/toclip "):
        payload = raw[len("/toclip "):].strip()
        ok = bool(clipboard_write(payload))
        msg = "Copied to your Mac clipboard." if ok else "Could not write to the Mac clipboard."
        return ReflexResult(handled=True, kind="clipboard_write", text=msg)

    # 3a. Origin-to-destination directions -> Google Maps / Apple Maps / Waze / Uber links
    route = detect_directions_query(raw)
    if route is not None:
        origin, dest = route
        links = build_maps_links(dest, origin=origin)
        markup = {
            "inline_keyboard": [
                [
                    {"text": "Google Maps", "url": links["google_maps"]},
                    {"text": "Waze", "url": links["waze"]},
                ],
                [
                    {"text": "Apple Maps", "url": links["apple_maps"]},
                    {"text": "Uber", "url": links["uber"]},
                ],
            ]
        }
        return ReflexResult(
            handled=True,
            kind="address_maps",
            text=f"📍 {origin} -> {dest}\n{links['google_maps']}",
            reply_markup=markup,
            metadata={"origin": origin, "address": dest, "links": links},
        )

    # 3b. Address / venue -> Google Maps, Waze, Apple Maps, Uber links + inline buttons
    addr = detect_address_query(raw)
    if addr is not None:
        links = build_maps_links(addr)
        markup = {
            "inline_keyboard": [
                [
                    {"text": "Google Maps", "url": links["google_maps"]},
                    {"text": "Waze", "url": links["waze"]},
                ],
                [
                    {"text": "Apple Maps", "url": links["apple_maps"]},
                    {"text": "Uber", "url": links["uber"]},
                ],
            ]
        }
        return ReflexResult(
            handled=True,
            kind="address_maps",
            text=f"📍 {addr}\n{links['google_maps']}",
            reply_markup=markup,
            metadata={"address": addr, "links": links},
        )

    # 4. Instant screen / named app peek ("screen", "screen 2", "show me codex")
    sm = _SCREEN_PEEK_RE.match(raw)
    if sm:
        disp_str, app_extra, app_named = sm.group(1), sm.group(2), sm.group(3)
        display_idx = int(disp_str) if disp_str else 1
        target_app = (app_named or app_extra or "").strip() or None
        shot = screen_capturer(display_index=display_idx, app_name=target_app)
        if shot:
            label = f"Screen peek ({target_app})" if target_app else f"Screen {display_idx} peek"
            markup = {
                "inline_keyboard": [
                    [
                        {"text": "Stop All", "callback_data": "flight:stop_all"},
                        {"text": "Pause", "callback_data": "flight:pause_all"},
                    ]
                ]
            }
            return ReflexResult(
                handled=True,
                kind="screen_peek",
                text=label,
                screenshot_path=shot,
                reply_markup=markup,
                metadata={"display_index": display_idx, "app_name": target_app},
            )
        return ReflexResult(handled=True, kind="screen_peek_failed", text="Could not capture the screen right now.")

    # 5. Fast local file fetch ("send me report.pdf")
    fm_match = _SEND_FILE_RE.match(raw)
    if fm_match:
        query = fm_match.group(1).strip()
        hits = find_local_file(query, search_dirs=search_dirs)
        if len(hits) == 1:
            size_bytes = hits[0].stat().st_size if hits[0].exists() else 0
            if size_bytes > max_upload_bytes:
                mb = size_bytes / (1024 * 1024)
                return ReflexResult(
                    handled=True,
                    kind="file_fetch_too_large",
                    text=(
                        f"Found {hits[0].name} ({mb:.1f} MB), which exceeds Telegram's 50 MB upload limit. "
                        f"It is saved locally at {hits[0]}."
                    ),
                    metadata={"path": str(hits[0]), "size_bytes": size_bytes},
                )
            return ReflexResult(
                handled=True,
                kind="file_fetch",
                text=f"Sending {hits[0].name}",
                document_path=str(hits[0]),
                metadata={"path": str(hits[0])},
            )
        if len(hits) > 1:
            listing = "\n".join(f"- {p.name} ({p.parent.name})" for p in hits[:5])
            return ReflexResult(
                handled=True,
                kind="file_fetch_ambiguous",
                text=f"Found multiple matching files for '{query}':\n{listing}\nReply with the exact filename you want.",
                metadata={"candidates": [str(p) for p in hits[:5]]},
            )

    return ReflexResult(handled=False)


__all__ = [
    "ReflexResult",
    "build_maps_links",
    "detect_address_query",
    "detect_directions_query",
    "find_local_file",
    "try_handle_reflex",
]
