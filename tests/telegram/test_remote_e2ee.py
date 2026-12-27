"""Tests for Phase 2 silent ECDH P-256 E2EE on the Remote WebSocket fallback."""

from __future__ import annotations

import base64

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from distr.core.integrations.telegram import remote_chat_events
from distr.core.integrations.telegram.remote_e2ee import (
    HKDF_INFO,
    HKDF_SALT,
    RemoteE2EESession,
)


def _client_handshake(session: RemoteE2EESession):
    client_priv = ec.generate_private_key(ec.SECP256R1())
    client_pub_raw = client_priv.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    reply = session.handle_hello(base64.b64encode(client_pub_raw).decode("ascii"))
    desktop_pub_raw = base64.b64decode(reply["desktop_pub_b64"])
    desktop_pub = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), desktop_pub_raw)
    shared = client_priv.exchange(ec.ECDH(), desktop_pub)
    key = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=HKDF_SALT,
        info=HKDF_INFO,
    ).derive(shared)
    return reply["sid"], AESGCM(key)


def test_remote_e2ee_session_roundtrip_and_tamper_rejection():
    session = RemoteE2EESession()
    assert session.is_ready() is False

    sid, client_aes = _client_handshake(session)
    assert session.is_ready() is True
    assert session.session_id() == sid

    payload = {"type": "chat_event", "seq": 99, "data": {"token": "top-secret"}}
    env = session.encrypt(payload)
    assert env["type"] == "e2ee_envelope"
    assert env["sid"] == sid
    assert "top-secret" not in env["ct"]

    # Client decrypts desktop envelope.
    plain = client_aes.decrypt(base64.b64decode(env["iv"]), base64.b64decode(env["ct"]), None)
    assert b"top-secret" in plain

    # Desktop decrypts envelope and rejects wrong sid / tampered ct.
    assert session.decrypt(env) == payload
    assert session.decrypt({**env, "sid": "wrong"}) is None
    assert session.decrypt({**env, "ct": env["ct"][:-4] + "AAAA"}) is None


def test_remote_chat_events_encrypts_ws_fallback_when_e2ee_ready(monkeypatch):
    session = RemoteE2EESession()
    _client_handshake(session)

    ws_sent = []

    class _FakeManager:
        _webrtc_data_peer_instance = None
        _remote_e2ee_session_instance = session

        def _send_websocket_message(self, message: dict) -> bool:
            ws_sent.append(message)
            return True

    monkeypatch.setattr(remote_chat_events, "_manager", lambda: _FakeManager())
    assert remote_chat_events._send({"type": "remote_app_event", "data": {"topic": "approvals"}}) is True
    assert len(ws_sent) == 1
    assert ws_sent[0]["type"] == "e2ee_envelope"
    decrypted = session.decrypt(ws_sent[0])
    assert decrypted["type"] == "remote_app_event"
    assert decrypted["data"]["topic"] == "approvals"
