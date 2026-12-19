"""Tests for Telegram 'remote reload' token rotation and immediate expiry."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from distr.core.integrations.telegram import messages as tg_messages
from distr.core.integrations.telegram import utils as tg_utils


class _DummyRemoteManager(tg_messages.TelegramMessagesMixin):
    def __init__(self, chat_id: int = 984897897):
        self.chat_id = chat_id
        self.telegram_user_id = chat_id
        self.server_url = "wss://decisions.tensology.com/ws/telegram"
        self.sent: list[str] = []
        self._webrtc_server = MagicMock()
        self._processed_message_ids = set()
        self._processed_message_hashes = set()
        self._max_processed_cache_size = 500
        self._chat_id_confirmed = True

    def _get_chat_id(self):
        return self.chat_id

    def send_to_telegram(self, text: str, **kwargs):
        self.sent.append(text)


@pytest.fixture(autouse=True)
def _clear_nonces():
    tg_utils._remote_channel_nonces.clear()
    yield
    tg_utils._remote_channel_nonces.clear()


def test_is_remote_reload_request_matching():
    for phrase in (
        "remote reload",
        "Remote Reload",
        "reload remote",
        "remote refresh",
        "refresh remote",
        "please remote reload",
        "new remote link",
    ):
        assert tg_messages._is_remote_reload_request(phrase), phrase

    for non_match in (
        "remote",
        "remote control",
        "remote link",
        "can you reload the page on my remote desktop",
    ):
        assert not tg_messages._is_remote_reload_request(non_match), non_match


def test_remote_reload_rotates_channel_and_updates_subsequent_remote(monkeypatch):
    mgr = _DummyRemoteManager(chat_id=123456)
    old_hash = tg_utils.hash_channel_id(123456)
    rotated_nonce = "deadbeef1234567890abcdef"
    expected_new_hash = tg_utils.hash_channel_id(123456, nonce=rotated_nonce)
    assert expected_new_hash != old_hash

    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["url"] = url
        captured["json"] = json
        captured["headers"] = headers
        return SimpleNamespace(
            status_code=200,
            json=lambda: {
                "ok": True,
                "channel": expected_new_hash,
                "nonce": rotated_nonce,
                "remote_url": f"https://decisions.tensology.com/api/remote/?channel={expected_new_hash}",
            },
            text="",
        )

    import requests

    monkeypatch.setattr(requests, "post", fake_post)
    monkeypatch.setattr(tg_messages, "relay_internal_token", lambda: "relay-secret")

    mgr._handle_telegram_message({
        "data": {
            "chat_id": 123456,
            "from": {"id": 123456},
            "text": "remote reload",
        }
    })

    assert captured["url"] == "https://decisions.tensology.com/api/remote/channel/rotate"
    assert captured["json"] == {"chat_id": 123456, "telegram_user_id": 123456}
    assert captured["headers"]["X-Relay-Internal-Token"] == "relay-secret"
    mgr._webrtc_server.close.assert_called_once_with(None)
    assert len(mgr.sent) == 1
    assert expected_new_hash in mgr.sent[0]
    assert "expired immediately" in mgr.sent[0]

    # Subsequent plain "remote" must return the rotated link, not the revoked one.
    mgr._handle_telegram_message({
        "data": {
            "chat_id": 123456,
            "from": {"id": 123456},
            "text": "remote",
        }
    })
    assert len(mgr.sent) == 2
    assert expected_new_hash in mgr.sent[1]
    assert old_hash not in mgr.sent[1]


def test_remote_reload_failure_does_not_return_old_link(monkeypatch):
    mgr = _DummyRemoteManager(chat_id=123456)
    old_hash = tg_utils.hash_channel_id(123456)

    import requests

    monkeypatch.setattr(
        requests,
        "post",
        lambda *a, **kw: SimpleNamespace(
            status_code=503,
            json=lambda: {"detail": "relay unavailable"},
            text="relay unavailable",
        ),
    )

    mgr._handle_telegram_message({
        "data": {
            "chat_id": 123456,
            "from": {"id": 123456},
            "text": "remote reload",
        }
    })

    assert len(mgr.sent) == 1
    assert "Could not refresh remote control link" in mgr.sent[0]
    assert old_hash not in mgr.sent[0]
