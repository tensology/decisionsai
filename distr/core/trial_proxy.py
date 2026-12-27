"""Tensology hosted instant-trial proxy client for zero-friction onboarding.

Routes first-time installations through ``https://decisions.tensology.com/api/trial``
for a short time- and budget-capped trial (default 5 minutes) backed by server-side
OpenRouter (e.g. DeepSeek) and Fish Audio keys. Raw vendor keys are never shipped
in the desktop client.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import time
from typing import Any
from urllib.parse import urlparse
import uuid

import httpx

from distr.core.paths import user_data_root

DEFAULT_TRIAL_BASE_URL = "https://decisions.tensology.com/api/trial"
TRIAL_TOKEN_PREFIX = "dtr_"
DEFAULT_TRIAL_DURATION_SECONDS = 300
DEFAULT_TRIAL_LLM_MODEL = "deepseek/deepseek-v4.1-flash-1214"
DEFAULT_TRIAL_TTS_PROVIDER = "fishaudio"
DEFAULT_TRIAL_TTS_VOICE = "laura"
DEFAULT_TRIAL_TTS_MODEL = "s2.1-pro-free"
_TRIAL_TIMEOUT_SECONDS = 15.0

TRIAL_EXPIRED_MESSAGE = (
    "Your 5-minute free DecisionsAI trial has ended. "
    "Add your own OpenRouter and Fish Audio API keys in Settings -> LLMs, "
    "or switch to free local Ollama models to continue."
)


class TrialExpiredError(ValueError):
    """Raised when the hosted instant-trial window or budget is exhausted."""


@dataclass(frozen=True)
class TrialSession:
    install_id: str
    token: str
    started_at: float
    expires_at: float
    base_url: str = DEFAULT_TRIAL_BASE_URL
    llm_model: str = DEFAULT_TRIAL_LLM_MODEL
    tts_provider: str = DEFAULT_TRIAL_TTS_PROVIDER
    tts_voice: str = DEFAULT_TRIAL_TTS_VOICE
    tts_model: str = DEFAULT_TRIAL_TTS_MODEL
    stt_enabled: bool = True

    def remaining_seconds(self, *, now: float | None = None) -> int:
        current = time.time() if now is None else float(now)
        return max(0, int(round(self.expires_at - current)))

    def is_expired(self, *, now: float | None = None) -> bool:
        current = time.time() if now is None else float(now)
        return current >= self.expires_at

    @property
    def llm_base_url(self) -> str:
        return f"{self.base_url.rstrip('/')}/v1"

    @property
    def tts_base_url(self) -> str:
        return f"{self.base_url.rstrip('/')}/fish"

    @property
    def tts_live_ws_url(self) -> str:
        parsed = urlparse(self.tts_base_url)
        ws_scheme = "wss" if parsed.scheme == "https" else "ws"
        path = parsed.path.rstrip("/")
        return f"{ws_scheme}://{parsed.netloc}{path}/v1/tts/live"

    @property
    def stt_base_url(self) -> str:
        return f"{self.base_url.rstrip('/')}/v1"

    def to_status_dict(self, *, now: float | None = None) -> dict[str, Any]:
        remaining = self.remaining_seconds(now=now)
        return {
            "active": remaining > 0,
            "expired": remaining <= 0,
            "remaining_seconds": remaining,
            "expires_at": self.expires_at,
            "llm_model": self.llm_model,
            "tts_provider": self.tts_provider,
            "tts_voice": self.tts_voice,
            "tts_model": self.tts_model,
            "stt_enabled": self.stt_enabled,
            "base_url": self.base_url,
        }


def trial_base_url(override: str | None = None) -> str:
    raw = (override or os.environ.get("DECISIONS_TRIAL_BASE_URL") or DEFAULT_TRIAL_BASE_URL).strip()
    parsed = urlparse(raw)
    if parsed.scheme not in ("https", "http") or not parsed.netloc:
        raise ValueError(f"Invalid trial base URL: {raw!r}")
    # Enforce HTTPS for non-loopback hosts.
    if parsed.scheme != "https" and parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError("Trial base URL must use HTTPS for remote hosts")
    return raw.rstrip("/")


def is_trial_token(api_key: str | None) -> bool:
    return (api_key or "").strip().startswith(TRIAL_TOKEN_PREFIX)


def trial_state_path(state_path: Path | None = None) -> Path:
    if state_path is not None:
        return Path(state_path)
    return user_data_root() / "trial_state.json"


def _load_raw_state(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_raw_state(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_suffix(".pending")
    pending.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    try:
        os.chmod(pending, 0o600)
    except OSError:
        pass
    os.replace(pending, path)


def get_or_create_install_id(state_path: Path | None = None) -> str:
    path = trial_state_path(state_path)
    data = _load_raw_state(path)
    existing = str(data.get("install_id") or "").strip()
    if existing:
        return existing
    new_id = uuid.uuid4().hex
    data["install_id"] = new_id
    _write_raw_state(path, data)
    return new_id


def load_trial_session(state_path: Path | None = None) -> TrialSession | None:
    path = trial_state_path(state_path)
    data = _load_raw_state(path)
    token = str(data.get("token") or "").strip()
    install_id = str(data.get("install_id") or "").strip()
    if not token or not install_id:
        return None
    try:
        started_at = float(data["started_at"])
        expires_at = float(data["expires_at"])
    except (KeyError, TypeError, ValueError):
        return None
    return TrialSession(
        install_id=install_id,
        token=token,
        started_at=started_at,
        expires_at=expires_at,
        base_url=str(data.get("base_url") or DEFAULT_TRIAL_BASE_URL).rstrip("/"),
        llm_model=str(data.get("llm_model") or DEFAULT_TRIAL_LLM_MODEL),
        tts_provider=str(data.get("tts_provider") or DEFAULT_TRIAL_TTS_PROVIDER),
        tts_voice=str(data.get("tts_voice") or DEFAULT_TRIAL_TTS_VOICE),
        tts_model=str(data.get("tts_model") or DEFAULT_TRIAL_TTS_MODEL),
        stt_enabled=bool(data.get("stt_enabled", True)),
    )


def save_trial_session(session: TrialSession, state_path: Path | None = None) -> None:
    path = trial_state_path(state_path)
    _write_raw_state(path, asdict(session))


def start_or_resume_trial(
    *,
    base_url: str | None = None,
    state_path: Path | None = None,
    client_version: str = "",
    language: str = "",
    http_client: httpx.Client | None = None,
    now: float | None = None,
) -> TrialSession:
    """Return an active trial session, or request a fresh one from Tensology."""
    current = time.time() if now is None else float(now)
    existing = load_trial_session(state_path)
    if existing is not None:
        if not existing.is_expired(now=current):
            return existing
        raise TrialExpiredError(TRIAL_EXPIRED_MESSAGE)

    resolved_base = trial_base_url(base_url)
    install_id = get_or_create_install_id(state_path)
    body = {"install_id": install_id}
    if client_version:
        body["client_version"] = client_version
    if language:
        body["lang"] = language.strip().lower()

    owns_client = http_client is None
    client = http_client or httpx.Client(timeout=_TRIAL_TIMEOUT_SECONDS)
    try:
        resp = client.post(f"{resolved_base}/start", json=body)
    finally:
        if owns_client:
            client.close()

    if resp.status_code in (402, 403, 429):
        raise TrialExpiredError(TRIAL_EXPIRED_MESSAGE)
    if not resp.is_success:
        detail = (resp.text or "").strip()[:200]
        raise ValueError(f"Could not start Tensology trial (HTTP {resp.status_code}): {detail}")

    payload = resp.json() if resp.content else {}
    if not isinstance(payload, dict):
        raise ValueError("Invalid Tensology trial response")
    token = str(payload.get("token") or "").strip()
    if not is_trial_token(token):
        raise ValueError("Tensology trial response did not include a valid trial token")

    duration = float(payload.get("duration_seconds") or DEFAULT_TRIAL_DURATION_SECONDS)
    expires_at = float(payload.get("expires_at") or (current + duration))
    session = TrialSession(
        install_id=install_id,
        token=token,
        started_at=current,
        expires_at=expires_at,
        base_url=resolved_base,
        llm_model=str(payload.get("llm_model") or DEFAULT_TRIAL_LLM_MODEL),
        tts_provider=str(payload.get("tts_provider") or DEFAULT_TRIAL_TTS_PROVIDER),
        tts_voice=str(payload.get("tts_voice") or DEFAULT_TRIAL_TTS_VOICE),
        tts_model=str(payload.get("tts_model") or DEFAULT_TRIAL_TTS_MODEL),
        stt_enabled=bool(payload.get("stt_enabled", True)),
    )
    save_trial_session(session, state_path)
    return session


def _active_trial_for_token(
    api_key: str,
    *,
    state_path: Path | None = None,
    now: float | None = None,
) -> TrialSession | None:
    if not is_trial_token(api_key):
        return None
    session = load_trial_session(state_path)
    if session is not None and session.token == api_key.strip():
        if session.is_expired(now=now):
            raise TrialExpiredError(TRIAL_EXPIRED_MESSAGE)
        return session
    return None


def clear_trial_session(state_path: Path | None = None) -> None:
    """Clear the active trial token once a user configures their own provider keys."""
    path = trial_state_path(state_path)
    data = _load_raw_state(path)
    if not data:
        return
    keep = {"install_id": data["install_id"]} if data.get("install_id") else {}
    if keep:
        _write_raw_state(path, keep)
    else:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def resolve_stt_endpoint(
    api_key: str,
    *,
    default_base_url: str = "https://api.openai.com/v1",
    state_path: Path | None = None,
    now: float | None = None,
) -> tuple[str, str]:
    """Return ``(base_url, api_key)`` routing trial tokens to the Tensology STT proxy."""
    key = (api_key or "").strip()
    if is_trial_token(key):
        session = _active_trial_for_token(key, state_path=state_path, now=now)
        if session is not None:
            return session.stt_base_url, key
        return f"{trial_base_url()}/v1", key
    return default_base_url, key


def resolve_openrouter_endpoint(
    api_key: str,
    *,
    default_base_url: str = "https://openrouter.ai/api/v1",
    state_path: Path | None = None,
    now: float | None = None,
) -> tuple[str, str]:
    """Return ``(base_url, api_key)`` routing trial tokens to the Tensology proxy."""
    key = (api_key or "").strip()
    if is_trial_token(key):
        session = _active_trial_for_token(key, state_path=state_path, now=now)
        if session is not None:
            return session.llm_base_url, key
        return f"{trial_base_url()}/v1", key
    return default_base_url, key


def resolve_fishaudio_endpoints(
    api_key: str,
    *,
    default_http_url: str = "https://api.fish.audio",
    default_ws_url: str = "wss://api.fish.audio/v1/tts/live",
    state_path: Path | None = None,
    now: float | None = None,
) -> tuple[str, str, str]:
    """Return ``(http_base_url, ws_live_url, api_key)`` routing trial tokens to Tensology."""
    key = (api_key or "").strip()
    if is_trial_token(key):
        session = _active_trial_for_token(key, state_path=state_path, now=now)
        if session is not None:
            return session.tts_base_url, session.tts_live_ws_url, key
        base = f"{trial_base_url()}/fish"
        parsed = urlparse(base)
        ws_scheme = "wss" if parsed.scheme == "https" else "ws"
        return base, f"{ws_scheme}://{parsed.netloc}{parsed.path.rstrip('/')}/v1/tts/live", key
    return default_http_url, default_ws_url, key
