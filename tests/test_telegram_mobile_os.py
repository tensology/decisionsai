"""Automated tests for DecisionsAI Telegram 100x Mobile OS (Phases 1, 2, 4, and 5)."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess

import openpyxl
import pytest

from distr.core.agent.services.live.flight_plan import FlightPlanManager, FlightPlanSpec
from distr.core.agent.tools.files.spreadsheet_surgeon import edit_spreadsheet
from distr.core.agent.tools.media.media_intake_tool import MediaIntakeTool
from distr.core.integrations.telegram.life_sniffers import (
    MobileConfirmationStore,
    append_receipt_to_sheet,
    build_ics_invite,
    build_vcard,
)
from distr.core.integrations.telegram.telegram_reflex import (
    build_maps_links,
    detect_address_query,
    try_handle_reflex,
)
from distr.core.media.media_intake import run_media_intake, validate_media_url


def test_address_reflex_returns_google_waze_apple_uber_buttons():
    assert detect_address_query("12 Kloof Street, Cape Town") == "12 Kloof Street, Cape Town"
    assert detect_address_query("directions to V&A Waterfront") == "V&A Waterfront"
    assert detect_address_query("https://youtube.com/watch?v=abc") is None

    res = try_handle_reflex("12 Kloof Street, Cape Town")
    assert res.handled is True
    assert res.kind == "address_maps"
    assert "google.com/maps" in (res.text or "")
    buttons = [btn["text"] for row in res.reply_markup["inline_keyboard"] for btn in row]
    assert buttons == ["Google Maps", "Waze", "Apple Maps", "Uber"]


def test_reflex_flight_stop_clipboard_screen_and_file_fetch(tmp_path: Path):
    # 1. Flight Plan emergency stop via Telegram reflex
    fm = FlightPlanManager()
    fm.start_plan(
        FlightPlanSpec(
            plan_id="tg-flight-1",
            title="Watch Codex",
            goal={"verb": "collaborate", "target": "Codex", "success_condition": "Done"},
        )
    )
    stop_res = try_handle_reflex("stop doing what you're doing", flight_manager=fm)
    assert stop_res.handled is True
    assert stop_res.kind == "flight_lifecycle"
    assert fm.has_active_plan() is False

    # 2. Clipboard bridge
    clip_box = {"val": "hello from mac"}
    r_read = try_handle_reflex("/clip", clipboard_read=lambda: clip_box["val"])
    assert r_read.handled is True and "hello from mac" in (r_read.text or "")

    r_write = try_handle_reflex(
        "/toclip copied from phone",
        clipboard_write=lambda s: (clip_box.__setitem__("val", s) or True),
    )
    assert r_write.handled is True and clip_box["val"] == "copied from phone"

    # 3. Screen peek
    fake_png = tmp_path / "peek.png"
    fake_png.write_bytes(b"\x89PNG\r\n\x1a\n")
    r_screen = try_handle_reflex(
        "show me codex",
        screen_capturer=lambda display_index=1, app_name=None: str(fake_png) if app_name == "codex" else None,
    )
    assert r_screen.handled is True
    assert r_screen.kind == "screen_peek"
    assert r_screen.screenshot_path == str(fake_png)

    # 4. File fetch (unique vs ambiguous)
    f1 = tmp_path / "Q4_Report.pdf"
    f1.write_text("pdf", encoding="utf-8")
    r_file = try_handle_reflex("send me Q4_Report.pdf", search_dirs=[tmp_path])
    assert r_file.handled is True
    assert r_file.kind == "file_fetch"
    assert r_file.document_path == str(f1)


def test_media_intake_validates_urls_and_runs_download_audio_transcribe(tmp_path: Path):
    # Rejects torrent / magnet / piracy URLs and unsafe chars
    for bad in (
        "magnet:?xt=urn:btih:123456",
        "https://thepiratebay.org/description.php?id=1",
        "https://example.com/movie.torrent",
        "https://youtube.com/watch?v=1;rm -rf /",
    ):
        ok, _ = validate_media_url(bad)
        assert ok is False, f"Should reject {bad}"

    ok, _ = validate_media_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    assert ok is True

    # Mocked yt-dlp + local STT transcription flow
    fake_audio = tmp_path / "Demo Clip [abc123].mp3"
    fake_audio.write_bytes(b"ID3fake")
    progress_log: list[str] = []

    def _fake_runner(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, stdout=f"{fake_audio}\n", stderr="")

    res = run_media_intake(
        "https://www.youtube.com/watch?v=abc123",
        mode="transcribe",
        output_dir=tmp_path,
        on_progress=progress_log.append,
        runner=_fake_runner,
        transcriber=lambda p: "Hello world from local Whisper.",
    )
    assert res.ok is True
    assert res.audio_path == str(fake_audio)
    assert res.transcript_path is not None
    assert Path(res.transcript_path).is_file()
    assert "Hello world from local Whisper." in Path(res.transcript_path).read_text(encoding="utf-8")
    assert len(progress_log) >= 2

    # Tool rejects disallowed URL cleanly as JSON
    tool_out = json.loads(MediaIntakeTool()._run(url="magnet:?xt=urn:btih:deadbeef", mode="video"))
    assert tool_out["ok"] is False


def test_vcard_ics_receipt_ledger_spreadsheet_surgeon_and_mobile_confirm(tmp_path: Path):
    # 1. vCard
    vcf_text, vcf_path = build_vcard(
        full_name="Jane Doe",
        phone="+27821234567",
        email="jane@example.com",
        org="Acme",
        output_path=tmp_path / "jane.vcf",
    )
    assert "BEGIN:VCARD" in vcf_text and "FN:Jane Doe" in vcf_text and vcf_path.is_file()

    # 2. ICS invite
    ics_text, ics_path = build_ics_invite(
        summary="Product Sync",
        start_dt=datetime(2026, 12, 28, 9, 0, tzinfo=timezone.utc),
        end_dt=datetime(2026, 12, 28, 10, 0, tzinfo=timezone.utc),
        location="Cape Town",
        output_path=tmp_path / "sync.ics",
    )
    assert "BEGIN:VCALENDAR" in ics_text and "SUMMARY:Product Sync" in ics_text and ics_path.is_file()

    # 3. Receipt expense ledger
    ledger = tmp_path / "expenses.xlsx"
    r1 = append_receipt_to_sheet(ledger, vendor="Engen", date_str="2026-12-27", total=845.0, vat=110.22, category="Fuel")
    r2 = append_receipt_to_sheet(ledger, vendor="Woolworths", date_str="2026-12-27", total=255.0, vat=33.26, category="Food")
    assert r1["month_total"] == 845.0
    assert r2["month_total"] == 1100.0
    assert r2["rows"] == 2

    # 4. Spreadsheet surgeon
    wb_in = tmp_path / "sales.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Item", "Cost", "Price", "MarginPct"])
    ws.append(["A", 80, 100, 15])
    ws.append(["B", 50, 100, 50])
    wb.save(wb_in)

    edit_res = edit_spreadsheet(
        wb_in,
        add_column_name="Profit",
        formula_template="=C{row}-B{row}",
        highlight_column="MarginPct",
        highlight_below=20.0,
    )
    assert edit_res.ok is True
    assert edit_res.rows_processed == 2
    assert edit_res.flagged_rows == 1
    assert "Profit" in edit_res.columns

    # 5. Single-use 60s MobileConfirmationStore
    now = [100.0]
    store = MobileConfirmationStore(default_ttl_s=60.0, clock=lambda: now[0])
    tok, markup = store.propose("Send Email", {"to": "client@example.com"})
    assert f"mobconfirm:ok:{tok}" in markup["inline_keyboard"][0][0]["callback_data"]
    action = store.consume(tok)
    assert action is not None and action.action_label == "Send Email"
    # Replay must fail
    assert store.consume(tok) is None

    # Expired token must fail
    tok2, _ = store.propose("Deploy", {"env": "prod"}, ttl_s=10.0)
    now[0] += 15.0
    assert store.consume(tok2) is None


def test_phase3_briefing_and_phase6_live_ticker_and_callbacks(tmp_path: Path):
    from distr.core.integrations.telegram.flight_ticker import (
        TelegramFlightTicker,
        resolve_topic_route,
    )

    # 1. Forum topic router
    topics = {"command": 10, "autopilot": 42, "docs_media": 99}
    assert resolve_topic_route("autopilot", topics) == 42
    assert resolve_topic_route("ops_alerts", topics) is None
    assert resolve_topic_route("autopilot", None) is None

    # 2. Live-editing Flight Plan ticker (send once, edit in-place on updates)
    sent_calls: list[dict] = []
    edit_calls: list[dict] = []

    def _send(text, *, reply_markup=None, message_thread_id=None):
        sent_calls.append({"text": text, "reply_markup": reply_markup, "topic": message_thread_id})
        return 777

    def _edit(text, *, message_id, reply_markup=None):
        edit_calls.append({"text": text, "message_id": message_id, "reply_markup": reply_markup})

    ticker = TelegramFlightTicker(send_fn=_send, edit_fn=_edit, topic_map=topics)
    fm = FlightPlanManager()
    fm.start_plan(
        FlightPlanSpec(
            plan_id="ticker-1",
            title="Watch Antigravity",
            goal={"verb": "collaborate", "target": "Antigravity", "success_condition": "Done"},
        ),
        on_status=ticker.on_plan_status,
    )
    assert len(sent_calls) == 1
    assert sent_calls[0]["topic"] == 42
    assert "RUNNING" in sent_calls[0]["text"]
    assert len(edit_calls) == 0

    # Inline callback: pause -> ticker edits message 777 in-place
    r_pause = try_handle_reflex("flight:pause_all", flight_manager=fm)
    assert r_pause.handled is True and r_pause.kind == "flight_callback_pause"
    assert len(edit_calls) == 1 and edit_calls[0]["message_id"] == 777
    assert "PAUSED" in edit_calls[0]["text"]

    # Inline callback: resume -> edits in-place
    r_res = try_handle_reflex("flight:resume_all", flight_manager=fm)
    assert r_res.handled is True and r_res.kind == "flight_callback_resume"
    assert len(edit_calls) == 2 and "RUNNING" in edit_calls[1]["text"]

    # Phase 3: Commute briefing with optional TTS audio path
    fake_mp3 = tmp_path / "brief.mp3"
    fake_mp3.write_bytes(b"ID3")
    r_brief = try_handle_reflex(
        "brief me",
        flight_manager=fm,
        briefing_synthesizer=lambda spoken: str(fake_mp3) if "Watch Antigravity" in spoken else None,
    )
    assert r_brief.handled is True
    assert r_brief.kind == "commute_briefing"
    assert r_brief.audio_file_path == str(fake_mp3)
    assert "Watch Antigravity" in (r_brief.text or "")

    # Inline callback: stop_all -> edits in-place to STOPPED and clears keyboard
    r_stop = try_handle_reflex("flight:stop_all", flight_manager=fm)
    assert r_stop.handled is True and r_stop.kind == "flight_callback_stop"
    assert fm.has_active_plan() is False
    assert "STOPPED" in edit_calls[-1]["text"]
    assert edit_calls[-1]["reply_markup"]["inline_keyboard"] == []

    # Inline mobile confirmation callback via try_handle_reflex
    store = MobileConfirmationStore(default_ttl_s=60.0)
    tok, _ = store.propose("Send Quote", {"client": "Acme"})
    r_ok = try_handle_reflex(f"mobconfirm:ok:{tok}", confirmation_store=store)
    assert r_ok.handled is True and r_ok.kind == "mobile_confirm_approved"
    assert r_ok.metadata["payload"] == {"client": "Acme"}
    r_replay = try_handle_reflex(f"mobconfirm:ok:{tok}", confirmation_store=store)
    assert r_replay.handled is True and r_replay.kind == "mobile_confirm_expired"


def test_reply_mode_sticky_overrides_group_discernment_and_media_dir():
    from distr.core.integrations.telegram.group_discernment import GroupDiscernmentGuard
    from distr.core.integrations.telegram.reply_mode import (
        TelegramReplyModeStore,
        match_reply_mode_command,
        telegram_reply_mode_store,
    )
    from distr.core.media.media_intake import DEFAULT_MEDIA_DIR

    # 1. Media folder lives under ~/Downloads/DecisionsAI/media
    assert DEFAULT_MEDIA_DIR.parts[-3:] == ("Downloads", "DecisionsAI", "media")

    # 2. Sticky voice / text reply modes
    assert match_reply_mode_command("please continuously send me voice notes no matter what") == "always_voice"
    assert match_reply_mode_command("go back to speaking to me in voice notes") == "always_voice"
    assert match_reply_mode_command("no, I want you to respond in text") == "always_text"
    assert match_reply_mode_command("auto reply mode") == "auto"

    store = TelegramReplyModeStore()
    assert store.should_reply_with_voice(input_type="voice") is True
    assert store.should_reply_with_voice(input_type="text") is False

    store.set_mode("always_voice")
    assert store.should_reply_with_voice(input_type="text") is True

    store.set_mode("always_text")
    assert store.should_reply_with_voice(input_type="voice") is False

    # Reflex integration
    r_mode = try_handle_reflex("go back to speaking to me in voice notes")
    assert r_mode.handled is True and r_mode.kind == "reply_mode_changed"
    assert telegram_reply_mode_store.get_mode() == "always_voice"
    telegram_reply_mode_store.set_mode("auto")

    # 3. Group discussion discernment & anti-loop breaker
    now = [100.0]
    guard = GroupDiscernmentGuard(max_consecutive_agent_turns=2, per_agent_cooldown_s=45.0, clock=lambda: now[0])

    guard.record_turn("grp-1", sender_id="paul", sender_name="Paul", is_agent=False, text="Let's pick the DB.")
    guard.record_turn("grp-1", sender_id="agent-a", sender_name="Agent A", is_agent=True, text="Use SQLite.")

    # Empty "I agree" is suppressed
    d_agree = guard.should_agent_respond(
        "grp-1",
        agent_id="agent-b",
        incoming_text="Use SQLite.",
        incoming_is_agent=True,
        proposed_reply="I agree!",
    )
    assert d_agree.should_respond is False and d_agree.reason == "suppressed_low_value_agreement"

    # Substantive rebuttal IS allowed on turn 1
    d_rebut = guard.should_agent_respond(
        "grp-1",
        agent_id="agent-b",
        incoming_text="Use SQLite.",
        incoming_is_agent=True,
        proposed_reply="Actually, that breaks concurrent writes under load.",
    )
    assert d_rebut.should_respond is True and d_rebut.reason == "substantive_agent_rebuttal"
    guard.record_turn("grp-1", sender_id="agent-b", sender_name="Agent B", is_agent=True, text="Actually, that breaks concurrent writes.")

    # After 2 consecutive agent turns with no human in between -> hard loop breaker stops ping-pong
    d_loop = guard.should_agent_respond(
        "grp-1",
        agent_id="agent-a",
        incoming_text="Actually, that breaks concurrent writes.",
        incoming_is_agent=True,
        proposed_reply="However, WAL mode helps.",
    )
    assert d_loop.should_respond is False
    assert d_loop.reason.startswith("max_consecutive_agent_turns_reached")

    # Once a human speaks again, the counter resets cleanly
    guard.record_turn("grp-1", sender_id="paul", sender_name="Paul", is_agent=False, text="Good point, Agent A thoughts?")
    d_human = guard.should_agent_respond(
        "grp-1",
        agent_id="agent-a",
        incoming_text="Good point, Agent A thoughts?",
        incoming_is_agent=False,
        directly_mentioned=True,
    )
    assert d_human.should_respond is True


def test_hardening_reply_mode_persistence_traversal_and_size_limit(tmp_path: Path):
    from distr.core.integrations.telegram.reply_mode import TelegramReplyModeStore
    from distr.core.integrations.telegram.telegram_reflex import find_local_file

    # 1. Disk persistence across restart
    mode_file = tmp_path / "reply_modes.json"
    s1 = TelegramReplyModeStore(storage_path=mode_file)
    s1.set_mode("always_voice", chat_id="12345")
    s2 = TelegramReplyModeStore(storage_path=mode_file)
    assert s2.get_mode("12345") == "always_voice"
    assert s2.effective_input_type(input_type="text", chat_id="12345") == "voice"
    s2.set_mode("always_text", chat_id="12345")
    assert s2.effective_input_type(input_type="voice", chat_id="12345") == "text"

    # 2. Path traversal blocked
    assert find_local_file("../../etc/passwd", search_dirs=[tmp_path]) == []

    # 3. Oversized file gracefully reports limit instead of failing upload
    big = tmp_path / "huge_export.mp4"
    big.write_bytes(b"0" * 2048)
    r_big = try_handle_reflex("send me huge_export.mp4", search_dirs=[tmp_path], max_upload_bytes=1024)
    assert r_big.handled is True
    assert r_big.kind == "file_fetch_too_large"
    assert r_big.document_path is None
    assert "50 MB" in (r_big.text or "")


def test_registered_tools_and_global_flight_ticker_listener(tmp_path: Path):
    from distr.core.agent.tools.files.spreadsheet_surgeon import SpreadsheetSurgeonTool
    from distr.core.agent.tools.integrations.mobile_life_tool import MobileLifeTool
    from distr.core.agent.tools.loader import TOOL_DESCRIPTIONS, TOOL_REGISTRY

    for name in ("SpreadsheetSurgeonTool", "MobileLifeTool", "MediaIntakeTool", "BaseJumpFlightTool"):
        assert name in TOOL_REGISTRY
        assert name in TOOL_DESCRIPTIONS

    # MobileLifeTool vCard + receipt
    ml = MobileLifeTool()
    v_res = json.loads(ml._run(action="vcard", full_name="Sam Smith", phone="+27820000000", output_path=str(tmp_path / "sam.vcf")))
    assert v_res["ok"] is True and Path(v_res["path"]).is_file()

    r_res = json.loads(ml._run(action="receipt", vendor="Shell", date_str="2026-12-27", total=500.0, ledger_path=str(tmp_path / "exp.xlsx")))
    assert r_res["ok"] is True and r_res["month_total"] == 500.0

    # SpreadsheetSurgeonTool
    wb_in = tmp_path / "t.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Name", "Val"])
    ws.append(["Row1", 5])
    wb.save(wb_in)
    ss_res = json.loads(SpreadsheetSurgeonTool()._run(input_path=str(wb_in), highlight_column="Val", highlight_below=10.0))
    assert ss_res["ok"] is True and ss_res["flagged_rows"] == 1

    # Global status listener fires automatically on FlightPlanManager transitions
    seen: list[str] = []
    fm = FlightPlanManager()
    fm.register_status_listener("global_test", lambda st: seen.append(st["state"]))
    fm.start_plan(FlightPlanSpec(plan_id="g-1", title="Global Test", goal={"verb": "collaborate", "target": "X", "success_condition": "Y"}))
    fm.pause_plan("g-1")
    fm.stop_plan("g-1")
    assert seen == ["running", "paused", "stopped"]
