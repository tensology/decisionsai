"""Install the Google Antigravity CLI (agy) during first-time setup.

Uses Google's official installers:
  macOS / Linux: curl -fsSL https://antigravity.google/cli/install.sh | bash
  Windows:       irm https://antigravity.google/cli/install.ps1 | iex

The install is best-effort: any failure is reported and never stops setup.
Sign-in is not attempted here; run `agy login` afterwards if needed.
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys

UNIX_INSTALL_URL = "https://antigravity.google/cli/install.sh"
WINDOWS_INSTALL_URL = "https://antigravity.google/cli/install.ps1"
INSTALL_TIMEOUT_SECONDS = 300


def antigravity_install_dirs(platform: str | None = None, home: str | None = None) -> list[Path]:
    """Directories where the official installer puts agy."""
    platform = platform or sys.platform
    home_dir = Path(home or os.path.expanduser("~"))
    if platform == "win32":
        local = os.environ.get("LOCALAPPDATA") or str(home_dir / "AppData" / "Local")
        return [Path(local) / "agy" / "bin"]
    return [home_dir / ".local" / "bin"]


def find_antigravity_cli(platform: str | None = None) -> str | None:
    platform = platform or sys.platform
    found = shutil.which("agy")
    if found:
        return found
    names = ["agy.exe", "agy.cmd", "agy"] if platform == "win32" else ["agy"]
    for directory in antigravity_install_dirs(platform):
        for name in names:
            candidate = directory / name
            if candidate.is_file():
                return str(candidate)
    return None


def antigravity_install_command(platform: str | None = None) -> list[str]:
    platform = platform or sys.platform
    if platform == "win32":
        return [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            f"irm {WINDOWS_INSTALL_URL} | iex",
        ]
    return ["bash", "-c", f"curl -fsSL {UNIX_INSTALL_URL} | bash"]


def ensure_antigravity_cli(platform: str | None = None) -> dict:
    """Install agy if it is missing. Never raises."""
    platform = platform or sys.platform
    result: dict = {"installed": False, "path": None, "status": "skipped"}
    try:
        existing = find_antigravity_cli(platform)
        if existing:
            result.update(installed=True, path=existing, status="present")
            print(f"Antigravity CLI (agy) already installed: {existing}")
            return result
        if os.environ.get("DECISIONS_SKIP_AGY_INSTALL") == "1":
            result["status"] = "disabled"
            return result
        # Never download from inside the test suite; tests call this with mocks.
        if os.environ.get("PYTEST_CURRENT_TEST") and os.environ.get("DECISIONS_TEST_AGY_INSTALL") != "1":
            result["status"] = "disabled"
            return result
        print("Installing Google Antigravity CLI (agy)...")
        proc = subprocess.run(
            antigravity_install_command(platform),
            capture_output=True,
            text=True,
            timeout=INSTALL_TIMEOUT_SECONDS,
        )
        installed = find_antigravity_cli(platform)
        if installed:
            result.update(installed=True, path=installed, status="installed")
            print(f"  Antigravity CLI (agy) installed: {installed}")
            print("  If agy is not signed in yet, run: agy login")
        else:
            result["status"] = "failed"
            detail = ((proc.stderr or proc.stdout or "").strip().splitlines() or [""])[-1][:200]
            print(f"  Warning: Antigravity CLI (agy) install did not finish (exit {proc.returncode}). {detail}".rstrip())
            manual = (
                f"irm {WINDOWS_INSTALL_URL} | iex"
                if platform == "win32"
                else f"curl -fsSL {UNIX_INSTALL_URL} | bash"
            )
            print(f"  Setup continues. To install it later: {manual}")
    except Exception as exc:  # non-fatal by design
        result["status"] = "failed"
        print(f"  Warning: Antigravity CLI (agy) setup skipped: {exc}")
    return result
