"""Hardened, congruent desktop and Telegram notifications for DecisionsAI.

Replaces raw ``osascript`` ("Script Editor") notifications with a native
branded macOS helper bundle (``native/decisions_notifier/DecisionsNotifier.app``)
that carries the DecisionsAI app icon and opens the exact Development thread
when clicked, plus a Qt tray fallback and hardened Telegram forwarding.

Everything here is best-effort: a missing sound file, an unsupported desktop
platform, an offline Telegram connection, or a denied notification permission
must never block work execution.
"""

from __future__ import annotations

import collections
import json
import logging
import os
import re
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)

SOUND_FILENAME = "blip.mp3"
TITLE = "DecisionsAI"
_proposal_seen: collections.OrderedDict[str, bool] = collections.OrderedDict()
_proposal_lock = threading.Lock()
_proposal_last_sound = 0.0

_desktop_seen: collections.OrderedDict[str, float] = collections.OrderedDict()
_desktop_lock = threading.Lock()
_DESKTOP_DEDUPE_WINDOW_S = 15.0

_telegram_seen: collections.OrderedDict[str, float] = collections.OrderedDict()
_telegram_lock = threading.Lock()
_TELEGRAM_DEDUPE_WINDOW_S = 30.0

_tray_last_url_lock = threading.Lock()
_tray_last_url = ""
_tray_signal_connected = False

