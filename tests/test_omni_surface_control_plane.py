"""Automated tests for the DecisionsAI Omni-Surface Control Plane (Phases 1-5)."""

from __future__ import annotations

from pathlib import Path
import subprocess

from distr.core.integrations.telegram.dev_proof_packet import ProofPacket, format_proof_packet
from distr.core.integrations.telegram.group_discernment import GroupDiscernmentGuard
from distr.core.integrations.telegram.group_orchestrator import GroupOrchestrator, SeatSpec
from distr.core.integrations.telegram.life_sniffers import MobileConfirmationStore
from distr.core.integrations.telegram.surface_handoff import SurfaceHandoffRouter
from distr.core.integrations.telegram.telegram_reflex import try_handle_reflex
from distr.core.integrations.telegram.topic_project_router import TopicProjectRouter
from distr.core.planning.cutroom_mobile import build_cutroom_review_card, render_mobile_preview


def test_phase1_idle_mac_auto_handoff_routing_and_persistence(tmp_path: Path):
    cfg_path = tmp_path / "handoff.json"
    idle_box = {"s": 12.0}
    router = SurfaceHandoffRouter(
        idle_threshold_s=300.0,
        idle_reader=lambda: idle_box["s"],
        storage_path=cfg_path,
    )

    # Active at desk -> stays quiet on desktop
    d_desk = router.decide_surface(origin_surface="desktop", urgency="normal")
    assert d_desk.target == "desktop"
    assert d_desk.reason == "user_active_at_desktop"

    # Idle >= 5 min -> auto-promotes to Telegram
    idle_box["s"] = 360.0
    d_idle = router.decide_surface(origin_surface="desktop", urgency="normal")
    assert d_idle.target == "telegram"
    assert d_idle.reason == "mac_idle_promoted_to_telegram"

    # Origin Telegram always replies to Telegram even if active at desk
    idle_box["s"] = 1.0
    d_tg = router.decide_surface(origin_surface="telegram", urgency="normal")
    assert d_tg.target == "telegram"

    # Critical alert goes to both surfaces
    d_crit = router.decide_surface(origin_surface="desktop", urgency="critical")
    assert d_crit.target == "both"

    # Config persists across restarts
    router.configure(idle_threshold_s=120.0)
    router2 = SurfaceHandoffRouter(storage_path=cfg_path, idle_reader=lambda: 150.0)
    assert router2.decide_surface().target == "telegram"


def test_phase1_live_tensology_notify_idle_handoff_integration(monkeypatch, tmp_path: Path):
    from distr.core import tensology_notify

    desktop_calls: list[str] = []
    tg_calls: list[str] = []
    monkeypatch.setattr(tensology_notify, "show_desktop_notification", lambda title, body, **kw: desktop_calls.append(title))
    monkeypatch.setattr(tensology_notify, "send_telegram_notification", lambda title, body, **kw: tg_calls.append(title))

    idle_s = {"v": 5.0}
    router = SurfaceHandoffRouter(idle_threshold_s=300.0, idle_reader=lambda: idle_s["v"], storage_path=tmp_path / "h.json")

    # Active at Mac -> desktop only, zero Telegram buzz
    tensology_notify.notify_thread_needs_attention(
        project_name="DecisionsAI",
        thread_title="Build UI",
        status="completed",
        respect_idle_handoff=True,
        handoff_router=router,
    )
    assert len(desktop_calls) == 1 and len(tg_calls) == 0

    # Idle 6 minutes -> promoted to Telegram, desktop skipped
    idle_s["v"] = 360.0
    tensology_notify.notify_thread_needs_attention(
        project_name="DecisionsAI",
        thread_title="Build UI",
        status="completed",
        respect_idle_handoff=True,
        handoff_router=router,
    )
    assert len(desktop_calls) == 1 and len(tg_calls) == 1

    # Critical failure -> delivered to BOTH desktop and Telegram
    idle_s["v"] = 2.0
    tensology_notify.notify_thread_needs_attention(
        project_name="DecisionsAI",
        thread_title="Build UI",
        status="failed",
        respect_idle_handoff=True,
        handoff_router=router,
    )
    assert len(desktop_calls) == 2 and len(tg_calls) == 2


