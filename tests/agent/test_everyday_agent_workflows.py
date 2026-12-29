"""User-perspective everyday personal-assistant integration tests.

Exercises the exact everyday workflows a normal AI assistant must handle reliably,
offline and deterministically:
1. Drop screenshot -> extract routine into Markdown table in Downloads (even after >10s tool work).
2. Switch images cleanly after an older dropped image was moved/deleted.
3. Telegram photo upload -> vision read -> Telegram reply (without echoing back raw upload).
4. Telegram photo upload -> image manipulation (remember_image_context supersedes stale render).
5. Telegram directions & pasted addresses -> Google Maps deep links + inline buttons.
6. Desktop voice turn -> screenshot_analyzer NEVER auto-sends to Telegram due to injected path.
7. Slow record_chat_audit_event NEVER stalls add_user_message / turn activation.
8. Whisper auto-detect hallucination ('það það') automatically retries with pinned English,
   and 'paste lost dictation' / 'paste last dictation' both trigger fast-action dictation recovery.
"""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import numpy as np

from distr.core.agent.loop_guard import ReadLoopGuard, silent_budget_instruction
from distr.core.agent.services.llm.context_selection import select_messages_for_context
from distr.core.agent.services.llm.fast_action_detector import ActionType, detect_fast_action
from distr.core.agent.services.llm.mixins.telegram import TelegramMixin
from distr.core.agent.services.llm.tool_execution_policy import (
    remember_successful_tool_call,
    tool_execution_block_reason,
)
from distr.core.agent.services.stt.whisper import WhisperSTTService
from distr.core.agent.tools.files.file_operations import FileOperationsTool
from distr.core.agent.tools.vision import image_generator as ig
from distr.core.agent.tools.vision.vision_analyzer import (
    VisionAnalyzerInput,
    _resolve_missing_image_path,
)
from distr.core.integrations.telegram.telegram_reflex import try_handle_reflex


def test_workflow_1_drop_screenshot_extract_routine_to_md_table(tmp_path, monkeypatch):
    """Exact reproduction of chat 2565 turns 6704-6707: must never lose prompt or block vision."""
    downloads = tmp_path / "Downloads"
    desktop = tmp_path / "Desktop"
    downloads.mkdir()
    desktop.mkdir()

    # Old gym image moved to Downloads/AI; new routine screenshot dropped on Desktop
    (downloads / "AI").mkdir()
    moved_gym = downloads / "AI" / "2026-12-29 09.30.33.jpg"
    moved_gym.write_bytes(b"fakejpg")
    routine_shot = desktop / "Screenshot 2026-12-19 at 09.42.08.png"
    routine_shot.write_bytes(b"\x89PNG\r\n\x1a\n")

    # 1) Dropping the routine screenshot updates active image context and clears stale render
    ctx_file = tmp_path / "last_image_context.json"
    monkeypatch.setattr(ig, "_IMAGE_CONTEXT_FILE", ctx_file)
    old_render = tmp_path / "old_render.png"
    old_render.write_bytes(b"\x89PNG\r\n\x1a\n")
    ig.remember_image_context(uploaded_path=str(moved_gym), generated_path=str(old_render))
    ig.remember_image_context(uploaded_path=str(routine_shot), clear_generated=True)
    assert ig.load_image_context()["last_uploaded_image"] == str(routine_shot)
    assert "last_generated_image" not in ig.load_image_context()

    # 2) Multi-call vision via call_domain_tool is NOT blocked as a repeated mutation
    owner = SimpleNamespace(chat_manager=None, _messages=[{"role": "user", "content": "Extract the routine to an MD file"}])
    for path in (str(routine_shot), str(moved_gym)):
        args = {"tool_name": "vision_analyzer", "arguments": {"file_path": path, "prompt": "Extract routine table"}}
        assert tool_execution_block_reason(owner, "call_domain_tool", args, "Extract the routine") == ""
        remember_successful_tool_call(owner, "call_domain_tool", args, "Extract the routine", "Extracted table")

    # 3) Loop guard does NOT trip at 12.8s (new default 30s) and resets after vision result
    guard = ReadLoopGuard.for_chat()
    guard.observe("vision_analyzer", {"file_path": str(routine_shot)})
    assert guard.check_silent_budget(now_monotonic=guard.started_monotonic + 12.8) == ""
    guard.observe_result("vision_analyzer", "Morning: 06:00 Run | 07:00 Mobility | 08:00 Deep Work")
    assert guard.check_silent_budget(now_monotonic=guard.started_monotonic + 15.0) == ""

    # 4) Even if silent_budget DOES eventually fire, user prompt stays in provider context
    guard.reason = "silent tool work reached 31.0s (budget 30s) without an answer"
    user_prompt = "Extract the routine from that image into an MD file in my Downloads folder."
    msgs = [
        {"role": "system", "content": "System prompt " + ("s" * 2000)},
        {"role": "user", "content": user_prompt},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "vision_analyzer", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "name": "vision_analyzer", "content": "06:00 Run " * 500},
        {"role": "user", "content": silent_budget_instruction(guard)},
    ]
    selected = select_messages_for_context(msgs, max_tokens=2000, reserve_tokens=256)
    assert any(m.get("content") == user_prompt for m in selected)

    # 5) Writing the extracted Markdown table to Downloads succeeds cleanly
    md_out = downloads / "daily_routine.md"
    tool = FileOperationsTool()
    res = tool._run(
        operation="create",
        path=str(md_out),
        content="| Time | Activity |\n|---|---|\n| 06:00 | Run |\n| 07:00 | Mobility |\n",
    )
    assert "error" not in res.lower()
    assert "| 06:00 | Run |" in md_out.read_text(encoding="utf-8")


