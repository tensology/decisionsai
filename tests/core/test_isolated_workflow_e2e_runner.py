from __future__ import annotations

import sys
from types import SimpleNamespace

from scripts import run_isolated_workflow_e2e as runner
from scripts.run_isolated_workflow_e2e import (
    CANONICAL_TARGET,
    SPOTIFY_TARGET,
    _profile_contract,
    _pytest_command,
)
import pytest

pytestmark = pytest.mark.slow


def test_default_profile_uses_canonical_browser_contract() -> None:
    assert _profile_contract("until-green") == ("e2e_playwright", CANONICAL_TARGET)
    assert _pytest_command("until-green", []) == [
        sys.executable,
        "-m",
        "pytest",
        "-m",
        "e2e_playwright",
        CANONICAL_TARGET,
        "-q",
    ]


def test_spotify_aliases_use_program_contract_and_preserve_pytest_arguments() -> None:
    for profile in ("spotify", "dogfood"):
        assert _profile_contract(profile) == ("e2e", SPOTIFY_TARGET)
        assert _pytest_command(profile, ["--junitxml=proof.xml", "-x"])[-2:] == [
            "--junitxml=proof.xml",
            "-x",
        ]


def test_isolated_launcher_replaces_inherited_live_storage_and_api(monkeypatch, tmp_path) -> None:
    state = tmp_path / "isolated"
    inherited = tmp_path / "inherited"
    monkeypatch.setenv("DECISIONS_DB_DIR", str(inherited / "db"))
    monkeypatch.setenv("DECISIONS_MODELS_DIR", str(inherited / "models"))
    monkeypatch.setenv("DECISIONS_ENABLE_REPO_PROJECTION", "1")
    monkeypatch.setenv("DECISIONS_TEST_MODE", "0")
    monkeypatch.setenv("DECISIONS_API_BASE", "http://127.0.0.1:8765")
    monkeypatch.setenv("DECISIONSAI_INTERNAL_API_TOKEN", "synthetic-parent-token")
    environments = []

    def start_server(command, *, env, **kwargs):
        environments.append(env)
        return SimpleNamespace(pid=123, poll=lambda: 0)

    def run_tests(command, *, env, **kwargs):
        environments.append(env)
        return 0

    monkeypatch.setattr(runner.subprocess, "Popen", start_server)
    monkeypatch.setattr(runner.subprocess, "call", run_tests)
    monkeypatch.setattr(runner, "_wait_for_server", lambda *args: None)

    assert runner.main(["--data-dir", str(state), "--port", "18765"]) == 0
    assert len(environments) == 2
    for env in environments:
        assert env["DECISIONS_TEST_MODE"] == "1"
        assert env["DECISIONS_DATA_DIR"] == str(state)
        assert env["DECISIONS_DB_DIR"] == str(state / "db")
        assert env["DECISIONS_MODELS_DIR"] == str(state / "models")
        assert env["DECISIONS_ENABLE_REPO_PROJECTION"] == "0"
        assert env["DECISIONS_API_BASE"] == env["WORKFLOW_E2E_BASE_URL"] == "http://127.0.0.1:18765"
        assert env["DECISIONSAI_INTERNAL_TOKEN_FILE"] == str(state / "internal_api_token")
        assert "DECISIONSAI_INTERNAL_API_TOKEN" not in env
