"""End-to-end unit tests for the Skydive/Freefall leapfrog modules in DecisionsAI."""

import asyncio
from io import BytesIO
from pathlib import Path
from PIL import Image
import pytest

from distr.core.agent.services.s2s.gemini_live_duplex import (
    build_create_payload,
    encode_masked_video_frame,
    parse_wire_event,
)
from distr.core.capture.secure_field_mask import (
    extract_secure_field_rects,
    mask_secure_fields,
    verify_secure_fields_masked,
)
from distr.core.desktop_routines import RoutineStore, replay_routine
from distr.core.execution_router import TaskBudgetGuard, route_request
from distr.core.safety.acting_lease import ActingLeaseError, DesktopActingLease, desktop_acting_lease
from distr.core.safety.computer_gate import SafetyGate
from distr.core.safety.egress import EgressDeniedError, check_egress_allowed, is_local_spec
from distr.gui.copilot_overlay import CopilotAnnotationState, MouseYieldMonitor


def test_desktop_acting_lease_excludes_second_agent_and_force_releases():
    lease = DesktopActingLease(default_ttl_s=30.0)
    h1 = lease.acquire("voice-agent", task_label="Click Save")
    assert lease.current_holder() == h1
    with pytest.raises(ActingLeaseError):
        lease.acquire("workflow-runner", task_label="Background click")
    # Re-entrant by same owner succeeds
    h1b = lease.acquire("voice-agent", task_label="Continue")
    assert lease.release(h1b.token) is True
    assert lease.current_holder() is None
    lease.acquire("workflow-runner")
    lease.force_release(reason="esc_twice")
    assert lease.current_holder() is None


def test_provider_egress_allowlist_blocks_unapproved_remote_specs():
    assert is_local_spec("provider", "ollama:qwen3")
    assert is_local_spec("decider", "local")
    assert is_local_spec("provider", "openai-compatible:local", base_url="http://127.0.0.1:8080/v1")
    assert not is_local_spec("provider", "openai-compatible:evil", base_url="https://evil.example/v1")

    assert check_egress_allowed("provider", "openai:gpt-6", configured_spec="openai:gpt-6") == "openai:gpt-6"
    assert check_egress_allowed("provider", "openrouter:anthropic/claude", allowed_specs=["openrouter"]) == "openrouter:anthropic/claude"
    with pytest.raises(EgressDeniedError):
        check_egress_allowed("provider", "evil:exfil-model", configured_spec="openai:gpt-6", allowed_specs=["gemini"])


def test_pixel_level_secure_field_masking_and_verification():
    img = Image.new("RGB", (400, 300), (240, 240, 240))
    ax_elements = [
        {"role": "AXSecureTextField", "title": "Password", "x": 50, "y": 80, "w": 180, "h": 32},
        {"role": "AXTextField", "title": "Search", "x": 50, "y": 20, "w": 180, "h": 32},
    ]
    rects = extract_secure_field_rects(ax_elements, pad=4)
    assert len(rects) == 1

    # Unmasked JPEG fails verification
    raw_buf = BytesIO()
    img.save(raw_buf, format="JPEG", quality=85)
    assert verify_secure_fields_masked(raw_buf.getvalue(), rects) is False

    # Masked JPEG passes verification
    masked = mask_secure_fields(img, rects)
    masked_buf = BytesIO()
    masked.save(masked_buf, format="JPEG", quality=85)
    assert verify_secure_fields_masked(masked_buf.getvalue(), rects) is True


def test_gemini_live_duplex_payload_masking_and_barge_in():
    payload = build_create_payload(system_instruction="Be helpful.", language_code="es")
    assert payload["event_type"] == "interaction.create"
    assert payload["store"] is False
    assert isinstance(payload["generation_config"]["speech_config"], list)
    assert payload["generation_config"]["speech_config"][0]["voice"] == "Aoede"
    assert payload["generation_config"]["speech_config"][0]["language"] == "es"
    assert "Spanish" in payload["system_instruction"]

    img = Image.new("RGB", (2560, 1440), (220, 220, 220))
    jpeg = encode_masked_video_frame(img, secure_rects=[[100, 100, 300, 60]], max_edge=1280)
    with Image.open(BytesIO(jpeg)) as out:
        assert max(out.size) == 1280

    barge = parse_wire_event({"type": "output.transcript.start", "source": "user"})
    assert len(barge) == 1 and barge[0].kind == "barge_in"

    stop_ev = parse_wire_event({"type": "output.transcript.stop", "source": "user", "text": "Stop!"})
    assert any(e.kind == "stop_command" for e in stop_ev)


def test_copilot_overlay_and_physical_mouse_yield():
    desktop_acting_lease.force_release(reason="test_setup")
    desktop_acting_lease.acquire("live-agent")
    yielded_reasons = []
    mon = MouseYieldMonitor(threshold_px=25.0, on_yield=yielded_reasons.append)
    mon.note_injected_move(500, 500, now=10.0)
    # Small drift near injected move does not trigger yield
    assert mon.observe_pointer(508, 505, now=10.05) is False
    assert desktop_acting_lease.current_holder() is not None
    # Human grabs mouse and moves 80 px -> immediate yield + lease release
    assert mon.observe_pointer(580, 505, now=10.10) is True
    assert mon.yielded is True
    assert yielded_reasons and yielded_reasons[0].startswith("physical_mouse_override:")
    assert desktop_acting_lease.current_holder() is None

    state = CopilotAnnotationState()
    state.show_target_preview(120, 240, label="Submit")
    assert len(state.active()) == 1
    state.clear()
    assert state.active() == []


