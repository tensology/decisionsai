"""Tests for hardened, branded desktop and Telegram notifications."""

from __future__ import annotations

import json
import socket
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from distr.core import tensology_notify as tn


def test_no_osascript_in_notification_modules():
    """Script Editor / osascript must never be used for system notifications."""
    for rel in (
        "distr/core/tensology_notify.py",
        "distr/core/mempalace/selfimprove/memguard.py",
    ):
        source = Path(rel).read_text(encoding="utf-8")
        assert "display notification" not in source, f"Found raw osascript notification in {rel}"
        assert '["osascript"' not in source, f"Found osascript call in {rel}"


def test_build_thread_url_includes_chat_and_project(monkeypatch):
    monkeypatch.setenv("DECISIONS_WEB_PORT", "8765")
    assert tn.build_thread_url(42) == "http://127.0.0.1:8765/development?chat_id=42"
    assert tn.build_thread_url(42, project_id=9) == "http://127.0.0.1:8765/development?chat_id=42&project_id=9"
    assert tn.build_thread_url() == "http://127.0.0.1:8765/development"


def test_clean_notification_text_strips_markdown_and_truncates():
    raw = "**Done!**\n\n`fix_bug`   #123\x00  " + ("x" * 200)
    cleaned = tn.clean_notification_text(raw, max_len=40)
    assert "**" not in cleaned
    assert "`" not in cleaned
    assert "\n" not in cleaned
    assert "\x00" not in cleaned
    assert len(cleaned) <= 40
    assert cleaned.endswith("...")


def test_show_desktop_notification_sends_payload_to_native_socket_and_dedupes(monkeypatch):
    import shutil
    import tempfile

    short_dir = Path(tempfile.mkdtemp(prefix="dn_", dir="/tmp"))
    sock_path = short_dir / "n.sock"
    received: list[dict] = []

    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(sock_path))
    server.listen(4)
    server.settimeout(2.0)

    def _accept_one():
        try:
            conn, _ = server.accept()
            with conn:
                data = conn.recv(8192)
                if data:
                    received.append(json.loads(data.decode("utf-8")))
        except OSError:
            pass

    t = threading.Thread(target=_accept_one, daemon=True)
    t.start()

    monkeypatch.setattr(tn, "_notifications_disabled", lambda: False)
    monkeypatch.setattr(tn, "_notifier_socket_path", lambda: sock_path)
    monkeypatch.setattr(tn.sys, "platform", "darwin")
    tn.clear_notification_dedupe_caches()

    try:
        ok1 = tn.show_desktop_notification(
            "Work completed",
            "Finished **auth fix**",
            subtitle="DecisionsAI",
            url="http://127.0.0.1:8765/development?chat_id=77",
            thread_id="77",
            group_id="thread-77-completed",
            sound=True,
        )
        # Immediate duplicate within dedupe window must be suppressed
        ok2 = tn.show_desktop_notification(
            "Work completed",
            "Finished **auth fix**",
            subtitle="DecisionsAI",
            url="http://127.0.0.1:8765/development?chat_id=77",
            thread_id="77",
            group_id="thread-77-completed",
            sound=True,
        )
        t.join(timeout=2.0)
    finally:
        server.close()
        shutil.rmtree(short_dir, ignore_errors=True)

    assert ok1 is True
    assert ok2 is False
    assert len(received) == 1
    payload = received[0]
    assert payload["title"] == "Work completed"
    assert payload["subtitle"] == "DecisionsAI"
    assert payload["body"] == "Finished auth fix"
    assert payload["url"] == "http://127.0.0.1:8765/development?chat_id=77"
    assert payload["thread_id"] == "77"
    assert payload["group_id"] == "thread-77-completed"
    assert payload["sound"] is True


def test_notify_thread_needs_attention_completed_sends_desktop_and_telegram(monkeypatch):
    desktop_calls: list[tuple] = []
    tg_sent: list[str] = []

    fake_mgr = SimpleNamespace(
        telegram_user_id=984897897,
        is_connected=lambda: True,
        send_to_telegram=lambda text="", **kw: tg_sent.append(text),
    )

    monkeypatch.setattr(tn, "_notifications_disabled", lambda: False)
    monkeypatch.setattr(
        tn,
        "show_desktop_notification",
        lambda title, msg, **kw: desktop_calls.append((title, msg, kw)) or True,
    )
    monkeypatch.setattr("distr.core.settings.load_settings_from_db", lambda: {"initiative_allow_telegram": True})
    monkeypatch.setattr("distr.core.kanban.ticket_workflow_engagement._telegram_manager_from_app", lambda: fake_mgr)
    monkeypatch.setenv("DECISIONS_WEB_PORT", "8765")
    tn.clear_notification_dedupe_caches()

    # Run Telegram send synchronously in test
    orig_send = tn.send_telegram_notification
    monkeypatch.setattr(
        tn,
        "send_telegram_notification",
        lambda *a, **kw: orig_send(*a, **{**kw, "async_send": False}),
    )

    tn.notify_thread_needs_attention(
        project_name="DecisionsAI",
        thread_title="Harden notifications",
        status="completed",
        summary="All 12 tests passed",
        chat_id=55,
        project_id=9,
    )

    assert len(desktop_calls) == 1
    title, body, kw = desktop_calls[0]
    assert title == "Work completed"
    assert "Harden notifications" in body
    assert kw["subtitle"] == "DecisionsAI"
    assert kw["url"] == "http://127.0.0.1:8765/development?chat_id=55&project_id=9"
    assert kw["thread_id"] == "55"

    assert len(tg_sent) == 1
    assert "Work completed (DecisionsAI)" in tg_sent[0]
    assert "Harden notifications" in tg_sent[0]
    assert "Thread #55" in tg_sent[0]


def test_send_telegram_notification_respects_disabled_setting(monkeypatch):
    tg_sent: list[str] = []
    fake_mgr = SimpleNamespace(
        telegram_user_id=984897897,
        is_connected=lambda: True,
        send_to_telegram=lambda text="", **kw: tg_sent.append(text),
    )
    monkeypatch.setattr(tn, "_notifications_disabled", lambda: False)
    monkeypatch.setattr("distr.core.settings.load_settings_from_db", lambda: {"initiative_allow_telegram": False})
    monkeypatch.setattr("distr.core.kanban.ticket_workflow_engagement._telegram_manager_from_app", lambda: fake_mgr)
    tn.clear_notification_dedupe_caches()

    ok = tn.send_telegram_notification("Work completed", "Done", async_send=False)
    assert ok is False
    assert tg_sent == []


def test_decisions_notifier_bundle_built_with_icon():
    bundle = Path("native/decisions_notifier/DecisionsNotifier.app")
    assert (bundle / "Contents" / "Info.plist").is_file()
    assert (bundle / "Contents" / "MacOS" / "DecisionsNotifier").is_file()
    assert (bundle / "Contents" / "Resources" / "icon.icns").is_file()
    plist = (bundle / "Contents" / "Info.plist").read_text(encoding="utf-8")
    assert "com.tensology.decisionsai.notifier" in plist
    assert "<string>DecisionsAI</string>" in plist
