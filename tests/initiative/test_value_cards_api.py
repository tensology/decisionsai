"""Tests for Phase 7 Proactive Value Cards backend helpers and HTTP routes."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from distr.core.initiative import suggestion_store
from distr.core.initiative.value_monitor import (
    build_investigation_brief,
    format_value_card_telegram,
    trash_stale_download_files,
)
from distr.gui.web.routes.development.incoming import register_routes


def _build_client() -> TestClient:
    app = FastAPI()
    router = APIRouter()
    register_routes(router, templates=None)
    app.include_router(router)
    return TestClient(app)


def test_trash_stale_download_files_moves_safely_and_rejects_traversal(tmp_path: Path):
    downloads = tmp_path / "Downloads"
    trash = tmp_path / ".Trash"
    outside = tmp_path / "outside.dmg"
    downloads.mkdir()
    trash.mkdir()
    outside.write_bytes(b"outside")

    valid_dmg = downloads / "OldInstaller.dmg"
    valid_dmg.write_bytes(b"x" * (2 * 1024 * 1024))
    existing_in_trash = trash / "OldInstaller.dmg"
    existing_in_trash.write_bytes(b"already-in-trash")

    unsupported = downloads / "notes.txt"
    unsupported.write_text("keep me")

    symlink_dmg = downloads / "link.dmg"
    symlink_dmg.symlink_to(outside)

    result = trash_stale_download_files(
        [
            "OldInstaller.dmg",
            "../outside.dmg",
            "/etc/passwd",
            ".hidden.dmg",
            "notes.txt",
            "link.dmg",
            "missing.zip",
        ],
        downloads_dir=downloads,
        trash_dir=trash,
    )

    assert len(result["trashed"]) == 1
    assert result["trashed"][0]["name"] == "OldInstaller.dmg"
    assert result["trashed"][0]["trash_name"] != "OldInstaller.dmg"
    assert result["reclaimed_mb"] == 2.0
    assert not valid_dmg.exists()
    assert existing_in_trash.read_bytes() == b"already-in-trash"
    assert (trash / result["trashed"][0]["trash_name"]).exists()

    # Unsafe / unsupported files untouched
    assert outside.exists()
    assert unsupported.exists()
    assert symlink_dmg.is_symlink()
    skipped_reasons = {row["name"]: row["reason"] for row in result["skipped"]}
    assert skipped_reasons["../outside.dmg"] == "invalid_filename"
    assert skipped_reasons["/etc/passwd"] == "invalid_filename"
    assert skipped_reasons[".hidden.dmg"] == "invalid_filename"
    assert skipped_reasons["notes.txt"] == "unsupported_extension"
    assert skipped_reasons["link.dmg"] == "not_found_or_not_file"
    assert skipped_reasons["missing.zip"] == "not_found_or_not_file"


def test_format_value_card_telegram_strips_dashes_and_local_paths():
    text = format_value_card_telegram(
        {
            "kind": "site_health",
            "title": "Site outage \u2014 brightside.example.com",
            "text": "Checked from /Users/demo/dev/app.py \u2013 HTTP 503 returned.",
        }
    )
    assert "\u2014" not in text
    assert "\u2013" not in text
    assert "/Users/demo" not in text
    assert "brightside.example.com" in text
    assert "Development > Incoming > Proactive" in text


def test_build_investigation_brief_for_site_and_automation():
    title, prompt, _ = build_investigation_brief(
        {
            "kind": "site_health",
            "text": "brightside.example.com appears down.",
            "rubric": {
                "title": "Site outage: brightside.example.com",
                "payload": {"url": "https://brightside.example.com", "host": "brightside.example.com", "status_code": 503},
            },
        }
    )
    assert "brightside.example.com" in title
    assert "HTTP 503" in prompt

    title2, prompt2, _ = build_investigation_brief(
        {
            "kind": "automation_health",
            "text": "Mailgun alert failed.",
            "rubric": {
                "title": "Failing automation: Mailgun monitor",
                "payload": {"workflow_id": 42, "name": "Mailgun monitor", "recent_failures": 3},
            },
        }
    )
    assert "Mailgun monitor" in title2
    assert "#42" in prompt2
    assert "3 times" in prompt2


def test_value_suggestions_http_endpoints_lifecycle(tmp_path: Path):
    client = _build_client()
    fake_store: list[dict] = [
        {
            "id": 101,
            "kind": "site_health",
            "text": "brightside.example.com appears down (HTTP 503).",
            "confidence": 0.9,
            "rubric": {
                "title": "Site outage: brightside.example.com",
                "payload": {"url": "https://brightside.example.com", "host": "brightside.example.com", "status_code": 503},
            },
            "status": "new",
            "created_at": 1700000000.0,
        },
        {
            "id": 102,
            "kind": "disk_hygiene",
            "text": "Old installers in Downloads.",
            "confidence": 0.75,
            "rubric": {
                "title": "Downloads cleanup opportunity",
                "payload": {
                    "reclaimable_gb": 1.2,
                    "top_items": [{"name": "OldApp.dmg", "size_mb": 1200.0, "age_days": 60}],
                },
            },
            "status": "new",
            "created_at": 1700000010.0,
        },
    ]
    muted: set[str] = set()

    def _recent(limit=20, include_dismissed=False):
        return [r for r in fake_store if include_dismissed or r["status"] == "new"][:limit]

    def _get_by_id(sid):
        for r in fake_store:
            if r["id"] == int(sid):
                return r
        return None

    def _dismiss(sid):
        for r in fake_store:
            if r["id"] == int(sid) and r["status"] != "dismissed":
                r["status"] = "dismissed"
                return True
        return False

    def _mute(kind):
        muted.add(str(kind).lower())
        return True

    def _unmute(kind):
        muted.discard(str(kind).lower())
        return True

    with (
        patch.object(suggestion_store, "recent", side_effect=_recent),
        patch.object(suggestion_store, "get_by_id", side_effect=_get_by_id),
        patch.object(suggestion_store, "dismiss", side_effect=_dismiss),
        patch.object(suggestion_store, "mute_kind", side_effect=_mute),
        patch.object(suggestion_store, "unmute_kind", side_effect=_unmute),
        patch.object(suggestion_store, "muted_kinds", side_effect=lambda: set(muted)),
    ):
        # 1. List
        r = client.get("/development/incoming/value-suggestions")
        assert r.status_code == 200
        assert len(r.json()["items"]) == 2

        # 2. Trash requires explicit confirmed=True
        r_unconfirmed = client.post(
            "/development/incoming/value-suggestions/102/trash-files",
            json={"filenames": ["OldApp.dmg"], "confirmed": False},
        )
        assert r_unconfirmed.status_code == 422

        # 3. Trash succeeds with confirmed=True and dismisses suggestion
        with patch(
            "distr.core.initiative.value_monitor.trash_stale_download_files",
            return_value={"trashed": [{"name": "OldApp.dmg", "size_mb": 1200.0}], "skipped": [], "reclaimed_mb": 1200.0},
        ):
            r_trash = client.post(
                "/development/incoming/value-suggestions/102/trash-files",
                json={"filenames": ["OldApp.dmg"], "confirmed": True},
            )
        assert r_trash.status_code == 200
        body = r_trash.json()
        assert body["success"] is True
        assert body["reclaimed_mb"] == 1200.0
        assert body["dismissed"] is True

        # 4. Mute & Unmute
        r_mute = client.post("/development/incoming/value-suggestions/mute", json={"kind": "site_health"})
        assert r_mute.status_code == 200
        assert "site_health" in r_mute.json()["muted_kinds"]
        assert fake_store[0]["status"] == "dismissed"

        r_unmute = client.post("/development/incoming/value-suggestions/unmute", json={"kind": "site_health"})
        assert r_unmute.status_code == 200
        assert "site_health" not in r_unmute.json()["muted_kinds"]


def test_value_suggestion_investigate_creates_thread_and_dismisses():
    client = _build_client()
    fake_row = {
        "id": 205,
        "kind": "site_health",
        "text": "brightside.example.com appears down (HTTP 503).",
        "confidence": 0.9,
        "rubric": {
            "title": "Site outage: brightside.example.com",
            "payload": {"url": "https://brightside.example.com", "host": "brightside.example.com", "status_code": 503},
        },
        "status": "new",
    }
    dismissed_ids: list[int] = []
    marked_ids: list[int] = []

    class _DummyDB:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, _model, _pk):
            return None

        def commit(self):
            pass

    with (
        patch.object(suggestion_store, "get_by_id", return_value=fake_row),
        patch.object(suggestion_store, "dismiss", side_effect=lambda sid: dismissed_ids.append(int(sid)) or True),
        patch("distr.core.initiative.value_monitor.build_investigation_brief", return_value=("Site outage: brightside.example.com", "Investigate brightside.example.com", None)),
        patch("distr.core.settings.load_settings_from_db", return_value={"conversational_llm_provider": "openrouter", "conversational_llm_model": "deepseek/deepseek-v4.1-flash"}),
        patch("distr.core.chat.ChatService.create_new_chat", return_value=(9911, None)) as create_chat,
        patch("distr.core.db.get_session", return_value=_DummyDB()),
        patch("distr.core.workflow.development_threads.mark_development_thread", side_effect=lambda cid: marked_ids.append(int(cid))),
    ):
        resp = client.post("/development/incoming/value-suggestions/205/investigate")
    assert resp.status_code == 200
    data = resp.json()
    assert data["success"] is True
    assert data["chat_id"] == 9911
    assert data["thread_url"] == "/development/threads/9911/"
    assert dismissed_ids == [205]
    assert marked_ids == [9911]
    assert create_chat.called


def test_resolve_live_llm_client_reads_openrouter_key_setting():
    from distr.core.evals.runner import _resolve_live_llm_client

    with patch(
        "distr.core.utils.load_settings_from_db",
        return_value={
            "conversational_llm_provider": "openrouter",
            "conversational_llm_model": "deepseek/deepseek-v4.1-flash",
            "openrouter_key": "sk-or-test-key",
        },
    ):
        client, model = _resolve_live_llm_client()
    assert model == "deepseek/deepseek-v4.1-flash"
    assert "openrouter.ai" in str(client.base_url)


def test_machine_control_daily_macos_actions_mocked():
    from distr.core.agent.tools.system.machine_control import MachineControlTool

    tool = MachineControlTool()
    with patch("distr.core.agent.tools.system.machine_control.sys.platform", "darwin"):
        with patch(
            "distr.core.agent.tools.system.machine_control._run_cmd",
            return_value=(True, "Finder, Brave Browser, Spotify"),
        ):
            out = tool._run(action="list_running_apps")
            assert "Brave Browser" in out and "Spotify" in out

        with patch(
            "distr.core.agent.tools.system.machine_control._run_cmd",
            return_value=(True, "Cursor"),
        ):
            assert "Cursor" in tool._run(action="active_app")

        with patch(
            "distr.core.agent.tools.system.machine_control._run_cmd",
            return_value=(True, ""),
        ) as mock_run:
            res = tool._run(action="open_app", app_name='Spotify"; rm -rf /')
            assert "Opened Spotify" in res
            called_args = mock_run.call_args[0][0]
            assert called_args[0] == "open" and called_args[1] == "-a"
            assert ";" not in called_args[2] and '"' not in called_args[2]

        with patch(
            "distr.core.agent.tools.system.machine_control._run_cmd",
            return_value=(True, '{"SPBluetoothDataType": [{"controller_properties": {"controller_state": "attrib_on"}, "device_connected": [{"AirPods Pro": {}}]}]}'),
        ):
            bt = tool._run(action="bluetooth_status")
            assert "Bluetooth is on" in bt and "AirPods Pro" in bt


def test_initiative_settings_monitored_urls_and_quiet_hours_roundtrip():
    from distr.gui.web.routes.settings.initiative import register_routes as register_init_routes

    app = FastAPI()
    router = APIRouter()
    register_init_routes(router, templates=None)
    app.include_router(router)
    client = TestClient(app)

    saved: dict = {}
    with patch("distr.core.settings.save_settings_to_db", side_effect=lambda d: saved.update(d)):
        resp = client.post(
            "/initiative",
            json={
                "initiative_level": "operate",
                "initiative_monitored_urls": "https://brightside.example.com, https://bookingportal.com\n",
                "initiative_quiet_hours_start": 25,
                "initiative_quiet_hours_end": -3,
            },
        )
    assert resp.status_code == 200
    assert saved["initiative_monitored_urls"] == "https://brightside.example.com\nhttps://bookingportal.com"
    assert saved["initiative_quiet_hours_start"] == 23
    assert saved["initiative_quiet_hours_end"] == 0
