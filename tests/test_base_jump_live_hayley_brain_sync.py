"""Offline tests for Base Jump Live Gemini silent prompt/caption mode and Hayley brain continuity."""

from __future__ import annotations

import asyncio
import base64
from io import BytesIO
import json
import os
import queue
import threading
import time
from types import SimpleNamespace
from typing import Any

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image
import pytest
from PySide6 import QtCore, QtWidgets
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from distr.core.agent import command_handler
from distr.core.agent.services.live.chat_context_bridge import (
    LiveTurnMemoryBuffer,
    build_live_chat_context_block,
    persist_live_turn_to_chat,
    resolve_active_agent_chat_id,
    summarize_live_tool_action,
)
from distr.core.agent.services.live.gemini_live_desktop import LIVE_DESKTOP_SYSTEM_INSTRUCTION
from distr.core.agent.services.s2s import LiveS2SModelOption, create_live_s2s_session
from distr.core.agent.services.s2s.gemini_live_duplex import LiveDuplexEvent
from distr.core.db import Base, Chat, Settings
from distr.gui.oracle.live_panel import LiveDisplayOption, LiveMicOption, LiveSessionSelection
from distr.gui.oracle.live_runtime import LiveDesktopRuntimeBridge
from distr.gui.oracle.menu import MenuTrayMixin


@pytest.fixture()
def isolated_chat_db(tmp_path, monkeypatch):
    """Patch get_session across chat/db modules to an isolated SQLite database."""
    db_file = tmp_path / "isolated_hayley_live.sqlite"
    engine = create_engine(f"sqlite:///{db_file}")
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)

    def _get_session():
        return SessionLocal()

    import distr.core.chat as chat_mod
    import distr.core.chat_agents as chat_agents_mod
    import distr.core.chat_manager as chat_manager_mod
    import distr.core.db as db_mod

    monkeypatch.setattr(db_mod, "get_session", _get_session)
    monkeypatch.setattr(chat_mod, "get_session", _get_session)
    monkeypatch.setattr(chat_agents_mod, "get_session", _get_session)
    monkeypatch.setattr(chat_manager_mod, "get_session", _get_session)

    # Disable side-effecting orchestration audit writes into global DB during isolated unit tests.
    monkeypatch.setattr(chat_mod, "record_chat_audit_event", lambda **_kw: None)

    with _get_session() as sess:
        root = Chat(
            title="Morning review with Hayley",
            input="Can you remember the Guitar Tricks blues lesson tab we were just looking at?",
            response="Yes, you had the Guitar Tricks blues turnaround tab open in Brave Browser next to Mailshot.",
            provider="OpenRouter",
            model_name="deepseek/deepseek-v4.1-flash-1214",
            voice_provider="fishaudio",
            voice_model="voice_hayley_id",
            is_new=False,
        )
        sess.add(root)
        sess.flush()
        root_id = int(root.id)
        settings = Settings(
            agent_current_chat_id=root_id,
            last_chat_id=root_id,
            live_provider="gemini",
            live_model="gemini-live-duplex-1",
            live_tts_enabled=False,
        )
        sess.add(settings)
        sess.commit()

    import distr.core.agent.service_factory as sf_mod

    monkeypatch.setattr(
        sf_mod,
        "resolve_voice_to_display_name",
        lambda vp, vm, _cfg=None: "Hayley Williams" if vm == "voice_hayley_id" else "Oracle",
    )

    return {"get_session": _get_session, "chat_id": root_id}


def _primary_display() -> LiveDisplayOption:
    return LiveDisplayOption(
        display_id="1",
        name="Built-in Retina Display",
        width=1512,
        height=982,
        x=0,
        y=0,
        scale_factor=2.0,
        is_primary=True,
    )


def _gemini_selection() -> LiveSessionSelection:
    return LiveSessionSelection(
        provider="gemini",
        model="gemini-live-duplex-1",
        model_label="Gemini Live Duplex 1 (Gemini)",
        model_implemented=True,
        displays=(_primary_display(),),
        microphone=LiveMicOption(device_id="System Default", name="MacBook Pro Microphone"),
        system_audio=False,
        desktop_control=True,
        output_device="System Default",
    )