_MD_RE = re.compile(r"[`*_#]+")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def _notifications_disabled() -> bool:
    """True when alerts should be suppressed (tests, or explicit opt-out)."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return True
    raw = os.environ.get("DECISIONS_TENSOLOGY_NOTIFY")
    if raw is not None and raw.strip().lower() in {"0", "false", "no", "off"}:
        return True
    return False


def _project_root() -> Path:
    # distr/core/tensology_notify.py -> repository root is three levels up.
    return Path(__file__).resolve().parents[2]


def _sound_path() -> Path:
    return _project_root() / "assets" / "sounds" / SOUND_FILENAME


def _notifier_app_bundle() -> Path:
    return _project_root() / "native" / "decisions_notifier" / "DecisionsNotifier.app"


def _notifier_socket_path() -> Path:
    env_path = os.environ.get("DECISIONS_NOTIFIER_SOCK", "").strip()
    if env_path:
        return Path(env_path)
    return Path.home() / ".decisions" / "run" / "notifier.sock"


def _web_port() -> int:
    try:
        from distr.gui.web.server import get_unified_server

        server = get_unified_server()
        port = getattr(server, "port", None)
        if port:
            return int(port)
    except Exception:
        pass
    try:
        return int(os.environ.get("DECISIONS_WEB_PORT", "8765"))
    except ValueError:
        return 8765


def build_thread_url(chat_id: int | None = None, *, project_id: int | None = None) -> str:
    """Build a direct local URL that opens the exact Development thread."""
    base = f"http://127.0.0.1:{_web_port()}/development"
    params: list[str] = []
    if chat_id is not None:
        try:
            params.append(f"chat_id={int(chat_id)}")
        except (TypeError, ValueError):
            pass
    if project_id is not None:
        try:
            params.append(f"project_id={int(project_id)}")
        except (TypeError, ValueError):
            pass
    return f"{base}?{'&'.join(params)}" if params else base


def clean_notification_text(value: Any, max_len: int = 180) -> str:
    """Sanitize and trim text so system banners stay crisp and congruent."""
    text = str(value or "")
    text = _CTRL_RE.sub(" ", text)
    text = _MD_RE.sub("", text)
    text = " ".join(text.split()).strip()
    if len(text) > max_len:
        return text[: max(1, max_len - 3)].rstrip() + "..."
    return text


def _dedupe_allow(
    cache: collections.OrderedDict[str, float],
    lock: threading.Lock,
    key: str,
    window_s: float,
) -> bool:
    if not key or window_s <= 0:
        return True
    now = time.monotonic()
    with lock:
        prev = cache.get(key)
        if prev is not None and (now - prev) < window_s:
            return False
        cache[key] = now
        cache.move_to_end(key)
        while len(cache) > 512:
            cache.popitem(last=False)
    return True


def clear_notification_dedupe_caches() -> None:
    """Clear in-memory notification dedupe caches (primarily for tests)."""
    with _desktop_lock:
        _desktop_seen.clear()
    with _telegram_lock:
        _telegram_seen.clear()


def play_incoming_sound(*, sound_path=None) -> None:
    """Play the short incoming chime in a background thread. Never raises."""
    if _notifications_disabled():
        return
    sound = Path(sound_path) if sound_path is not None else _sound_path()
    if not sound.is_file():
        logger.debug("Incoming sound missing: %s", sound)
        return

    def _play() -> None:
        try:
            if sys.platform == "darwin":
                subprocess.Popen(
                    ["afplay", str(sound)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    stdin=subprocess.DEVNULL,
                )
                return
            if sys.platform.startswith("linux"):
                for player in (
                    ["paplay", str(sound)],
                    ["aplay", "-q", str(sound)],
                    ["mpg123", "-q", str(sound)],
                    ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet", str(sound)],
                ):
                    try:
                        subprocess.Popen(
                            player,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            stdin=subprocess.DEVNULL,
                        )
                        return
                    except FileNotFoundError:
                        continue
        except Exception:
            logger.debug("Incoming sound could not be played", exc_info=True)

    threading.Thread(target=_play, daemon=True).start()


def notify_proposal_created(event: dict[str, Any]) -> None:
    """One configured chime per new proposal, independent of open browser tabs."""
    global _proposal_last_sound
    key = str(event.get("request_id") or "")
    if not key:
        return
    with _proposal_lock:
        if key in _proposal_seen:
            return
        _proposal_seen[key] = True
        while len(_proposal_seen) > 1024:
            _proposal_seen.popitem(last=False)
        now = time.monotonic()
        play = now - _proposal_last_sound >= 1.2
        if play:
            _proposal_last_sound = now
    from distr.core.settings import load_settings_from_db
    from distr.core.notification_sounds import resolve_slug, NOTIFICATION_SOUNDS, sounds_dir

    settings = load_settings_from_db()
    if not settings.get("incoming_proposal_sound_enabled", True) or not play:
        return
    slug = resolve_slug(settings.get("notification_sound"))
    chosen = next(item for item in NOTIFICATION_SOUNDS if item["slug"] == slug)
    if chosen["file"]:
        play_incoming_sound(sound_path=sounds_dir() / chosen["file"])


def _send_via_notifier_socket(payload_bytes: bytes, sock_path: Path) -> bool:
    if not sock_path.exists():
        return False
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(0.5)
        sock.connect(str(sock_path))
        sock.sendall(payload_bytes)
        return True
    except OSError:
        return False
    finally:
        try:
            sock.close()
        except OSError:
            pass


def _deliver_macos_native(payload: dict[str, Any]) -> bool:
    """Deliver via the branded DecisionsNotifier.app (never Script Editor / osascript)."""
    payload_json = json.dumps(payload, ensure_ascii=False)
    sock_path = _notifier_socket_path()
    if _send_via_notifier_socket(payload_json.encode("utf-8"), sock_path):
        return True

    app_bundle = _notifier_app_bundle()
    if not app_bundle.is_dir():
        logger.debug("DecisionsNotifier.app not built at %s", app_bundle)
        return False

    try:
        subprocess.Popen(
            ["open", "-g", "-a", str(app_bundle), "--args", "--payload-json", payload_json],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
        )
        return True
    except Exception:
        logger.debug("Failed to launch DecisionsNotifier.app", exc_info=True)
        return False


def _deliver_qt_tray(title: str, message: str, *, subtitle: str = "", url: str = "") -> bool:
    """Fallback to the live DecisionsAI QSystemTrayIcon with click-to-open URL."""
    global _tray_last_url, _tray_signal_connected
    try:
        from PySide6 import QtWidgets

        app = QtWidgets.QApplication.instance()
        if app is None:
            return False
        oracle = getattr(app, "oracle_window", None)
        tray = getattr(oracle, "tray_icon", None) if oracle is not None else None
        if tray is None or not tray.isVisible():
            return False

        with _tray_last_url_lock:
            _tray_last_url = url
            if not _tray_signal_connected:
                def _on_tray_message_clicked() -> None:
                    with _tray_last_url_lock:
                        target = _tray_last_url
                    if target:
                        try:
                            webbrowser.open(target)
                        except Exception:
                            pass

                tray.messageClicked.connect(_on_tray_message_clicked)
                _tray_signal_connected = True

        body = f"{subtitle} - {message}" if subtitle else message
        tray.showMessage(
            title,
            body,
            QtWidgets.QSystemTrayIcon.MessageIcon.Information,
            7000,
        )
        return True
    except Exception:
        logger.debug("Qt tray notification fallback unavailable", exc_info=True)
        return False


def show_desktop_notification(
    title: str,
    message: str,
    *,
    subtitle: str = "",
    url: str = "",
    thread_id: str | None = None,
    group_id: str | None = None,
    sound: bool = False,
    dedupe_key: str | None = None,
) -> bool:
    """Show a native, branded DecisionsAI desktop notification. Never raises.

    On macOS, routes through ``DecisionsNotifier.app`` (DecisionsAI icon +
    click opens ``url``) with a Qt tray fallback. Never invokes ``osascript`` /
    Script Editor.
    """
    if _notifications_disabled():
        return False

    clean_title = clean_notification_text(title or TITLE, max_len=80) or TITLE
    clean_subtitle = clean_notification_text(subtitle, max_len=80)
    clean_body = clean_notification_text(message or "Update from DecisionsAI", max_len=220)
    target_url = str(url or "").strip() or build_thread_url()

    key = dedupe_key if dedupe_key is not None else f"{clean_title}|{clean_subtitle}|{clean_body}|{thread_id or ''}"
    if key and not _dedupe_allow(_desktop_seen, _desktop_lock, key, _DESKTOP_DEDUPE_WINDOW_S):
        return False

    if sys.platform == "darwin":
        payload = {
            "title": clean_title,
            "subtitle": clean_subtitle,
            "body": clean_body,
            "url": target_url,
            "thread_id": str(thread_id) if thread_id is not None else "",
            "group_id": str(group_id) if group_id is not None else "",
            "sound": bool(sound),
        }
        if _deliver_macos_native(payload):
            return True
        return _deliver_qt_tray(clean_title, clean_body, subtitle=clean_subtitle, url=target_url)

    if sys.platform.startswith("linux"):
        try:
            body_text = f"{clean_subtitle}: {clean_body}" if clean_subtitle else clean_body
            subprocess.Popen(
                ["notify-send", "--app-name=DecisionsAI", clean_title, body_text],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
            )
            return True
        except Exception:
            logger.debug("Linux notify-send failed", exc_info=True)
            return _deliver_qt_tray(clean_title, clean_body, subtitle=clean_subtitle, url=target_url)

    return _deliver_qt_tray(clean_title, clean_body, subtitle=clean_subtitle, url=target_url)


def _invoke_desktop_fn(fn: Callable[..., Any], title: str, message: str, **kwargs: Any) -> Any:
    """Call a desktop notifier while staying compatible with 2-arg test mocks."""
    try:
        return fn(title, message, **kwargs)
    except TypeError:
        return fn(title, message)


def send_telegram_notification(
    heading: str,
    body: str,
    *,
    project_name: str = "",
    chat_id: int | None = None,
    url: str = "",
    dedupe_key: str | None = None,
    async_send: bool = True,
) -> bool:
    """Forward a system notification to Telegram when enabled and connected.

    Respects ``initiative_allow_telegram`` in settings and checks the active
    ``TelegramWebSocketManager`` connection. Never raises.
    """
    if _notifications_disabled():
        return False

    try:
        from distr.core.settings import load_settings_from_db

        settings = load_settings_from_db() or {}
    except Exception:
        logger.debug("Telegram notification skipped: could not load settings", exc_info=True)
        return False

    if not settings.get("initiative_allow_telegram", False):
        logger.debug("Telegram notification skipped: initiative_allow_telegram is disabled")
        return False

    try:
        from distr.core.kanban.ticket_workflow_engagement import _telegram_manager_from_app

        manager = _telegram_manager_from_app()
    except Exception:
        manager = None

    if manager is None:
        logger.info("Telegram notification skipped: Telegram manager unavailable")
        return False

    uid = getattr(manager, "telegram_user_id", None)
    try:
        has_user = bool(uid and int(uid) > 0)
    except (TypeError, ValueError):
        has_user = False

    if not has_user:
        logger.info("Telegram notification skipped: no linked Telegram user_id")
        return False

    is_connected = False
    try:
        is_connected = bool(manager.is_connected())
    except Exception:
        is_connected = False

    if not is_connected:
        logger.warning("Telegram notification skipped: Telegram WebSocket is not connected")
        return False

    clean_heading = clean_notification_text(heading or TITLE, max_len=100)
    clean_project = clean_notification_text(project_name, max_len=80)
    clean_body = clean_notification_text(body, max_len=400)

    key = dedupe_key if dedupe_key is not None else f"tg|{clean_heading}|{clean_project}|{clean_body}|{chat_id or ''}"
    if key and not _dedupe_allow(_telegram_seen, _telegram_lock, key, _TELEGRAM_DEDUPE_WINDOW_S):
        return False

    header = f"{clean_heading} ({clean_project})" if clean_project else clean_heading
    lines = [header]
    if clean_body:
        lines.append(clean_body)
    if chat_id is not None:
        lines.append(f"Thread #{chat_id}")
    message_text = "\n".join(lines)

    def _dispatch() -> None:
        try:
            manager.send_to_telegram(text=message_text)
            logger.info("Sent Telegram system notification: %s", header)
        except Exception:
            logger.warning("Failed to send Telegram system notification: %s", header, exc_info=True)

    if async_send:
        threading.Thread(target=_dispatch, name="TelegramSystemNotify", daemon=True).start()
    else:
        _dispatch()
    return True


def _human_thread_summary(summary: str, *, status: str = "completed") -> str:
    """Extract a complete, human-readable outcome sentence without mid-word truncation."""
    raw = str(summary or "").strip()
    if not raw:
        return ""
    try:
        from distr.core.telegram_run_record import _telegram_summary

        kind = "failure" if status == "failed" else ("input" if status in {"waiting", "blocked"} else "success")
        extracted = _telegram_summary(raw, kind, title="")
        if extracted:
            return extracted
    except Exception:
        pass
    # Fallback: strip boilerplate and keep whole sentences up to 320 chars (never chop mid-word).
    text = re.sub(r"^\s*\d{1,3}%\s*done\.?\s*", "", raw, flags=re.I)
    text = re.sub(r"(?i)Checks were skipped:\s*no checks were required for this request,\s*and no checks ran\.?\s*", "", text)
    text = re.sub(r"(?i)no checks were required for this request,?\s*and no checks ran\.?\s*", "", text)
    text = re.sub(r"\s+", " ", text).replace("\u2014", " - ").replace("\u2013", "-").strip()
    if len(text) <= 320:
        return text
    sentences = re.split(r"(?<=[.!?])\s+", text)
    kept: list[str] = []
    used = 0
    for s in sentences:
        if not s:
            continue
        extra = len(s) + (1 if kept else 0)
        if used + extra > 320:
            break
        kept.append(s)
        used += extra
    if kept:
        return " ".join(kept)
    cut = text[:320].rfind(" ")
    return (text[:cut] if cut > 40 else text[:320]).rstrip(" ,;:-") + "."


def notify_thread_needs_attention(
    *,
    project_name: str = "",
    thread_title: str = "",
    status: str = "waiting",
    summary: str = "",
    chat_id: int | None = None,
    project_id: int | None = None,
    notify_telegram: bool = True,
    respect_idle_handoff: bool = False,
    origin_surface: str = "desktop",
    handoff_router: Any = None,
) -> None:
    """Show a native branded desktop notification (and optional coalesced Telegram update) for a thread."""
    normalized_status = str(status or "").strip().lower()
    label_map = {
        "completed": "Work completed",
        "waiting": "Waiting for input",
        "blocked": "Thread blocked",
        "failed": "Thread failed",
    }
    heading = label_map.get(normalized_status, "Thread needs attention")
    clean_project = clean_notification_text(project_name, max_len=80)
    raw_title = str(thread_title or "").strip()
    if not raw_title and chat_id is not None:
        try:
            from distr.core.db import Chat, get_session
            with get_session() as db:
                chat_row = db.get(Chat, int(chat_id))
                if chat_row and getattr(chat_row, "title", None):
                    raw_title = str(chat_row.title).strip()
        except Exception:
            pass
    if re.match(r"^Thread\s*#?\d+$", raw_title, re.I):
        raw_title = ""
    title_part = clean_notification_text(raw_title or clean_project or "Scheduled work", max_len=100)
    human_detail = _human_thread_summary(summary, status=normalized_status)
    desktop_detail = clean_notification_text(human_detail or summary, max_len=160)
    prefix = f"{clean_project}: " if clean_project and clean_project.casefold() not in title_part.casefold() else ""
    body = f"{prefix}{title_part}"
    if desktop_detail:
        body = f"{body} - {desktop_detail}"

    send_desktop = True
    send_tg = bool(notify_telegram)
    if respect_idle_handoff:
        try:
            from distr.core.integrations.telegram.surface_handoff import surface_handoff_router

            router = handoff_router if handoff_router is not None else surface_handoff_router
            urgency = "critical" if normalized_status in {"blocked", "failed"} else "normal"
            decision = router.decide_surface(origin_surface=origin_surface, urgency=urgency)
            send_desktop = decision.target in ("desktop", "both")
            send_tg = bool(notify_telegram) and decision.target in ("telegram", "both")
        except Exception:
            pass

    target_url = build_thread_url(chat_id, project_id=project_id)
    group_id = f"thread-{chat_id}-{normalized_status}" if chat_id is not None else None
    if send_desktop:
        _invoke_desktop_fn(
            show_desktop_notification,
            heading,
            body,
            subtitle=clean_project,
            url=target_url,
            thread_id=str(chat_id) if chat_id is not None else None,
            group_id=group_id,
            sound=normalized_status in {"waiting", "blocked", "failed"},
        )
    if send_tg:
        # Route through the coalesced Telegram work digest so morning batches arrive
        # as one human-readable update instead of raw Thread #NNN spam.
        try:
            from distr.core.kanban.ticket_workflow_engagement import _telegram_manager_from_app
            from distr.core.settings import load_settings_from_db
            from distr.core.telegram_run_record import work_digest_for

            settings = load_settings_from_db() or {}
            manager = _telegram_manager_from_app() if settings.get("initiative_allow_telegram", False) else None
            if manager is not None and manager.is_connected():
                label = f"{clean_project} ({title_part})" if (clean_project and clean_project.casefold() not in title_part.casefold()) else title_part
                line = f"{label}: {human_detail}" if human_detail else f"{label}: Finished cleanly."
                kind = "failure" if normalized_status == "failed" else ("input" if normalized_status in {"waiting", "blocked"} else "success")
                dedupe_key = f"thread:{chat_id}:{normalized_status}" if chat_id is not None else f"{clean_project}:{title_part}:{normalized_status}"
                work_digest_for(manager).enqueue(
                    key=dedupe_key,
                    text=line,
                    kind=kind,
                    project_name=clean_project,
                    title=title_part,
                )
                return
        except Exception:
            logger.debug("Coalesced Telegram digest unavailable; falling back", exc_info=True)
        tg_body = f"{title_part}: {human_detail}" if human_detail else title_part
        send_telegram_notification(
            heading,
            tg_body,
            project_name=clean_project,
            chat_id=None,
            url=target_url,
            dedupe_key=f"tg-thread-{chat_id}-{normalized_status}-{title_part}",
        )


def notify_tensology_ticket_incoming(
    *,
    ticket: dict[str, Any] | None = None,
    project: dict[str, Any] | None = None,
    chat_id: int | None = None,
    notify_telegram: bool = True,
) -> None:
    """Alert the user that a Tensology ticket has arrived and is being worked.

    Shows a branded desktop notification naming the project and ticket (clicking
    opens the thread) and forwards to Telegram when enabled.
    """
    ticket = ticket or {}
    project = project or {}
    reference = str(ticket.get("reference") or ticket.get("id") or "").strip()
    title = clean_notification_text(ticket.get("title") or "Incoming ticket", max_len=120)
    project_name = clean_notification_text(
        project.get("name") or ticket.get("project_name") or "",
        max_len=80,
    )
    project_id = project.get("id") if isinstance(project.get("id"), int) else None

    heading = f"Incoming ticket {reference}".strip() if reference else "Incoming ticket"
    body = f"{project_name}: {title}" if project_name else title
    if chat_id:
        body = f"{body} (thread {chat_id})"

    target_url = build_thread_url(chat_id, project_id=project_id)
    _invoke_desktop_fn(
        show_desktop_notification,
        heading,
        body,
        subtitle=project_name,
        url=target_url,
        thread_id=str(chat_id) if chat_id is not None else None,
        group_id=f"ticket-{reference or chat_id or 'incoming'}",
    )
    if notify_telegram:
        send_telegram_notification(
            heading,
            title,
            project_name=project_name,
            chat_id=chat_id,
            url=target_url,
            dedupe_key=f"tg-ticket-{reference or title}-{chat_id or ''}",
        )
    try:
        from distr.core.orchestration_events import emit_user_notification

        emit_user_notification(
            channel="desktop",
            text=f"{heading} - {body}",
            ticket_id=ticket.get("id") if isinstance(ticket.get("id"), int) else None,
            project_id=project_id,
            payload={"source": "tensology", "reference": reference, "thread_id": str(chat_id or "")},
        )
    except Exception:
        logger.debug("Incoming ticket notification ledger entry failed", exc_info=True)


def send_dev_proof_packet_notification(
    packet: Any,
    *,
    origin_surface: str = "desktop",
    respect_idle_handoff: bool = True,
    handoff_router: Any = None,
    topic_router: Any = None,
    telegram_manager: Any = None,
    confirmation_store: Any = None,
) -> dict[str, Any]:
    """Deliver a Phase 4 Development Proof Packet using Phase 1 Idle-Mac Handoff and Phase 2 Topic routing."""
    from distr.core.integrations.telegram.dev_proof_packet import format_proof_packet
    from distr.core.integrations.telegram.surface_handoff import surface_handoff_router
    from distr.core.integrations.telegram.topic_project_router import topic_project_router

    h_router = handoff_router if handoff_router is not None else surface_handoff_router
    t_router = topic_router if topic_router is not None else topic_project_router
    urgency = "critical" if int(getattr(packet, "tests_failed", 0) or 0) > 0 else "normal"
    decision = (
        h_router.decide_surface(origin_surface=origin_surface, urgency=urgency)
        if respect_idle_handoff
        else None
    )
    target = decision.target if decision is not None else "both"
    rendered = format_proof_packet(packet, confirmation_store=confirmation_store)
    binding = t_router.find_topic_for_project(getattr(packet, "project_label", ""), surface="development")

    sent_desktop = False
    sent_telegram = False
    if target in ("desktop", "both"):
        _invoke_desktop_fn(
            show_desktop_notification,
            f"{getattr(packet, 'project_label', 'Development')} - {getattr(packet, 'thread_title', 'Update')}",
            rendered["text"][:160],
            subtitle=getattr(packet, "project_label", ""),
        )
        sent_desktop = True

    if target in ("telegram", "both") and telegram_manager is not None:
        telegram_manager.send_to_telegram(
            text=rendered["text"],
            screenshot_path=rendered.get("screenshot_path"),
            reply_markup=rendered.get("reply_markup"),
        )
        sent_telegram = True

    return {
        "ok": True,
        "target": target,
        "sent_desktop": sent_desktop,
        "sent_telegram": sent_telegram,
        "topic_id": binding.topic_id if binding is not None else None,
        "tokens": rendered.get("tokens") or {},
    }