def test_phase2_project_bound_forum_topics_and_reflex_bind(tmp_path: Path):
    store_path = tmp_path / "topic_bindings.json"
    router = TopicProjectRouter(storage_path=store_path)

    r_bind = try_handle_reflex("/bind AuctionNow development", chat_id="-100999", topic_id="42", topic_router=router)
    assert r_bind.handled is True and r_bind.kind == "topic_bound"
    assert r_bind.metadata["project_slug"] == "AuctionNow"

    # Reload from disk and verify lookup
    router2 = TopicProjectRouter(storage_path=store_path)
    binding = router2.resolve_binding("-100999", "42")
    assert binding is not None
    assert binding.project_slug == "AuctionNow"
    assert binding.mempalace_wing == "auctionnow"
    assert router2.find_topic_for_project("auctionnow") == binding

    r_unbind = try_handle_reflex("/unbind", chat_id="-100999", topic_id="42", topic_router=router2)
    assert r_unbind.handled is True and r_unbind.kind == "topic_unbound"
    assert router2.resolve_binding("-100999", "42") is None


def test_phase2_project_control_uses_bound_topic_default_project(tmp_path: Path):
    from distr.core.integrations.telegram.project_control import (
        parse_project_control_command,
        resolve_topic_project_hint,
    )

    router = TopicProjectRouter(storage_path=tmp_path / "bindings.json")
    router.bind_topic("-100555", "77", project_slug="PlanMyCharter", surface="development")

    hint = resolve_topic_project_hint("-100555", "77", topic_router=router)
    assert hint == "PlanMyCharter"

    # Dispatch inside the bound Topic automatically inherits PlanMyCharter with no manual project switch
    cmd = parse_project_control_command("/codex run the pricing tests", default_project_hint=hint)
    assert cmd is not None
    assert cmd.kind == "dispatch"
    assert cmd.backend_id == "codex"
    assert cmd.project_hint == "PlanMyCharter"

    # Explicit project mention in text still overrides the Topic default
    cmd_override = parse_project_control_command(
        "ask codex to check migrations in the AuctionNow project",
        default_project_hint=hint,
    )
    assert cmd_override is not None
    assert cmd_override.project_hint == "AuctionNow"

    # Status inside the bound Topic carries the bound project hint
    cmd_status = parse_project_control_command("/workload", default_project_hint=hint)
    assert cmd_status is not None and cmd_status.kind == "status" and cmd_status.project_hint == "PlanMyCharter"


def test_phase3_mobile_cutroom_preview_and_review_card(tmp_path: Path):
    src = tmp_path / "launch_master.mov"
    src.write_bytes(b"\x00\x00\x00\x18ftypmp42")
    seen_cmd: list[list[str]] = []

    def _fake_ffmpeg(cmd, **kwargs):
        seen_cmd.append(list(cmd))
        out_file = Path(cmd[-1])
        out_file.write_bytes(b"0" * 1024)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    res = render_mobile_preview(src, max_mb=18.0, output_dir=tmp_path, runner=_fake_ffmpeg)
    assert res.ok is True
    assert Path(res.preview_path).is_file()
    assert "+faststart" in seen_cmd[0]

    store = MobileConfirmationStore(default_ttl_s=60.0)
    card = build_cutroom_review_card("Launch Film", res.preview_path, duration_s=14.5, confirmation_store=store)
    assert "Launch Film" in card["caption"]
    buttons = [b["text"] for row in card["reply_markup"]["inline_keyboard"] for b in row]
    assert "Approve & Export 4K" in buttons
    assert "Export 9:16 + 16:9" in buttons

    # Tapping Approve & Export 4K consumes the single-use confirmation token cleanly
    tok = card["tokens"]["export_4k"]
    cb = try_handle_reflex(f"mobconfirm:ok:{tok}", confirmation_store=store)
    assert cb.handled is True and cb.kind == "mobile_confirm_approved"
    assert cb.metadata["payload"]["action"] == "export_4k"

    from distr.core.agent.tools.loader import TOOL_DESCRIPTIONS, TOOL_REGISTRY
    from distr.core.planning.cutroom_mobile import dispatch_cutroom_mobile_action

    assert "CutroomMobilePreviewTool" in TOOL_REGISTRY
    assert "CutroomMobilePreviewTool" in TOOL_DESCRIPTIONS
    dispatched = dispatch_cutroom_mobile_action(cb.metadata["payload"])
    assert dispatched["ok"] is True and dispatched["preset"] == "4k_master"


