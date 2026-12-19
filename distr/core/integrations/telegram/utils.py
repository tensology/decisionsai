"""Shared utilities for the Telegram integration package."""

import hashlib
import hmac
import os
from datetime import datetime, timezone
from pathlib import Path


def env_file_value(name: str) -> str:
    """Read a single DecisionsAI .env value without requiring shell export."""
    from distr.core.integrations.relay_auth import _project_env_path, ensure_relay_env_loaded

    ensure_relay_env_loaded()
    env_path = _project_env_path()
    try:
        for line in env_path.read_text(encoding="utf-8").splitlines():
            raw = line.strip()
            if not raw or raw.startswith("#") or "=" not in raw:
                continue
            key, value = raw.split("=", 1)
            if key.strip() == name:
                return value.strip().strip("'\"")
    except OSError:
        return ""
    return ""


def relay_internal_token() -> str:
    """Relay auth token from process env, then project .env."""
    from distr.core.integrations.relay_auth import ensure_relay_env_loaded

    ensure_relay_env_loaded()
    return (os.getenv("RELAY_INTERNAL_TOKEN") or env_file_value("RELAY_INTERNAL_TOKEN") or "").strip()


def remote_channel_secret() -> str:
    return (
        os.getenv("DECISIONSAI_REMOTE_CHANNEL_SECRET")
        or env_file_value("DECISIONSAI_REMOTE_CHANNEL_SECRET")
        or os.getenv("RELAY_INTERNAL_TOKEN")
        or env_file_value("RELAY_INTERNAL_TOKEN")
        or os.getenv("DECISIONSAI_HMAC_SECRET")
        or env_file_value("DECISIONSAI_HMAC_SECRET")
        or ""
    ).strip()


_remote_channel_nonces: dict[str, str] = {}


def set_remote_channel_nonce(raw_channel_id, nonce: str | None) -> None:
    """Store the active per-channel rotation nonce synced from the relay."""
    if raw_channel_id is None or str(raw_channel_id).strip() == "":
        return
    key = str(raw_channel_id).strip()
    clean = str(nonce or "").strip()
    if clean:
        _remote_channel_nonces[key] = clean
    else:
        _remote_channel_nonces.pop(key, None)


def get_remote_channel_nonce(raw_channel_id) -> str:
    """Return the active rotation nonce for a raw channel/chat ID, or ''."""
    if raw_channel_id is None or str(raw_channel_id).strip() == "":
        return ""
    return _remote_channel_nonces.get(str(raw_channel_id).strip(), "")


def hash_channel_id(raw_channel_id, nonce: str | None = None) -> str:
    """Derive a daily-rotating keyed channel ID from a raw channel/chat ID.

    Identical logic lives in the relay. The key prevents channel guessing,
    while the UTC date keeps captured channel IDs short-lived. When a
    per-user rotation nonce is active (via ``remote reload``), it is mixed in
    so the previous link expires immediately.
    """
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    secret = remote_channel_secret()
    if not secret:
        # Local development fallback only; production should configure a shared secret.
        secret = "decisionsai-local-remote-channel"
    effective_nonce = get_remote_channel_nonce(raw_channel_id) if nonce is None else str(nonce or "").strip()
    message = f"{raw_channel_id}:{today}:{effective_nonce}" if effective_nonce else f"{raw_channel_id}:{today}"
    return hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()