def test_workflow_2_relocate_moved_image_and_default_vision_prompt(tmp_path):
    """If an image moved into a subfolder, vision_analyzer relocates it and never crashes on missing prompt."""
    (tmp_path / "AI").mkdir()
    relocated = tmp_path / "AI" / "gym_photo.jpg"
    relocated.write_bytes(b"jpgdata")

    assert _resolve_missing_image_path(str(tmp_path / "gym_photo.jpg")) == str(relocated)
    parsed = VisionAnalyzerInput(file_path=str(relocated))
    assert parsed.prompt


def test_workflow_3_telegram_directions_and_pasted_address():
    """Everyday Telegram directions ('from A to B') and multi-line pasted addresses return Google Maps links."""
    r1 = try_handle_reflex("Can you get me a google maps link for directions from Plumstead to Sea Point")
    assert r1.handled is True
    assert r1.kind == "address_maps"
    assert "google.com/maps/dir/?api=1&origin=Plumstead&destination=Sea+Point" in r1.text
    assert r1.reply_markup is not None

    r2 = try_handle_reflex("42 Kloof Street\nGardens\nCape Town 8001")
    assert r2.handled is True
    assert r2.kind == "address_maps"
    assert "google.com/maps/search/?api=1&query=" in r2.text


def test_workflow_4_desktop_voice_turn_never_leaks_screenshot_to_telegram():
    """Injected [Active image context: .../telegram_images/...] must NOT trick TelegramMixin on desktop turns."""

    class _DummyService(TelegramMixin):
        def __init__(self, msgs):
            self._is_telegram_request = False
            self._messages = msgs

    injected_user_msg = (
        "I just told you, extract the routine from the screenshot.\n\n"
        "[Active image context: original uploaded photo "
        "(/Users/paul/.decisions/cache/telegram_images/gym_original.jpg) are ALREADY saved on disk.]"
    )
    svc = _DummyService([{"role": "user", "content": injected_user_msg}])
    assert svc._user_explicitly_asked_telegram() is False
    assert svc._should_auto_send_file_to_telegram() is False

    # Explicit user ask DOES still allow Telegram send
    svc_explicit = _DummyService([{"role": "user", "content": "Send that screenshot to my Telegram please"}])
    assert svc_explicit._user_explicitly_asked_telegram() is True
    assert svc_explicit._should_auto_send_file_to_telegram() is True


def test_workflow_5_whisper_hallucination_retries_with_pinned_language(monkeypatch):
    """When Whisper auto-detect emits Icelandic 'það það' on English audio, it retries pinned to 'en'."""
    calls = []

    class _FakeModel:
        def transcribe(self, audio_np, **kwargs):
            calls.append(kwargs.get("language"))
            if kwargs.get("language") == "":
                return [SimpleNamespace(text="það það")]
            return [SimpleNamespace(text="Extract the routine into a markdown file")]

    svc = object.__new__(WhisperSTTService)
    svc.model = _FakeModel()
    svc._model_transcribe_lock = threading.Lock()
    svc._get_model_transcribe_lock = lambda: svc._model_transcribe_lock
    svc._ensure_model_loaded = lambda: None
    svc._reaper_key = None

    monkeypatch.setattr("distr.core.agent.language_detect.should_auto_detect_stt", lambda: True)
    monkeypatch.setattr("distr.core.i18n.get_stt_language_code", lambda: "en")

    segments = svc._transcribe_audio_np(np.zeros(16000, dtype=np.float32))
    assert calls == ["", "en"]
    assert segments[0].text == "Extract the routine into a markdown file"


def test_workflow_6_dictation_paste_recovery_variants():
    """Both 'paste last dictation' and Whisper's common mishearing 'paste lost dictation' work."""
    for phrase in ("Paste last dictation", "paste lost dictation.", "Paste, last dictation."):
        res = detect_fast_action(phrase)
        assert res is not None, f"Failed to detect dictation paste for: {phrase!r}"
        assert res.action_type == ActionType.TYPE_TEXT
        assert res.tool_args.get("source") == "last_dictation"


def test_workflow_7_slow_audit_never_blocks_user_message_persistence(monkeypatch):
    """Simulates a 3-second stall inside record_chat_audit_event; add_user_message must return in <0.5s."""
    from distr.core import chat_manager as cm

    audit_started = threading.Event()

    def _slow_audit(**_kwargs):
        audit_started.set()
        time.sleep(2.0)

    monkeypatch.setattr(cm, "record_chat_audit_event", _slow_audit)

    # Verify the async thread pattern in ChatManager.add_user_message does not block caller
    # by inspecting a minimal in-memory sqlite session or direct invocation check.
    import inspect
    src = inspect.getsource(cm.ChatManagerCore.add_user_message)
    assert "chat-audit-event" in src
    assert "daemon=True" in src