def _synthetic_capture_factory():
    def _make(_disp):
        def _cap():
            im = Image.new("RGB", (320, 200), (28, 36, 48))
            buf = BytesIO()
            im.save(buf, format="PNG")
            return {
                "data": base64.b64encode(buf.getvalue()).decode("ascii"),
                "mime_type": "image/png",
                "display_id": "1",
                "secure_rects": [],
            }

        return _cap

    return _make


async def _silent_mic(_mic: LiveMicOption, stop_flag: threading.Event):
    chunk = b"\x00\x00" * 800
    while not stop_flag.is_set():
        yield chunk
        await asyncio.sleep(0.03)


def test_menu_toggle_starts_gemini_live_duplex_in_silent_prompt_caption_mode(monkeypatch, isolated_chat_db):
    """Clicking 'Base Jump Live' with Gemini Live Duplex 1 and live_tts_enabled=False starts cleanly with captions and zero speaker audio."""
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    import distr.core.agent.services.s2s as s2s_mod
    import distr.gui.oracle.live_panel as lp_mod
    import distr.gui.oracle.menu as menu_mod

    gem_opt = LiveS2SModelOption(
        provider="gemini",
        model="gemini-live-duplex-1",
        label="Gemini Live Duplex 1 (Gemini)",
        implemented=True,
    )
    monkeypatch.setattr(
        menu_mod,
        "load_settings_from_db",
        lambda: {
            "accepted_eula": True,
            "live_provider": "gemini",
            "live_model": "gemini-live-duplex-1",
            "live_tts_enabled": False,
            "hands_free_mode": False,
        },
    )
    monkeypatch.setattr(s2s_mod, "list_live_s2s_models", lambda **_kw: [gem_opt])
    monkeypatch.setattr(s2s_mod, "resolve_live_s2s_selection", lambda **_kw: gem_opt)
    monkeypatch.setattr(lp_mod, "discover_displays", lambda: [_primary_display()])
    monkeypatch.setattr(
        lp_mod,
        "load_decisions_audio_settings",
        lambda: {"input_device": "MacBook Pro Microphone", "output_device": "System Default"},
    )

    created_sessions: list[Any] = []
    captions_shown: list[str] = []
    notices: list[str] = []

    class FakeCaptionPill:
        def __init__(self) -> None:
            self._visible = False
            self._txt = ""

        def show_caption(self, text: str) -> None:
            self._txt = text
            self._visible = True
            captions_shown.append(text)

        def hide_caption(self) -> None:
            self._visible = False
            self._txt = ""

        def isVisible(self) -> bool:
            return self._visible

        def close(self) -> None:
            self.hide_caption()

    class FakeGeminiWireSocket:
        def __init__(self) -> None:
            self.sent_frames: list[dict[str, Any]] = []
            self._q: asyncio.Queue[str | None] = asyncio.Queue()

        async def send(self, raw: str) -> None:
            frame = json.loads(raw)
            self.sent_frames.append(frame)
            if frame.get("event_type") == "interaction.create":
                self._q.put_nowait(json.dumps({"event_type": "interaction.created", "interaction_id": "gem-1"}))

        def __aiter__(self):
            return self

        async def __anext__(self) -> str:
            item = await self._q.get()
            if item is None:
                raise StopAsyncIteration
            return item

        async def close(self) -> None:
            self._q.put_nowait(None)

    def fake_session_factory(provider: str, **kwargs: Any):
        sess = create_live_s2s_session(provider, **kwargs)
        wire = FakeGeminiWireSocket()
        orig_connect = sess.connect

        async def _offline_connect():
            return await orig_connect(ws_connect=lambda *_a, **_k: asyncio.sleep(0, result=wire))

        sess.connect = _offline_connect  # type: ignore[method-assign]
        sess._test_wire = wire  # type: ignore[attr-defined]
        created_sessions.append(sess)
        return sess

    class Host(QtCore.QObject, MenuTrayMixin):
        def __init__(self) -> None:
            super().__init__()
            self.is_hands_free = False
            self.create_menu()

        def __getattr__(self, _name: str):
            return lambda *_a, **_k: None

    host = Host()
    monkeypatch.setattr(host, "_notify_live_desktop", notices.append)
    monkeypatch.setattr(host, "_suspend_main_voice_for_live", lambda: None)
    monkeypatch.setattr(host, "_resume_main_voice_after_live", lambda: None)

    bridge = LiveDesktopRuntimeBridge(
        parent=host,
        session_factory=fake_session_factory,
        api_key_resolver=lambda _p: "offline-gemini-key",
        display_capture_factory=_synthetic_capture_factory(),
        mic_stream_factory=_silent_mic,
        overlay_factory=lambda *_a, **_k: None,
        keyboard_monitor_factory=lambda: SimpleNamespace(start=lambda: None, stop=lambda: None),
        caption_factory=FakeCaptionPill,
        speak_replies=False,
        sync_with_active_chat=True,
        chat_id=isolated_chat_db["chat_id"],
    )
    bridge.event_received.connect(host._on_live_desktop_event)
    host._live_desktop_runtime = bridge

    try:
        host.live_desktop_action.trigger()
        app.processEvents()

        assert notices == []
        assert host.live_desktop_action.isChecked() is True
        assert bridge.is_running is True
        assert bridge.speak_replies is False
        assert bridge.audio_sink is None
        assert bridge._ptt_gated is False
        assert bridge._open_on_speech is True
        assert any("Basejump Live on (prompt captions)" in c for c in captions_shown)

        # Trigger PTT wake to verify offline Gemini session opens with Hayley's context and speech_config
        bridge.begin_ptt_turn()
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline and not created_sessions:
            time.sleep(0.02)
        assert len(created_sessions) == 1
        sess = created_sessions[0]
        assert sess.speak is False
        assert "Hayley Williams" in sess.system_instruction
        assert "Guitar Tricks blues lesson tab" in sess.system_instruction

        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and not sess._test_wire.sent_frames:
            time.sleep(0.02)
        create_frame = sess._test_wire.sent_frames[0]
        assert create_frame["event_type"] == "interaction.create"
        assert create_frame["model"] == "gemini-live-duplex-1"
        assert create_frame["generation_config"]["speech_config"] == [{"voice": "Aoede"}]

        # Audio chunks arriving from Gemini are muted while model transcripts render in the prompt pill
        bridge._dispatch_event(LiveDuplexEvent("audio", {"pcm": b"\x10\x20" * 400, "sample_rate": 24000}))
        bridge._dispatch_event(
            LiveDuplexEvent("transcript_model", {"text": "Pointing to the Guitar Tricks tab.", "final": True, "transcript_id": "m-1"})
        )
        for _ in range(15):
            app.processEvents()
        assert bridge.audio_sink is None
        assert captions_shown[-1] == "Pointing to the Guitar Tricks tab."
    finally:
        host.stop_live_desktop("test_cleanup")
        app.processEvents()


