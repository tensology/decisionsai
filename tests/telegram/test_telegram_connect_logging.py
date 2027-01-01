"""Tests for friendly Telegram offline logging helpers."""

from __future__ import annotations

import socket

import pytest

from distr.core.integrations.telegram.manager import (
    friendly_telegram_connect_error,
    friendly_telegram_immediate_close_reason,
    friendly_telegram_socket_error,
    redact_telegram_log_secrets,
    relay_endpoint_label,
)


def test_relay_endpoint_label_strips_scheme():
    assert relay_endpoint_label("wss://decisions.tensology.com/ws/telegram") == "decisions.tensology.com"


def test_redact_telegram_log_secrets_removes_query_token_and_bare_jwt():
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJwcm9vZiJ9.signature"
    value = f"CONNECTING: wss://relay/ws?token={jwt}\nTOKEN: {jwt}\n"
    redacted = redact_telegram_log_secrets(value)
    assert jwt not in redacted
    assert "token=[REDACTED]" in redacted
    assert "TOKEN: [REDACTED_JWT]" in redacted


@pytest.mark.parametrize(
    "message,expected_fragment",
    [
        ("Failed to resolve 'decisions.tensology.com'", "check internet or DNS"),
        ("[Errno 8] nodename nor servname provided, or not known", "check internet or DNS"),
        ("Can't assign requested address", "network unavailable"),
        ("Connection reset by peer", "closed the connection"),
        ("HTTPSConnectionPool(host='x'): Read timed out.", "timed out"),
    ],
)
def test_friendly_telegram_connect_error(message, expected_fragment):
    reason = friendly_telegram_connect_error(
        ConnectionError(message),
        endpoint="decisions.tensology.com",
    )
    assert expected_fragment in reason


@pytest.mark.parametrize(
    "err_str,expected_fragment",
    [
        ("Host not found", "check internet or DNS"),
        ("Can't assign requested address", "check internet or DNS"),
        ("The remote host closed the connection", "dropped the connection"),
        ("The TLS/SSL connection has been closed", "secure connection"),
    ],
)
def test_friendly_telegram_socket_error(err_str, expected_fragment):
    reason = friendly_telegram_socket_error(
        err_str,
        endpoint="decisions.tensology.com",
    )
    assert expected_fragment in reason


def test_friendly_telegram_immediate_close_reason():
    reason = friendly_telegram_immediate_close_reason(endpoint="decisions.tensology.com")
    assert "accepted the session token" in reason
    assert "stale" in reason or "unhealthy" in reason

def test_telegram_delivery_logs_and_receipts_hide_bot_credentials(tmp_path, caplog, monkeypatch):
    import json
    import logging
    from types import SimpleNamespace
    from unittest.mock import Mock
    from urllib.parse import quote

    from distr.core.incoming import telegram_updates
    from distr.core.integrations.telegram.manager import TelegramWebSocketManager
    from distr.core.secret_redaction import redact_secrets

    token = "123456789:" + "aB-_9" * 7
    path = f"https://api.telegram.org/file/bot{token}/documents/file.pdf"
    message = f"failed {path} {quote(path, safe='')} /bot{token}/sendMessage {token}"
    client = SimpleNamespace(_mark_socket_heartbeat_seen=Mock(), _detailed_log_file=tmp_path / "detail.log")
    receipt = Mock()
    monkeypatch.setattr(telegram_updates, "accept_relay_receipt", receipt)
    with caplog.at_level(logging.INFO):
        TelegramWebSocketManager._on_message(client, json.dumps({
            "type": "error", "message": message, "client_message_id": "proposal-update:1:job:0",
        }))
        TelegramWebSocketManager._on_message(client, json.dumps({"type": "message_sent", "extra": message}))
        TelegramWebSocketManager._log_detailed(client, message)
    receipt.assert_called_once()
    assert "delivery error" in caplog.text and "confirmed message sent" in caplog.text
    for text in (receipt.call_args.kwargs["error"], caplog.text, client._detailed_log_file.read_text(),
                 redact_secrets(message)):
        assert "api.telegram.org" not in text
        assert token.split(":")[1] not in text
