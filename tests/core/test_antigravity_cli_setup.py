"""First-time setup installs the Google Antigravity CLI (agy) on macOS, Linux and Windows."""

import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from distr.core import antigravity_cli_setup as agy_setup

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))
    monkeypatch.delenv("DECISIONS_SKIP_AGY_INSTALL", raising=False)
    monkeypatch.setenv("DECISIONS_TEST_AGY_INSTALL", "1")
    monkeypatch.setattr(agy_setup.Path, "home", classmethod(lambda cls: tmp_path))


def test_unix_uses_official_install_script():
    for platform in ("darwin", "linux"):
        assert agy_setup.antigravity_install_command(platform) == [
            "bash", "-c", "curl -fsSL https://antigravity.google/cli/install.sh | bash",
        ]
        assert agy_setup.antigravity_install_dirs(platform)[0].name == "bin"
        assert agy_setup.antigravity_install_dirs(platform)[0].parent.name == ".local"


def test_windows_uses_official_powershell_installer(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "AppData" / "Local"))
    cmd = agy_setup.antigravity_install_command("win32")
    assert cmd[0] == "powershell"
    assert cmd[-1] == "irm https://antigravity.google/cli/install.ps1 | iex"
    assert agy_setup.antigravity_install_dirs("win32") == [tmp_path / "AppData" / "Local" / "agy" / "bin"]


@pytest.mark.parametrize("platform,rel", [("darwin", ".local/bin/agy"), ("linux", ".local/bin/agy")])
def test_installs_when_missing_and_finds_official_location(monkeypatch, tmp_path, platform, rel):
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("#!/bin/sh\n")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(agy_setup.subprocess, "run", fake_run)
    result = agy_setup.ensure_antigravity_cli(platform)
    assert result["status"] == "installed"
    assert Path(result["path"]) == tmp_path / rel
    assert len(calls) == 1

    # Second run sees it installed and does not download again.
    assert agy_setup.ensure_antigravity_cli(platform)["status"] == "present"
    assert len(calls) == 1


def test_windows_detects_agy_exe(monkeypatch, tmp_path):
    local = tmp_path / "AppData" / "Local"
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    target = local / "agy" / "bin" / "agy.exe"
    target.parent.mkdir(parents=True)
    target.write_text("")
    monkeypatch.setattr(agy_setup.subprocess, "run", lambda *a, **k: pytest.fail("must not install"))
    assert agy_setup.ensure_antigravity_cli("win32")["status"] == "present"


@pytest.mark.parametrize("failure", ["exit", "exception", "timeout"])
def test_install_failure_is_non_fatal(monkeypatch, failure, capsys):
    def fake_run(cmd, **kwargs):
        if failure == "exception":
            raise OSError("curl missing")
        if failure == "timeout":
            raise subprocess.TimeoutExpired(cmd, 1)
        return SimpleNamespace(returncode=1, stdout="", stderr="network down")

    monkeypatch.setattr(agy_setup.subprocess, "run", fake_run)
    result = agy_setup.ensure_antigravity_cli("linux")
    assert result["status"] == "failed"
    assert result["installed"] is False
    assert "agy" in capsys.readouterr().out


def test_skip_env_disables_install(monkeypatch):
    monkeypatch.setenv("DECISIONS_SKIP_AGY_INSTALL", "1")
    monkeypatch.setattr(agy_setup.subprocess, "run", lambda *a, **k: pytest.fail("must not install"))
    assert agy_setup.ensure_antigravity_cli("linux")["status"] == "disabled"


def test_first_run_and_setup_call_agy_install():
    first_run = (ROOT / "bin" / "first_run.py").read_text()
    setup = (ROOT / "bin" / "setup.py").read_text()
    assert "ensure_antigravity_cli()" in first_run
    assert "ensure_antigravity_cli()" in setup
    # Only on first-time setup in the shared launcher wizard.
    block = first_run.split("if configure or existing is None:", 1)[1].split("MARKER.parent.mkdir", 1)[0]
    assert "ensure_antigravity_cli()" in block


def test_project_cli_setup_script_installs_antigravity():
    script = (ROOT / "scripts" / "setup_project_clis.sh").read_text()
    assert "install_antigravity()" in script
    assert "https://antigravity.google/cli/install.sh | bash" in script
    all_block = script.split("    all)\n", 1)[1].split(";;", 1)[0]
    assert "install_antigravity" in all_block
    assert "    antigravity)\n        install_antigravity" in script
    subprocess.run(["/bin/bash", "-n", str(ROOT / "scripts" / "setup_project_clis.sh")], check=True)


def test_windows_agy_dir_is_searched_for_cli_backends():
    from distr.core.project_cli_backends.registry import mcp_and_env

    source = Path(mcp_and_env.__file__).read_text()
    assert '"agy", "bin"' in source
