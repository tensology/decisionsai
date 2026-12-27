"""Tests for Product Polish items 1, 3, 4, 5, and 6."""

from __future__ import annotations

import os
import time
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from distr.core.agent.services.llm.voice_turn_policy import (
    get_voice_policy_generation,
    reload_voice_policy_config,
    voice_prosody_instruction,
    window_messages_for_voice_turn,
)
from distr.core.onboarding_state import (
    OnboardingState,
    load_onboarding_state,
    magic_moment_status,
    save_onboarding_state,
)
from distr.core.storage_maintenance import _prune_old_projection_backups, storage_breakdown
from distr.core.turn_runtime.waterfall import (
    TurnWaterfall,
    diagnose_waterfall_bottleneck,
    get_recent_waterfalls,
    reset_waterfalls,
)
from distr.gui.web.routes.observability import create_routes as create_observability_routes
from distr.gui.web.routes.settings import onboarding as onboarding_routes


def test_turn_xray_waterfall_bottleneck_and_route() -> None:
    reset_waterfalls()
    wf = TurnWaterfall(chat_id=77, provider="openrouter", model="deepseek/v4.1-flash")
    wf.mark_submitted(10.0)
    wf.mark_context_ready(10.12)
    wf.mark_llm_request_sent(10.12)
    wf.mark_llm_first_token(13.40)  # 3.28s TTFT -> triggers bottleneck warning
    wf.mark_tts_first_audio(14.00)
    wf.record_provider_usage(output_tokens=42)
    wf.finish(14.50)

    recent = get_recent_waterfalls(limit=5, chat_id=77)
    assert len(recent) == 1
    assert "LLM 3.28s" in recent[0]["xray_pill"]
    assert recent[0]["bottleneck"] is not None
    assert recent[0]["bottleneck"]["stage"] == "llm"

    app = FastAPI()
    app.include_router(create_observability_routes(), prefix="/api")
    client = TestClient(app)
    res = client.get("/api/diagnostics/turns?chat_id=77&limit=5")
    assert res.status_code == 200
    body = res.json()
    assert len(body["turns"]) == 1
    assert body["turns"][0]["bottleneck"]["stage"] == "llm"


def test_magic_moment_state_and_endpoints(tmp_path: Path, monkeypatch) -> None:
    state_file = tmp_path / "onboarding_state.json"
    monkeypatch.setattr("distr.core.onboarding_state.default_state_path", lambda: state_file)
    save_onboarding_state(OnboardingState(resume_step="practice", completed=False), state_file)

    status = magic_moment_status(load_onboarding_state(state_file))
    assert status["show"] is True
    assert status["completed_count"] == 0

    app = FastAPI()
    from fastapi import APIRouter

    router = APIRouter()
    onboarding_routes.register_routes(router, None)
    app.include_router(router, prefix="/api")
    client = TestClient(app)

    r1 = client.post("/api/onboarding/magic-moment/step", json={"step": "mic_check"})
    assert r1.status_code == 200
    assert r1.json()["completed_count"] == 1

    r2 = client.post("/api/onboarding/magic-moment/complete", json={"skipped": True})
    assert r2.status_code == 200
    assert r2.json()["practice_completed"] is True
    assert r2.json()["show"] is False


def test_storage_breakdown_and_projection_backup_rotation(tmp_path: Path) -> None:
    db_root = tmp_path / "db"
    tmp_root = tmp_path / "tmp"
    images_dir = db_root / "projection_store_backups" / "images"
    images_dir.mkdir(parents=True)
    tmp_root.mkdir(parents=True)

    # Create 4 snapshot folders with staggered mtimes; keep_last=2 must retain the 2 newest.
    for idx, name in enumerate(("snap_1", "snap_2", "snap_3", "snap_4")):
        d = images_dir / name
        d.mkdir()
        f = d / "data.bin"
        f.write_bytes(b"x" * 1024)
        ts = time.time() - (400 - idx * 100)
        os.utime(d, (ts, ts))

    (tmp_root / "tts_chat_test.wav").write_bytes(b"0" * 512)

    before = storage_breakdown(db_root=db_root, tmp_root=tmp_root)
    keys = {item["key"]: item for item in before["items"]}
    assert keys["projection_store_backups"]["snapshot_count"] == 4
    assert keys["tmp_tts"]["file_count"] == 1

    pruned = _prune_old_projection_backups(db_root, keep_last=2)
    assert pruned["projection_backups_pruned"] == 2
    remaining = sorted(p.name for p in images_dir.iterdir() if p.is_dir())
    assert remaining == ["snap_3", "snap_4"]


def test_voice_policy_hot_reload_and_windowing() -> None:
    before_gen = get_voice_policy_generation()
    state = reload_voice_policy_config({"voice_max_history_messages": 12})
    try:
        assert state["generation"] == before_gen + 1
        assert state["voice_max_history_messages"] == 12
        msgs = [{"role": "system", "content": "sys"}] + [
            {"role": "user" if i % 2 == 0 else "assistant", "content": f"m{i}"} for i in range(40)
        ]
        windowed = window_messages_for_voice_turn(msgs)
        assert len(windowed) == 13
        assert windowed[0]["role"] == "system"
        assert "laugh" in voice_prosody_instruction().lower()
    finally:
        reload_voice_policy_config({"voice_max_history_messages": None})


def test_starter_routine_toggle_is_idempotent(monkeypatch) -> None:
    from distr.gui.web.routes import automations as auto_routes

    store: list[dict] = []

    def _list():
        return list(store)

    def _create(**kwargs):
        rec = {"id": len(store) + 1, **kwargs}
        store.append(rec)
        return rec

    def _update(aid, **kwargs):
        for item in store:
            if item["id"] == aid:
                item.update(kwargs)
                return item
        return None

    monkeypatch.setattr(auto_routes, "list_automations", _list)
    monkeypatch.setattr(auto_routes, "create_automation", _create)
    monkeypatch.setattr(auto_routes, "update_automation", _update)

    app = FastAPI()
    app.include_router(auto_routes.create_routes(), prefix="/api")
    client = TestClient(app)

    r1 = client.post("/api/automations/presets/weekly_storage_hygiene/toggle")
    assert r1.status_code == 200
    assert r1.json()["action"] == "created"
    assert r1.json()["enabled"] is True
    assert len(store) == 1

    r2 = client.post("/api/automations/presets/weekly_storage_hygiene/toggle")
    assert r2.status_code == 200
    assert r2.json()["action"] == "toggled"
    assert r2.json()["enabled"] is False
    assert len(store) == 1  # No duplicate created!