def test_bidirectional_hayley_context_and_transcript_sync_across_turns_and_agent_resume(monkeypatch, isolated_chat_db):
    """Base Jump Live seeds from Hayley's chat, syncs turns/actions back to DB + Web UI + llm_service._messages, and carries Turn 1 into Turn 2."""
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    chat_id = isolated_chat_db["chat_id"]

    assert resolve_active_agent_chat_id() == chat_id
    ctx_initial = build_live_chat_context_block(chat_id)
    assert "Hayley Williams" in ctx_initial
    assert "Guitar Tricks blues lesson tab" in ctx_initial

    # Typed passwords/text never leak raw characters into action summaries
    safe_type = summarize_live_tool_action("type_text", {"text": "SuperSecretPassword123!"}, {"ok": True})
    assert "SuperSecretPassword123" not in safe_type
    assert "23 chars" in safe_type

    synced_payloads: list[dict[str, Any]] = []
    seen_instructions: list[str] = []

    def fake_session_factory(_provider: str, **kwargs: Any):
        seen_instructions.append(str(kwargs.get("system_instruction") or ""))
        return SimpleNamespace(
            connect=lambda: asyncio.sleep(0),
            events=lambda: _idle_events(),
            send_audio_pcm=lambda _b: asyncio.sleep(0),
            send_video_frame=lambda _im, **_k: asyncio.sleep(0),
            send_tool_result=lambda *_a, **_k: asyncio.sleep(0),
            close=lambda: asyncio.sleep(0),
        )

    async def _idle_events():
        await asyncio.sleep(5.0)
        if False:
            yield None

    bridge = LiveDesktopRuntimeBridge(
        session_factory=fake_session_factory,
        api_key_resolver=lambda _p: "key",
        display_capture_factory=_synthetic_capture_factory(),
        mic_stream_factory=_silent_mic,
        overlay_factory=lambda *_a, **_k: None,
        keyboard_monitor_factory=lambda: SimpleNamespace(start=lambda: None, stop=lambda: None),
        caption_factory=lambda: None,
        speak_replies=False,
        ptt_gated=True,
        chat_id=chat_id,
        chat_turn_sink=synced_payloads.append,
        sync_with_active_chat=True,
    )

    bridge.start(_gemini_selection())
    try:
        # Turn 1 opens socket and sees Hayley's initial context with static prefix preserved at index 0
        bridge.begin_ptt_turn()
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline and len(seen_instructions) < 1:
            time.sleep(0.02)
        assert len(seen_instructions) == 1
        assert seen_instructions[0].startswith(LIVE_DESKTOP_SYSTEM_INSTRUCTION)
        assert "Hayley Williams" in seen_instructions[0]
        assert "Guitar Tricks blues lesson tab" in seen_instructions[0]

        # Turn 1 events: user asks to switch tab -> actuator verifies -> model shows short prompt -> turn_complete
        bridge._dispatch_event(
            LiveDuplexEvent("transcript_user", {"text": "Switch to that Guitar Tricks tab in Brave", "final": True})
        )
        bridge._dispatch_event(
            LiveDuplexEvent(
                "action_executed",
                {
                    "name": "select_browser_tab",
                    "args": {"name": "Guitar Tricks", "browser": "Brave Browser"},
                    "result": {"ok": True, "verification": "selected_tab_readback", "state_changed": True, "goal_verified": True},
                },
            )
        )
        bridge._dispatch_event(
            LiveDuplexEvent("transcript_model", {"text": "Switched to Guitar Tricks.", "final": True, "transcript_id": "t1"})
        )
        bridge._dispatch_event(LiveDuplexEvent("turn_complete", {}))
        bridge.end_ptt_turn()

        assert len(synced_payloads) == 1
        t1 = synced_payloads[0]
        assert t1["chat_id"] == chat_id
        assert t1["user_text"] == "Switch to that Guitar Tricks tab in Brave"
        assert "Switched to Guitar Tricks." in t1["assistant_text"]
        assert "select_browser_tab('Guitar Tricks' in Brave Browser) -> verified" in t1["assistant_text"]

        # Turn 2 system instruction automatically includes Turn 1 from Hayley's updated chat history!
        updated_ctx = build_live_chat_context_block(chat_id)
        assert "Switch to that Guitar Tricks tab in Brave" in updated_ctx
        assert "Switched to Guitar Tricks." in updated_ctx

        # Turn 2 ends on Stop (Esc Esc) without explicit turn_complete; still flushes cleanly without duplication
        bridge._dispatch_event(
            LiveDuplexEvent("transcript_user", {"text": "Point an arrow at the tempo slider", "final": True})
        )
        bridge._dispatch_event(
            LiveDuplexEvent(
                "action_executed",
                {
                    "name": "annotate_screen",
                    "args": {"kind": "arrow", "target": "Tempo slider", "text": "Adjust tempo here"},
                    "result": {"ok": True},
                },
            )
        )
    finally:
        bridge.stop("double_escape")
        app.processEvents()

    assert len(synced_payloads) == 2
    t2 = synced_payloads[1]
    assert t2["user_text"] == "Point an arrow at the tempo slider"
    assert "annotate_screen(arrow ->'Tempo slider' ('Adjust tempo here')) -> shown" in t2["assistant_text"]

    # Verify Hayley's ChatManager + AgentSession reload the persisted Base Jump Live turns on refresh & resume
    from distr.core.chat import ChatService
    from distr.core.chat_manager import ChatManagerCore

    history = ChatService.get_chat_history(chat_id)
    assert len(history) == 6  # 1 initial exchange (2 msgs) + 2 Base Jump Live exchanges (4 msgs)
    assert history[-2] == {"role": "user", "content": "Point an arrow at the tempo slider"}
    assert "Adjust tempo here" in history[-1]["content"]

    # Relay through MenuTrayMixin._on_live_chat_turn_synced -> command_queue -> command_handler
    cmd_q: queue.Queue[Any] = queue.Queue()
    web_added: list[tuple[Any, ...]] = []
    web_updated: list[int] = []

    from distr.core.signals import SignalManager
    import distr.gui.oracle.menu as menu_mod

    fresh_sm = SignalManager()
    monkeypatch.setattr(menu_mod, "signal_manager", fresh_sm)

    def _on_added(cid, role, content, row_id):
        web_added.append((cid, role, content, row_id))

    def _on_updated(cid):
        web_updated.append(cid)

    fresh_sm.chat_message_added.connect(_on_added)
    fresh_sm.chat_updated.connect(_on_updated)
    try:
        dummy_menu = SimpleNamespace(
            _live_agent_command_queue=lambda: cmd_q,
            _live_main_voice_suspended=True,
            _live_synced_chat_id=None,
            chat_manager=SimpleNamespace(clear_chat_history=lambda _cid: None),
        )
        MenuTrayMixin._on_live_chat_turn_synced(dummy_menu, t1)
        MenuTrayMixin._resume_main_voice_after_live(dummy_menu)
    finally:
        fresh_sm.chat_message_added.disconnect(_on_added)
        fresh_sm.chat_updated.disconnect(_on_updated)

    assert len(web_added) == 2
    assert web_added[0][1] == "user" and web_added[1][1] == "assistant"
    assert web_updated == [chat_id]

    queued_cmds: list[tuple[str, dict[str, Any]]] = []
    while not cmd_q.empty():
        queued_cmds.append(cmd_q.get_nowait())
    assert [c[0] for c in queued_cmds] == ["refresh_compacted_chat", "resume_after_live"]
    assert queued_cmds[1][1] == {"chat_id": chat_id}

    # Verify AgentSession command handlers reload llm_service without cancelling active background chains,
    # and ignore main-pipeline PTT while suspended for Base Jump Live.
    reloaded_chats: list[int] = []
    cm_stub = SimpleNamespace(
        chat_histories={chat_id: [{"role": "user", "content": "stale"}]},
        get_current_chat=lambda: chat_id,
    )
    llm_stub = SimpleNamespace(
        _generation_task=None,
        _background_chain=None,
        on_chat_changed=lambda cid: reloaded_chats.append(int(cid)),
        set_ptt_active=lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("Must not wake main LLM PTT during Live!")),
    )
    agent_session = SimpleNamespace(
        logger=SimpleNamespace(info=lambda *_a, **_k: None, warning=lambda *_a, **_k: None, error=lambda *_a, **_k: None, debug=lambda *_a, **_k: None),
        chat_manager=cm_stub,
        llm_service=llm_stub,
        command_queue=cmd_q,
        _live_suspend_state={"is_listening": True, "helper_was_running": False},
        is_listening=False,
        transport=None,
    )

    # While suspended for Base Jump Live, main agent PTT start/stop is ignored
    assert command_handler.dispatch(agent_session, "push_to_talk_start", {}) is True
    assert command_handler.dispatch(agent_session, "push_to_talk_stop", {}) is True

    # refresh_compacted_chat reloads llm_service.on_chat_changed(chat_id)
    assert command_handler.dispatch(agent_session, "refresh_compacted_chat", {"chat_id": chat_id}) is True
    assert chat_id not in cm_stub.chat_histories
    assert reloaded_chats == [chat_id]

    # resume_after_live restores listening AND refreshes chat_id on llm_service
    cm_stub.chat_histories[chat_id] = [{"role": "user", "content": "stale2"}]
    monkeypatch.setattr(command_handler, "_cmd_set_listening", lambda s, p: setattr(s, "is_listening", bool(p.get("enabled"))))
    assert command_handler.dispatch(agent_session, "resume_after_live", {"chat_id": chat_id}) is True
    assert agent_session.is_listening is True
    assert reloaded_chats == [chat_id, chat_id]