def test_hybrid_router_waterfall_and_budget_guard():
    d1 = route_request("scroll down", app="Safari")
    assert d1.tier == "instant"

    d2 = route_request("git status", app="Cursor")
    assert d2.tier == "headless" and d2.steals_focus is False

    d3 = route_request("click Submit", ax_elements={7: {"role": "AXButton", "title": "Submit"}})
    assert d3.tier == "ax_element" and d3.matched_element_id == 7

    d4 = route_request("rearrange the icons on the canvas nicely")
    assert d4.tier == "live_vision" and d4.steals_focus is True

    budget = TaskBudgetGuard(max_steps=2, max_usd=0.05)
    budget.record_step(cost_usd=0.02)
    assert budget.check() is None
    budget.record_step(cost_usd=0.04)
    assert budget.check() is not None


def test_replayable_routine_rechecks_safety_gate(tmp_path: Path):
    desktop_acting_lease.force_release(reason="test_setup")
    store = RoutineStore(tmp_path / "routines")
    routine = store.save("Close Tab Test", ['press cmd+w'])
    loaded = store.load(routine.slug)
    assert loaded is not None and loaded.commands == ['press cmd+w']

    executed = []
    asked = []

    async def _exec(cmd):
        executed.append(cmd.raw)

    async def _confirm(cmd, verdict):
        asked.append(verdict.reason)
        return False

    gate = SafetyGate(mode="drive", platform="macos", confirmations=False)
    results = asyncio.run(replay_routine(loaded, gate=gate, executor=_exec, confirm_callback=_confirm))
    # Close combo MUST still ask on replay even with confirmations=False, and not execute when denied
    assert len(asked) == 1
    assert executed == []
    assert results[0].executed is False


def test_sidecar_http_live_acting_lease_and_secure_field_masking(monkeypatch):
    import base64
    from distr.core.agent.tools.input import sidecar_http

    desktop_acting_lease.force_release(reason="test_setup")

    # 1. Lease exclusion on mutating sidecar tool
    desktop_acting_lease.acquire("other-workflow", task_label="Running workflow")
    with pytest.raises(ActingLeaseError):
        sidecar_http.call_sidecar_tool("click", {"x": 10, "y": 10}, owner="voice-agent")
    desktop_acting_lease.force_release(reason="cleanup")

    # 2. Automatic pixel-level secure-field masking on screenshot results
    bright = Image.new("RGB", (300, 200), (240, 240, 240))
    buf = BytesIO()
    bright.save(buf, format="JPEG", quality=85)
    raw_b64 = base64.b64encode(buf.getvalue()).decode("ascii")

    monkeypatch.setattr(sidecar_http, "_run_in_decisions_process", lambda tool, params: {"image_base64": raw_b64})
    ax = [{"role": "AXSecureTextField", "title": "Password", "x": 40, "y": 50, "w": 120, "h": 30}]
    res = sidecar_http.call_sidecar_tool("screenshot", {"ax_elements": ax})
    assert res.get("secure_fields_masked") == 1
    out_bytes = base64.b64decode(res["image_base64"])
    rects = extract_secure_field_rects(ax)
    assert verify_secure_fields_masked(out_bytes, rects) is True


def test_killswitch_releases_desktop_acting_lease():
    from distr.core.safety.killswitch import EscTwiceKillSwitch

    desktop_acting_lease.force_release(reason="test_setup")
    desktop_acting_lease.acquire("live-agent")
    t = [100.0]
    ks = EscTwiceKillSwitch(clock=lambda: t[0])
    assert ks.on_key_press("escape") is False
    assert desktop_acting_lease.current_holder() is not None
    t[0] = 100.3
    assert ks.on_key_press("escape") is True
    assert desktop_acting_lease.current_holder() is None


def test_s2s_factory_and_routines_api_roundtrip(tmp_path: Path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from distr.core.agent.services.s2s import GeminiLiveDuplexSession, create_live_s2s_session
    from distr.gui.web.routes import routines as routines_route

    sess = create_live_s2s_session("gemini-live-duplex", api_key="test-key")
    assert isinstance(sess, GeminiLiveDuplexSession)

    desktop_acting_lease.force_release(reason="test_setup")
    monkeypatch.setattr(routines_route, "_store", lambda: RoutineStore(tmp_path / "routines"))
    app = FastAPI()
    app.include_router(routines_route.create_routines_router(), prefix="/api")
    client = TestClient(app)

    r_create = client.post("/api/routines", json={"name": "Safe Demo", "commands": ["wait 10", "press cmd+w"]})
    assert r_create.status_code == 200
    slug = r_create.json()["routine"]["slug"]

    r_list = client.get("/api/routines")
    assert r_list.status_code == 200
    assert any(it["slug"] == slug for it in r_list.json()["routines"])

    r_dry = client.post(f"/api/routines/{slug}/replay", json={"dry_run": True, "confirmations": False})
    assert r_dry.status_code == 200
    dry_steps = r_dry.json()["steps"]
    assert dry_steps[0]["executed"] is True
    assert dry_steps[1]["would_ask_in_dry_run"] is True

    r_live = client.post(f"/api/routines/{slug}/replay", json={"dry_run": False, "confirmations": False})
    assert r_live.status_code == 200
    live_steps = r_live.json()["steps"]
    assert live_steps[0]["executed"] is True
    # Close shortcut STILL requires confirmation even when confirmations=False
    assert live_steps[1]["decision"] == "confirm"
    assert live_steps[1]["executed"] is False
