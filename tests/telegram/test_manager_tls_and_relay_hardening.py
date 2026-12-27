"""Tests for Phase 1 TLS verification, Ed25519 relay auth, and sequenced event replay."""

from __future__ import annotations

import base64
import types

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from distr.core.integrations import relay_auth
from distr.core.integrations.telegram import remote_chat_events


class _FakeSslError:
    def __init__(self, msg: str):
        self._msg = msg

    def errorString(self) -> str:
        return self._msg


class _FakeSocket:
    def __init__(self):
        self.ignored = False

    def ignoreSslErrors(self):
        self.ignored = True


def test_on_ssl_errors_fails_closed_by_default(monkeypatch):
    from distr.core.integrations.telegram.manager import TelegramWebSocketManager

    monkeypatch.delenv("DECISIONSAI_ALLOW_INSECURE_WS", raising=False)
    fake = types.SimpleNamespace(socket=_FakeSocket())

    TelegramWebSocketManager._on_ssl_errors(fake, [_FakeSslError("certificate verify failed")])
    assert fake.socket.ignored is False


def test_on_ssl_errors_only_ignores_with_explicit_dev_env(monkeypatch):
    from distr.core.integrations.telegram.manager import TelegramWebSocketManager

    monkeypatch.setenv("DECISIONSAI_ALLOW_INSECURE_WS", "1")
    fake = types.SimpleNamespace(socket=_FakeSocket())

    TelegramWebSocketManager._on_ssl_errors(fake, [_FakeSslError("self signed cert")])
    assert fake.socket.ignored is True


def test_device_identity_signature_headers_valid_ed25519(monkeypatch):
    priv = Ed25519PrivateKey.generate()
    from cryptography.hazmat.primitives import serialization

    raw_priv = priv.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    )
    fake_ident = {
        "device_id": "dev-test-123",
        "private_key": base64.b64encode(raw_priv).decode("ascii"),
    }
    monkeypatch.setattr(
        "distr.core.integrations.whatsapp.relay_client.load_or_create_device_identity",
        lambda: fake_ident,
    )

    payload = b'{"app_user_id":"paul"}'
    headers = relay_auth.device_identity_signature_headers(payload, timestamp=1700000000)

    assert headers["X-Device-Id"] == "dev-test-123"
    assert headers["X-Device-Timestamp"] == "1700000000"
    sig = base64.b64decode(headers["X-Device-Signature"])
    priv.public_key().verify(sig, b"1700000000." + payload)


def test_remote_chat_events_seq_replay_and_p2p_preference(monkeypatch):
    ws_sent = []
    p2p_sent = []

    class _FakeDataPeer:
        def __init__(self, is_open: bool):
            self._open = is_open

        def is_events_open(self) -> bool:
            return self._open

        def send_event(self, payload: dict) -> bool:
            if not self._open:
                return False
            p2p_sent.append(payload)
            return True

    class _FakeManager:
        def __init__(self, peer):
            self._webrtc_data_peer_instance = peer

        def _send_websocket_message(self, message: dict) -> bool:
            ws_sent.append(message)
            return True

    start_seq = remote_chat_events.latest_event_seq()

    # 1. When P2P DataChannel is open, events go over P2P and NOT WebSocket.
    mgr_p2p = _FakeManager(_FakeDataPeer(is_open=True))
    monkeypatch.setattr(remote_chat_events, "_manager", lambda: mgr_p2p)
    assert remote_chat_events._send({"type": "remote_app_event", "data": {"topic": "settings"}}) is True
    assert len(p2p_sent) == 1
    assert len(ws_sent) == 0
    assert p2p_sent[0]["seq"] == start_seq + 1

    # 2. When P2P DataChannel is closed, events fall back silently to WebSocket.
    mgr_ws = _FakeManager(_FakeDataPeer(is_open=False))
    monkeypatch.setattr(remote_chat_events, "_manager", lambda: mgr_ws)
    assert remote_chat_events._send({"type": "remote_app_event", "data": {"topic": "approvals"}}) is True
    assert len(ws_sent) == 1
    assert ws_sent[0]["seq"] == start_seq + 2

    # 3. Replay returns only events newer than since_seq in emission order.
    replayed = remote_chat_events.replay_events_since(start_seq)
    assert [e["seq"] for e in replayed] == [start_seq + 1, start_seq + 2]
    assert [e["seq"] for e in remote_chat_events.replay_events_since(start_seq + 1)] == [start_seq + 2]
