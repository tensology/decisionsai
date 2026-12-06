"""Regression and hardening tests for third-party connectors, OAuth, and relays."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from distr.core.agent.services.integrations.google_workspace import GoogleWorkspaceConnector
from distr.core.api_validation import validate_connector
from distr.gui.web.oauth import extract_google_oauth_client
from distr.gui.web.routes.settings.advanced import register_routes


def _make_client() -> TestClient:
    app = FastAPI()
    register_routes(app, templates=None)
    return TestClient(app)


class _FakeAsyncResponse:
    def __init__(self, status_code: int, body=None, text: str = ""):
        self.status_code = status_code
        self._body = body
        self.text = text

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class _FakeAsyncClient:
    def __init__(self, *, get_resp=None, post_resp=None, raise_exc=None):
        self._get_resp = get_resp
        self._post_resp = post_resp
        self._raise_exc = raise_exc

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get(self, url, headers=None):
        if self._raise_exc:
            raise self._raise_exc
        return self._get_resp

    async def post(self, url, headers=None):
        if self._raise_exc:
            raise self._raise_exc
        return self._post_resp


def test_whatsapp_disconnect_clears_local_db_when_relay_succeeds():
    client = _make_client()
    stored = {
        "connected_accounts": [
            {"provider": "whatsapp", "jid": "123@s.whatsapp.net", "status": "connected"},
            {"provider": "google", "access_token": "tok"},
        ]
    }
    saved_updates = []

    with (
        patch("httpx.AsyncClient", return_value=_FakeAsyncClient(post_resp=_FakeAsyncResponse(200, {"success": True}))),
        patch("distr.core.settings.load_settings_from_db", return_value=stored),
        patch("distr.core.settings.save_settings_to_db", side_effect=saved_updates.append),
    ):
        resp = client.post("/advanced/whatsapp/disconnect")

    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    assert body["relay_cleared"] is True
    assert len(saved_updates) == 1
    assert saved_updates[0] == {"connected_accounts": [{"provider": "google", "access_token": "tok"}]}


def test_whatsapp_disconnect_still_clears_local_db_when_relay_unreachable():
    client = _make_client()
    stored = {"connected_accounts": [{"provider": "whatsapp", "status": "connected"}]}
    saved_updates = []

    with (
        patch("httpx.AsyncClient", return_value=_FakeAsyncClient(raise_exc=RuntimeError("connection refused"))),
        patch("distr.core.settings.load_settings_from_db", return_value=stored),
        patch("distr.core.settings.save_settings_to_db", side_effect=saved_updates.append),
    ):
        resp = client.post("/advanced/whatsapp/disconnect")

    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    assert body["relay_cleared"] is False
    assert "warning" in body
    assert saved_updates == [{"connected_accounts": []}]


def test_whatsapp_status_handles_non_json_relay_error():
    client = _make_client()
    bad_resp = _FakeAsyncResponse(502, ValueError("not json"), text="<html>502 Bad Gateway</html>")

    with patch("httpx.AsyncClient", return_value=_FakeAsyncClient(get_resp=bad_resp)):
        resp = client.get("/advanced/whatsapp/status")

    assert resp.status_code == 502
    body = resp.json()
    assert body["status"] == "error"
    assert "502" in body["error"]


def test_google_oauth_supports_installed_desktop_json(tmp_path):
    installed_cfg = {
        "installed": {
            "client_id": "desktop-client-id.apps.googleusercontent.com",
            "client_secret": "desktop-secret",
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
        }
    }
    assert extract_google_oauth_client(installed_cfg)["client_id"] == "desktop-client-id.apps.googleusercontent.com"

    client = _make_client()
    with patch("distr.gui.web.oauth.load_google_oauth_config", return_value=installed_cfg):
        resp = client.get("/advanced/google/oauth-url")

    assert resp.status_code == 200
    body = resp.json()
    assert body["url"] is not None
    assert "desktop-client-id.apps.googleusercontent.com" in body["url"]
    assert body["state"]


def test_google_upload_rejects_missing_client_secret():
    client = _make_client()
    resp = client.post(
        "/advanced/google/upload-config",
        json={"content": json.dumps({"web": {"client_id": "only-id"}})},
    )
    assert resp.status_code == 400
    assert "client_secret" in resp.json()["error"]


def test_google_callback_error_includes_reason_and_clears_backoff_on_disconnect():
    client = _make_client()
    resp = client.get("/advanced/google/callback?error=access_denied&state=missing", follow_redirects=False)
    assert resp.status_code == 302
    assert "google=error" in resp.headers["location"]
    assert "google_reason=denied" in resp.headers["location"]

    GoogleWorkspaceConnector._google_refresh_retry_after_global = datetime.utcnow() + timedelta(minutes=10)
    GoogleWorkspaceConnector._google_refresh_error_global = "stale error"
    with (
        patch("distr.core.settings.load_settings_from_db", return_value={"connected_accounts": []}),
        patch("distr.core.settings.save_settings_to_db"),
    ):
        dresp = client.post("/advanced/google/disconnect")
    assert dresp.status_code == 200
    assert GoogleWorkspaceConnector._google_refresh_retry_after_global is None
    assert GoogleWorkspaceConnector._google_refresh_error_global is None


def test_google_save_tokens_uses_encrypted_settings_path():
    saved_updates = []
    connector = GoogleWorkspaceConnector.__new__(GoogleWorkspaceConnector)
    connector.access_token = "fresh-access-token"
    connector.refresh_token = "kept-refresh-token"
    connector.token_expires_at = datetime.utcnow() + timedelta(hours=1)

    with (
        patch(
            "distr.core.settings.load_settings_from_db",
            return_value={"connected_accounts": [{"provider": "google", "access_token": "old"}]},
        ),
        patch("distr.core.settings.save_settings_to_db", side_effect=saved_updates.append),
    ):
        connector._save_tokens_to_db()

    assert len(saved_updates) == 1
    google_row = saved_updates[0]["connected_accounts"][0]
    assert google_row["access_token"] == "fresh-access-token"
    assert google_row["refresh_token"] == "kept-refresh-token"
    assert google_row["connected_at"]


def test_telegram_status_extracts_nested_connection_user_id_and_app_user_id():
    client = _make_client()
    fake_resp = MagicMock()
    fake_resp.status_code = 200
    fake_resp.json.return_value = {
        "status": "connected",
        "connection": {
            "app_user_id": "session_abc123",
            "user_id": 987654321,
            "username": "paul",
        },
    }

    with patch("requests.get", return_value=fake_resp) as mock_get:
        resp = client.post("/advanced/telegram/status", json={"token": "tok_123"})

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "connected"
    assert body["user_id"] == 987654321
    assert body["app_user_id"] == "session_abc123"
    assert mock_get.called


def test_telegram_request_reuses_existing_desktop_app_user_id():
    client = _make_client()
    fake_resp = MagicMock()
    fake_resp.status_code = 200
    fake_resp.json.return_value = {
        "token": "pair_tok",
        "link": "https://t.me/DecisionsAIBot?start=pair_tok",
        "qr_code": "data:image/png;base64,AAA",
        "app_user_id": "session_existing",
    }

    with (
        patch(
            "distr.core.settings.load_settings_from_db",
            return_value={"connected_accounts": [{"provider": "mobile", "app_user_id": "session_existing"}]},
        ),
        patch("requests.post", return_value=fake_resp) as mock_post,
    ):
        resp = client.post("/advanced/telegram/request")

    assert resp.status_code == 200
    body = resp.json()
    assert body["app_user_id"] == "session_existing"
    assert body["link"].startswith("https://telegram.me/")
    sent_payload = json.loads(mock_post.call_args.kwargs["data"])
    assert sent_payload["app_user_id"] == "session_existing"


def test_jira_account_edit_preserves_saved_secrets_and_rejects_duplicate_names():
    client = _make_client()
    existing = [
        {
            "provider": "jira",
            "name": "Work Jira",
            "server_url": "https://work.atlassian.net",
            "email": "dev@example.com",
            "api_token": "secret-jira-token",
            "is_valid": True,
        }
    ]
    saved_updates = []
    ok_resp = MagicMock(status_code=200)

    with (
        patch("distr.core.settings.load_settings_from_db", return_value={"connected_accounts": list(existing)}),
        patch("distr.core.settings.save_settings_to_db", side_effect=saved_updates.append),
        patch("requests.get", return_value=ok_resp),
    ):
        # Duplicate name when creating new account fails
        dup_resp = client.post(
            "/advanced/accounts",
            json={
                "provider": "jira",
                "name": "Work Jira",
                "server_url": "https://other.atlassian.net",
                "email": "a@b.com",
                "api_token": "tok",
            },
        )
        assert dup_resp.json()["success"] is False
        assert "already exists" in dup_resp.json()["error"]

        # Editing with blank email/token preserves existing secrets
        edit_resp = client.post(
            "/advanced/accounts",
            json={
                "provider": "jira",
                "original_name": "Work Jira",
                "name": "Primary Jira",
                "server_url": "https://work.atlassian.net",
                "email": "",
                "api_token": "",
            },
        )
        assert edit_resp.json()["success"] is True

    assert len(saved_updates) == 1
    updated = saved_updates[0]["connected_accounts"][0]
    assert updated["name"] == "Primary Jira"
    assert updated["email"] == "dev@example.com"
    assert updated["api_token"] == "secret-jira-token"


def test_connector_validators_and_endpoint():
    class _FakeHttpResp:
        def __init__(self, status: int, body: bytes):
            self.status = status
            self._body = body

        def read(self):
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    with patch("urllib.request.urlopen", return_value=_FakeHttpResp(200, b'{"ok": true}')):
        ok, err = validate_connector("slack", "xoxb-valid")
        assert ok is True and err == ""

    with patch("urllib.request.urlopen", return_value=_FakeHttpResp(200, b'{"ok": false, "error": "invalid_auth"}')):
        ok, err = validate_connector("slack", "xoxb-bad")
        assert ok is False and "Invalid" in err

    with patch("urllib.request.urlopen", return_value=_FakeHttpResp(200, b'{"data": {"me": {"id": "1"}} }')):
        ok, err = validate_connector("monday", "mon-valid")
        assert ok is True and err == ""

    client = _make_client()
    with (
        patch("distr.core.settings.load_settings_from_db", return_value={"connected_accounts": []}),
        patch("distr.core.api_validation.validate_connector", return_value=(True, "")),
    ):
        resp = client.post("/advanced/validate/connector", json={"provider": "discord", "token": "bot-tok"})
    assert resp.status_code == 200
    assert resp.json() == {"valid": True, "error": ""}
