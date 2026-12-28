"""Regression tests for Telegram photo attachment handoff and ImageGeneratorTool wiring."""

from __future__ import annotations

import threading
import time

from distr.core.agent.tool_intents import forced_tool_names_for_text
from distr.core.agent.tools.vision.image_generator import ImageGeneratorTool


def test_tool_intents_routes_regenerate_and_redesign_to_image_generator():
    prompt = (
        "I was wondering if you could regenerate that, the bottom, I don't know what it's called, "
        "but it's like bamboo slats. It needs to be redesigned in such a way where it looks like a gym."
    )
    hints = forced_tool_names_for_text(prompt)
    assert "image_generator" in hints

    assert "image_generator" in forced_tool_names_for_text("generate an image of a sunset over Cape Town")
    assert "image_generator" in forced_tool_names_for_text("edit this photo to add green shade cloth")
    assert "image_generator" in forced_tool_names_for_text(
        "re-render that. I had a Roman chair in the background, I don't know if you can see it. Just make those mods."
    )


def test_image_context_persists_uploaded_and_generated_images(tmp_path, monkeypatch):
    import distr.core.agent.tools.vision.image_generator as ig

    ctx_file = tmp_path / "last_image_context.json"
    monkeypatch.setattr(ig, "_IMAGE_CONTEXT_FILE", ctx_file)
    orig = tmp_path / "orig.jpg"
    gen = tmp_path / "gen.png"
    orig.write_bytes(b"\xff\xd8\xff\xd9")
    gen.write_bytes(b"\x89PNG\r\n\x1a\n")

    ig.remember_image_context(uploaded_path=str(orig))
    ig.remember_image_context(generated_path=str(gen))
    loaded = ig.load_image_context()
    assert loaded["last_uploaded_image"] == str(orig)
    assert loaded["last_generated_image"] == str(gen)
    assert ig.has_recent_image_context() is True


def test_work_intake_does_not_hijack_conversational_do_it_or_image_edits():
    from distr.core.work_intake import OrchestratorIntakeService, WorkIntake, WorkIntakeAction, WorkIntakeSource

    svc = OrchestratorIntakeService()
    for text in ("Do it", "Please fix my image", "re-render that photo with a different roof"):
        decision = svc.classify(
            WorkIntake(
                source=WorkIntakeSource.TELEGRAM,
                user_text=text,
                metadata={},
            )
        )
        assert decision.action == WorkIntakeAction.ANSWER_DIRECTLY, f"Failed for {text!r}: {decision}"
    assert "image_generator" in forced_tool_names_for_text("Please fix my image")


def test_image_generator_resolves_configured_providers_with_fallbacks(monkeypatch):
    fake_settings = {
        "image_llm_provider": "",
        "image_llm_model": "",
        "openrouter_key": "or-key",
        "kie_enabled": True,
        "kie_key": "kie-key",
        "pixazo_enabled": True,
        "pixazo_key": "pix-key",
    }
    monkeypatch.setattr("distr.core.settings.load_settings_from_db", lambda: dict(fake_settings))
    monkeypatch.setattr("distr.core.third_party_keys.kie_api_key", lambda: "kie-key")
    monkeypatch.setattr("distr.core.third_party_keys.pixazo_api_key", lambda: "pix-key")

    tool = ImageGeneratorTool()
    candidates = tool._resolve_image_provider_candidates()
    providers = [p for p, _ in candidates]
    assert "openrouter" in providers
    assert "kie" in providers
    assert "pixazo" in providers
    assert candidates[0] == ("openrouter", "google/gemini-nano-banana-3")


def test_telegram_file_download_signal_delivers_photo_across_threads(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from distr.core.integrations.telegram.manager import TelegramWebSocketManager
    from distr.core.integrations.telegram.messages import _DownloadedTelegramFile

    app = QApplication.instance() or QApplication([])
    tm = TelegramWebSocketManager()
    tm.telegram_user_id = 984897897

    file_obj = _DownloadedTelegramFile(
        chat_id="984897897",
        source_message_id="20911",
        path="",
        kind="image",
        name="Telegram photo",
        mime_type="image/jpeg",
        caption="",
        received_at=time.monotonic(),
    )
    tm._telegram_file_downloads.add(file_obj)

    done = threading.Event()

    def _bg_emit():
        tm._telegram_file_download_done.emit((file_obj, "/tmp/test_photo.jpg"))
        done.set()

    t = threading.Thread(target=_bg_emit, daemon=True)
    t.start()
    assert done.wait(timeout=2.0)

    deadline = time.monotonic() + 2.0
    while file_obj in tm._telegram_file_downloads and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)

    assert file_obj not in tm._telegram_file_downloads
    assert len(tm._pending_telegram_files) == 1
    assert tm._pending_telegram_files[0].path == "/tmp/test_photo.jpg"