def test_phase4_development_proof_packet():
    store = MobileConfirmationStore(default_ttl_s=60.0)
    pkt = ProofPacket(
        project_label="DecisionsAI",
        thread_title="Telegram Mobile OS",
        summary_lines=("Added sub-second map and screen reflexes.", "Wired sticky voice reply mode."),
        files_changed=4,
        insertions=180,
        deletions=12,
        tests_passed=25,
        tests_failed=0,
        thread_id="thr-99",
    )
    rendered = format_proof_packet(pkt, confirmation_store=store)
    assert "PASS (25 passed)" in rendered["text"]
    assert "+180 / -12" in rendered["text"]
    assert rendered["tokens"]["merge"]


def test_phase4_live_proof_packet_handoff_and_topic_delivery(monkeypatch, tmp_path: Path):
    from distr.core import tensology_notify

    desktop_seen: list[str] = []
    tg_seen: list[dict] = []
    monkeypatch.setattr(tensology_notify, "show_desktop_notification", lambda title, body, **kw: desktop_seen.append(title))

    class _FakeTG:
        def send_to_telegram(self, **kw):
            tg_seen.append(kw)

    h_router = SurfaceHandoffRouter(idle_threshold_s=300.0, idle_reader=lambda: 400.0, storage_path=tmp_path / "h.json")
    t_router = TopicProjectRouter(storage_path=tmp_path / "t.json")
    t_router.bind_topic("-100888", "55", project_slug="DecisionsAI", surface="development")

    pkt = ProofPacket(
        project_label="DecisionsAI",
        thread_title="Omni-Surface Wiring",
        summary_lines=("Wired proof packet handoff.",),
        files_changed=2,
        insertions=60,
        deletions=5,
        tests_passed=31,
        tests_failed=0,
        thread_id="thr-101",
    )
    res = tensology_notify.send_dev_proof_packet_notification(
        pkt,
        origin_surface="desktop",
        respect_idle_handoff=True,
        handoff_router=h_router,
        topic_router=t_router,
        telegram_manager=_FakeTG(),
    )
    assert res["ok"] is True
    assert res["target"] == "telegram"
    assert res["sent_telegram"] is True and res["sent_desktop"] is False
    assert res["topic_id"] == "55"
    assert len(tg_seen) == 1 and "PASS (31 passed)" in tg_seen[0]["text"]


def test_phase5_multi_agent_group_orchestrator_prevents_loops():
    now = [100.0]
    guard = GroupDiscernmentGuard(max_consecutive_agent_turns=2, per_agent_cooldown_s=45.0, clock=lambda: now[0])
    orch = GroupOrchestrator(guard=guard, max_seats_per_human_turn=2)
    seats = [
        SeatSpec("arch", "Architect", keywords=("database", "schema", "api", "architecture")),
        SeatSpec("ops", "Ops", keywords=("deploy", "nginx", "server", "ssl")),
        SeatSpec("design", "Designer", keywords=("ui", "layout", "css", "button")),
    ]

    # Human asks about database + deploy -> only Architect and Ops respond (Designer stays quiet)
    picked = orch.select_responding_seats(
        "grp-exec",
        incoming_text="Should we deploy the new database schema tonight?",
        sender_id="paul",
        sender_name="Paul",
        incoming_is_agent=False,
        seats=seats,
    )
    assert [s.agent_id for s, _ in picked] == ["arch", "ops"] or set(s.agent_id for s, _ in picked) == {"arch", "ops"}

    # Architect speaks; Ops only wants to say "I agree" -> suppressed! Designer has a real rebuttal -> allowed!
    picked2 = orch.select_responding_seats(
        "grp-exec",
        incoming_text="We should migrate the schema now.",
        sender_id="arch",
        sender_name="Architect",
        incoming_is_agent=True,
        seats=seats,
        proposed_replies={
            "ops": "I agree!",
            "design": "Actually, that breaks the settings modal layout until the CSS lands.",
        },
    )
    assert [s.agent_id for s, _ in picked2] == ["design"]

    # Designer speaks (2nd consecutive agent turn) -> loop breaker stops further agent-to-agent ping-pong
    picked3 = orch.select_responding_seats(
        "grp-exec",
        incoming_text="Actually, that breaks the settings modal layout.",
        sender_id="design",
        sender_name="Designer",
        incoming_is_agent=True,
        seats=seats,
        proposed_replies={"arch": "However, we can feature-flag it."},
    )
    assert picked3 == []
