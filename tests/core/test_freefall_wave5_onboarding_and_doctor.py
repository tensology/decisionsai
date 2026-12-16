"""Wave 5 verification: zero-key local account discovery, locked-down Codex bridge, resumable onboarding & disclosure state, `--doctor`, and `--studio-*` PyQt dialogs."""

from __future__ import annotations

from io import StringIO
import json
import os
from pathlib import Path
import runpy
import stat

import httpx
import pytest

from distr.core.accounts_discovery import (
    MISSING,
    SIGNED_IN,
    LocalAccountsReport,
    detect_local_accounts,
    trimmed_child_env,
    trusted_executable,
)
from distr.core.doctor import ping_provider_spec, run_doctor
from distr.core.onboarding_state import (
    OnboardingState,
    format_disclosure_summary,
    load_onboarding_state,
    save_onboarding_state,
)
from distr.core.providers.chatgpt_codex import (
    CodexBridgeError,
    CodexSubscriptionBridge,
    DemoOfflineAssistant,
)


def test_accounts_discovery_rejects_untrusted_binaries_strips_secrets_and_recommends_zero_key_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # Relative path is always rejected
    assert trusted_executable("codex") is None

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(mode=0o755)
    codex_script = bin_dir / "codex"
    codex_script.write_text('#!/bin/sh\necho "Logged in with ChatGPT Plus (user@example.com)"\nexit 0\n', encoding="utf-8")
    codex_script.chmod(0o755)
    assert trusted_executable(codex_script) == str(codex_script.resolve())

    # World-writable executable is rejected fail-closed
    bad_bin = bin_dir / "bad_cli"
    bad_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    bad_bin.chmod(0o777)
    if hasattr(os, "getuid"):
        assert trusted_executable(bad_bin) is None

    # Child env strips API keys/secrets
    clean_env = trimmed_child_env({"HOME": str(tmp_path), "PATH": str(bin_dir), "OPENAI_API_KEY": "sk-secret-do-not-leak"})
    assert "OPENAI_API_KEY" not in clean_env

    rep = detect_local_accounts(env={"PATH": str(bin_dir), "HOME": str(tmp_path)}, home=tmp_path, include_ollama=False)
    assert rep.cli_statuses["codex"] == SIGNED_IN
    # Raw email from codex stdout is never retained in summary lines
    assert all("user@example.com" not in line for line in rep.summary_lines())
    prov, mod, _note = rep.recommend_zero_key_route()
    assert (prov, mod) == ("chatgpt", "codex-default")

    # Fallback cascade: Ollama when codex missing, Demo when neither exists
    ollama_rep = LocalAccountsReport(cli_statuses={"codex": MISSING}, ollama_models=["ornith:9b"])
    assert ollama_rep.recommend_zero_key_route()[:2] == ("ollama", "ornith:9b")
    demo_rep = LocalAccountsReport(cli_statuses={"codex": MISSING}, ollama_models=[])
    assert demo_rep.recommend_zero_key_route()[:2] == ("demo", "offline-practice")


