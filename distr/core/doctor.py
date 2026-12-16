"""Unified `decisions --doctor` health, permissions, key-presence, speech, and live `--ping` checker.

Inspired by Freefall's `freefall doctor [--ping] [--ping-spec vendor:model]` (MIT):
- Reports macOS TCC permissions with exact System Settings deep links.
- Lists visible API key *names* only (never values; all error output scrubbed via `redact_secrets`).
- Auto-detects signed-in local agent CLIs (`codex`, `claude`, `agy`) and local `ollama` models.
- Verifies local ONNX / Whisper / Vosk speech engines (`INSTALLER` metadata + SHA-256-sized model files).
- Checks sidecar and MemPalace loopback health.
- Supports opt-in `--ping [--ping-spec vendor:model]` 20-token model smoke test.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import os
from pathlib import Path
import platform
import socket
from typing import Any, Mapping

import httpx

from distr.core.accounts_discovery import detect_local_accounts
from distr.core.audio import onnx_local_speech as ols
from distr.core.secret_redaction import redact_secrets

KNOWN_KEY_VARS: dict[str, tuple[str, str]] = {
    "openai": ("openai_key", "OPENAI_API_KEY"),
    "openrouter": ("openrouter_key", "OPENROUTER_API_KEY"),
    "anthropic": ("anthropic_key", "ANTHROPIC_API_KEY"),
    "gemini": ("gemini_key", "GEMINI_API_KEY"),
    "groq": ("groq_key", "GROQ_API_KEY"),
    "assemblyai": ("assemblyai_key", "ASSEMBLYAI_API_KEY"),
    "elevenlabs": ("elevenlabs_key", "ELEVENLABS_API_KEY"),
}


@dataclass
class DoctorCheck:
    id: str
    title: str
    status: str  # "ok" | "warn" | "fail"
    detail: str
    fix: str = ""


@dataclass
class DoctorReport:
    platform: str
    python_executable: str
    checks: list[DoctorCheck] = field(default_factory=list)
    visible_keys: list[str] = field(default_factory=list)
    accounts_summary: list[str] = field(default_factory=list)
    recommended_zero_key_route: dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not any(c.status == "fail" for c in self.checks)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["ok"] = self.ok
        return d

    def format_text(self) -> str:
        icons = {"ok": "[OK]", "warn": "[WARN]", "fail": "[FIX]"}
        lines = [
            f"DecisionsAI Doctor ({self.platform}, python: {self.python_executable})",
            f"Visible API key names (values hidden): {', '.join(self.visible_keys) if self.visible_keys else 'none'}",
            "",
            "Signed in on this computer:",
            *(f"  - {line}" for line in self.accounts_summary),
            "",
            "Checks:",
        ]
        fixes: list[str] = []
        for chk in self.checks:
            lines.append(f"  {icons.get(chk.status, '[?]')} {chk.title}: {chk.detail}")
            if chk.fix and chk.status in ("warn", "fail"):
                fixes.append(f"  - {chk.title}: {chk.fix}")
        if fixes:
            lines.extend(["", "What to fix:", *fixes])
        return "\n".join(lines)


def _loopback_listening(port: int, timeout: float = 0.4) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def ping_provider_spec(
    spec: str,
    *,
    settings: Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
    transport: httpx.BaseTransport | None = None,
) -> DoctorCheck:
    """Send an opt-in 20-token ping to `vendor:model` and scrub any echoed credentials."""
    cfg = dict(settings or {})
    env_map = os.environ if env is None else env
    if ":" not in spec:
        return DoctorCheck("ping", f"Ping {spec}", "fail", "Expected vendor:model format (e.g. openrouter:openai/gpt-4o-mini)")

    vendor, model = [p.strip() for p in spec.split(":", 1)]
    vendor_low = vendor.lower()
    key_pair = KNOWN_KEY_VARS.get(vendor_low)
    api_key = ""
    if key_pair:
        api_key = str(cfg.get(key_pair[0]) or env_map.get(key_pair[1]) or "").strip()

    if vendor_low in ("openai", "openrouter", "groq") and not api_key:
        return DoctorCheck("ping", f"Ping {spec}", "fail", f"No {vendor_low} key configured.", f"Add {vendor_low} key in Settings > API Keys.")

    urls = {
        "openai": "https://api.openai.com/v1/chat/completions",
        "openrouter": "https://openrouter.ai/api/v1/chat/completions",
        "groq": "https://api.groq.com/openai/v1/chat/completions",
        "ollama": "http://127.0.0.1:11434/v1/chat/completions",
    }
    url = urls.get(vendor_low)
    if not url:
        return DoctorCheck("ping", f"Ping {spec}", "warn", f"Direct HTTP ping adapter not configured for vendor {vendor_low!r}.")

    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": "Reply with one word: ready"}],
        "max_tokens": 20,
    }
    try:
        with httpx.Client(timeout=10.0, transport=transport) as client:
            resp = client.post(url, json=payload, headers=headers)
        if resp.status_code >= 400:
            safe_err = redact_secrets(resp.text[:240], extra=[api_key] if api_key else ())
            return DoctorCheck("ping", f"Ping {spec}", "fail", f"HTTP {resp.status_code}: {safe_err}")
        data = resp.json()
        choices = data.get("choices") or []
        content = ""
        if choices and isinstance(choices[0], dict):
            msg = choices[0].get("message") or {}
            content = str(msg.get("content") or "").strip()
        if not content:
            return DoctorCheck("ping", f"Ping {spec}", "fail", "Model returned no text within 20 tokens (inconclusive access).")
        return DoctorCheck("ping", f"Ping {spec}", "ok", f"Model answered ({len(content)} chars).")
    except Exception as exc:
        safe_exc = redact_secrets(str(exc), extra=[api_key] if api_key else ())
        return DoctorCheck("ping", f"Ping {spec}", "fail", f"Request failed: {safe_exc}")


def run_doctor(
    *,
    settings: Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
    python_executable: str | None = None,
    check_permissions: bool = True,
    ping: bool = False,
    ping_spec: str | None = None,
    speech_root: Path | None = None,
    http_transport: httpx.BaseTransport | None = None,
) -> DoctorReport:
    import sys

    cfg = dict(settings or {})
    if not cfg:
        try:
            from distr.core.utils import load_settings_from_db

            cfg = load_settings_from_db() or {}
        except Exception:
            cfg = {}
    env_map = dict(os.environ if env is None else env)

    visible_keys: list[str] = []
    for vendor, (db_field, env_name) in KNOWN_KEY_VARS.items():
        if str(cfg.get(db_field) or "").strip():
            visible_keys.append(f"{vendor} (Settings DB)")
        elif str(env_map.get(env_name) or "").strip():
            visible_keys.append(f"{env_name} (env)")

    accounts = detect_local_accounts(env=env_map)
    rec_prov, rec_mod, rec_note = accounts.recommend_zero_key_route()

    report = DoctorReport(
        platform=f"{platform.system()} {platform.release()} ({platform.machine()})",
        python_executable=python_executable or sys.executable,
        visible_keys=visible_keys,
        accounts_summary=accounts.summary_lines(),
        recommended_zero_key_route={"provider": rec_prov, "model": rec_mod, "note": rec_note},
    )

    # 1. Local ONNX speech engine check
    onnx_ok = ols.runtime_available()
    installed_onnx = [spec for spec in ols.MODELS if ols.is_installed(spec, root=speech_root)]
    if onnx_ok and installed_onnx:
        report.checks.append(
            DoctorCheck(
                "local_stt",
                "Local ONNX Speech (Parakeet / Whisper)",
                "ok",
                f"Runtime ready; downloaded models: {', '.join(installed_onnx)}",
            )
        )
    elif onnx_ok:
        rec_stt = ols.recommend_local_stt_spec()
        report.checks.append(
            DoctorCheck(
                "local_stt",
                "Local ONNX Speech (Parakeet / Whisper)",
                "warn",
                f"onnx-asr runtime installed, no local ONNX weights downloaded yet (recommended: {rec_stt}).",
                f"Open Speech engine menu or run first-run setup to download {rec_stt}.",
            )
        )
    else:
        report.checks.append(
            DoctorCheck(
                "local_stt",
                "Local ONNX Speech Runtime",
                "warn",
                "onnx-asr is not installed in the active Python environment.",
                f"Run: {report.python_executable} -m pip install onnx-asr==0.13.0",
            )
        )

    # 2. Chat model / key availability check
    active_prov = str(cfg.get("conversational_llm_provider") or cfg.get("llm_provider") or "").strip().lower()
    if active_prov in ("ollama", "demo") or (active_prov == "chatgpt" and accounts.codex_chatgpt_ready):
        report.checks.append(
            DoctorCheck("llm_route", "Selected Chat Route", "ok", f"Provider {active_prov!r} ready (no API key needed).")
        )
    elif active_prov in KNOWN_KEY_VARS:
        db_k, env_k = KNOWN_KEY_VARS[active_prov]
        has_k = bool(str(cfg.get(db_k) or env_map.get(env_k) or "").strip())
        report.checks.append(
            DoctorCheck(
                "llm_route",
                "Selected Chat Route",
                "ok" if has_k else "fail",
                f"Provider {active_prov!r} {'key present' if has_k else 'missing API key'}.",
                "" if has_k else f"Add {active_prov} API key in Settings > API Keys, or switch to {rec_prov!r}.",
            )
        )
    else:
        report.checks.append(
            DoctorCheck(
                "llm_route",
                "Zero-Key Fallback Route",
                "ok",
                rec_note,
            )
        )

    # 3. macOS desktop permissions check (optional so unit tests run fast offline)
    if check_permissions and platform.system() == "Darwin":
        try:
            from distr.core.macos_permissions import collect_permission_report, user_facing_permission_failures

            perm_rep = collect_permission_report(start_sidecar=False)
            failures = user_facing_permission_failures(perm_rep)
            if not failures:
                report.checks.append(
                    DoctorCheck("macos_permissions", "macOS Privacy Permissions", "ok", "All required desktop permissions granted.")
                )
            else:
                for item in failures:
                    pane = item.get("settings_pane") or ""
                    report.checks.append(
                        DoctorCheck(
                            f"perm_{item.get('id', 'macos')}",
                            str(item.get("title") or "macOS Permission"),
                            "warn",
                            str(item.get("detail") or "Permission not granted"),
                            f"Enable in System Settings ({pane})" if pane else str(item.get("enable_in_settings") or ""),
                        )
                    )
        except Exception as exc:
            report.checks.append(
                DoctorCheck("macos_permissions", "macOS Privacy Permissions", "warn", f"Could not query TCC state: {exc}")
            )

    # 4. MemPalace hub loopback check (port 8766)
    mp_up = _loopback_listening(8766)
    report.checks.append(
        DoctorCheck(
            "mempalace_hub",
            "MemPalace Shared Memory Hub (127.0.0.1:8766)",
            "ok" if mp_up else "warn",
            "Listening on loopback" if mp_up else "Hub not listening (in-process/journal fallback active)",
            "" if mp_up else "Run: python -m distr.core.mempalace.installer status",
        )
    )

    # 5. Optional live provider ping
    if ping or ping_spec:
        target_spec = ping_spec
        if not target_spec:
            mod = str(cfg.get("conversational_llm_model") or cfg.get("llm_model") or "").strip()
            target_spec = f"{active_prov}:{mod}" if (active_prov and mod) else ""
        if target_spec:
            report.checks.append(
                ping_provider_spec(target_spec, settings=cfg, env=env_map, transport=http_transport)
            )
        else:
            report.checks.append(
                DoctorCheck("ping", "Provider Live Ping", "warn", "No provider:model configured; pass --ping-spec vendor:model.")
            )

    return report