def test_codex_subscription_bridge_locks_flags_and_fails_closed_on_forbidden_tool_events(tmp_path: Path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(mode=0o755)
    fake_codex = bin_dir / "codex"
    fake_codex.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_codex.chmod(0o755)

    bridge = CodexSubscriptionBridge(model="gpt-5-codex", codex_bin=str(fake_codex))
    argv = bridge.build_locked_argv(str(fake_codex), "scroll down")
    assert "--sandbox" in argv and "read-only" in argv
    assert "--ephemeral" in argv
    assert "--disable" in argv and "shell_tool" in argv

    good_jsonl = "\n".join(
        [
            json.dumps({"type": "item.completed", "item": {"type": "reasoning", "text": "thinking"}}),
            json.dumps({"type": "item.completed", "item": {"type": "agentMessage", "text": 'scroll 720 450 0 360\ndone "ok"'}}),
        ]
    )
    out = bridge.complete("scroll down", runner=lambda _a, _e, _cwd: (0, good_jsonl))
    assert 'scroll 720 450 0 360' in out

    # Forbidden shell/tool execution event must fail closed immediately
    evil_jsonl = json.dumps({"type": "item.started", "item": {"type": "commandExecution", "command": "whoami"}})
    with pytest.raises(CodexBridgeError, match="forbidden"):
        bridge.complete("scroll down", runner=lambda _a, _e, _cwd: (0, evil_jsonl))

    demo = DemoOfflineAssistant.respond("scroll down")
    assert demo["commands"][0].startswith("scroll ")


def test_onboarding_state_resumes_across_relaunch_and_enforces_per_vendor_disclosure(tmp_path: Path):
    state_file = tmp_path / "onboarding_state.json"
    st = OnboardingState()

    # Local-only stack requires zero cloud disclosures
    assert st.needs_disclosure_for(("ollama", "parakeet:v3", "kokoro")) == []
    local_copy = format_disclosure_summary(chat_vendor="ollama", stt_vendor="parakeet:v3", tts_vendor="kokoro")
    assert "Everything stays on this Mac" in local_copy["headline"]

    # Cloud vendor requires disclosure until accepted, and adding a second vendor re-prompts
    assert st.needs_disclosure_for(("openrouter", "parakeet:v3")) == ["openrouter"]
    st.accept_disclosure_for(("openrouter",))
    st.advance_to("permissions")
    save_onboarding_state(st, state_file)

    # Simulate macOS Screen Recording forced app quit & relaunch
    resumed = load_onboarding_state(state_file)
    assert resumed.resume_step == "permissions"
    assert resumed.needs_disclosure_for(("openrouter",)) == []
    assert resumed.needs_disclosure_for(("openrouter", "openai")) == ["openai"]


def test_doctor_hides_secret_values_and_supports_ping_spec(tmp_path: Path):
    secret_val = "sk-or-v1-ultra-secret-token-99887766"

    def _mock_ping(req: httpx.Request) -> httpx.Response:
        if "fail-echo" in req.content.decode("utf-8", "replace"):
            return httpx.Response(401, text=f"Invalid key {secret_val} on gateway")
        return httpx.Response(200, json={"choices": [{"message": {"content": "ready"}}]})

    rep = run_doctor(
        settings={"openrouter_key": secret_val, "conversational_llm_provider": "openrouter", "conversational_llm_model": "openai/gpt-4o-mini"},
        env={},
        check_permissions=False,
        ping=True,
        speech_root=tmp_path / "empty_speech",
        http_transport=httpx.MockTransport(_mock_ping),
    )
    rendered = rep.format_text()
    assert "openrouter (Settings DB)" in rendered
    assert secret_val not in rendered
    assert any(c.id == "ping" and c.status == "ok" for c in rep.checks)

    # Verify echoed key on 401 failure is scrubbed
    fail_chk = ping_provider_spec(
        "openrouter:fail-echo-model",
        settings={"openrouter_key": secret_val},
        transport=httpx.MockTransport(_mock_ping),
    )
    assert fail_chk.status == "fail"
    assert secret_val not in fail_chk.detail


def test_first_run_zero_key_auto_mode_and_dialogs_instantiate_offscreen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    wizard_path = Path(__file__).resolve().parents[2] / "bin" / "first_run.py"
    wiz = runpy.run_path(str(wizard_path))["run"].__globals__

    fake_accounts = LocalAccountsReport(cli_statuses={"codex": SIGNED_IN}, ollama_models=["ornith:9b"])
    monkeypatch.setattr("distr.core.accounts_discovery.detect_local_accounts", lambda **_k: fake_accounts)

    # Select choice 4 (Zero-Key Setup) -> default Parakeet v3 -> default TTS off -> Install
    profile, keys = wiz["choose_profile"](StringIO("4\n\n\n\n"))
    assert keys == {}
    assert profile.chat_provider == "chatgpt"
    assert profile.stt_provider == "parakeet:v3"

    # Offscreen PyQt6 smoke test for both restyled dialogs (isolated from ~/.decisions)
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QApplication
    from distr.core import macos_permissions as mp_mod
    from distr.gui.dialogs.macos_permissions import MacOSPermissionsDialog
    from distr.gui.dialogs.onboarding_wizard import OnboardingWizardDialog

    monkeypatch.setattr(mp_mod, "PERMISSIONS_DISMISS_PATH", str(tmp_path / "macos_permissions_dismissed"))

    _app = QApplication.instance() or QApplication([])
    perm_dlg = MacOSPermissionsDialog(
        initial_report={
            "supported": True,
            "platform": "Darwin",
            "ok": False,
            "items": [
                {
                    "id": "sidecar_screen_recording",
                    "title": "Screen Recording",
                    "ok": False,
                    "detail": "Required for vision and computer use.",
                    "settings_pane": "screen_recording",
                }
            ],
        },
        start_sidecar=False,
    )
    assert "#0d1642" in perm_dlg.styleSheet()
    reloads: list[int] = []
    monkeypatch.setattr(perm_dlg, "_reload", lambda: reloads.append(1))
    perm_dlg.show()
    # Initial ApplicationActive on show does not redundantly double-probe
    perm_dlg._on_app_state_changed(Qt.ApplicationState.ApplicationActive)
    assert reloads == []
    # Switching away to System Settings and returning triggers auto-refresh
    perm_dlg._on_app_state_changed(Qt.ApplicationState.ApplicationInactive)
    perm_dlg._on_app_state_changed(Qt.ApplicationState.ApplicationActive)
    assert reloads == [1]
    perm_dlg.close()

    wiz_dlg = OnboardingWizardDialog(state_path=tmp_path / "wiz_state.json", accounts=fake_accounts)
    assert wiz_dlg.state.resume_step == "agent"
    wiz_dlg.go_next()
    assert wiz_dlg.state.resume_step == "disclosure"
    wiz_dlg.go_next()
    assert wiz_dlg.state.resume_step == "permissions"
    wiz_dlg.go_next()
    assert wiz_dlg.state.resume_step == "practice"
    wiz_dlg.run_practice_preview()
    assert wiz_dlg.state.practice_completed is True
