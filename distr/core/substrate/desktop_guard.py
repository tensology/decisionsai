"""Safe Desktop Action Guard with instant physical human takeover.

Pure Python stdlib policy guard for native desktop control:
- Yields immediately whenever physical human input is detected (human_active=True).
- Blocks sensitive credential apps (Keychain, password managers) from unattended input.
- Requires explicit confirmation for destructive shortcuts or delete/submit actions.
"""

from __future__ import annotations

import re
from typing import Any

PROTECTED_APPS = {
    "1password",
    "bitwarden",
    "keychain access",
    "passwords",
    "keepassxc",
    "lastpass",
}

_DESTRUCTIVE_SHORTCUTS = {
    "cmd+q",
    "command+q",
    "alt+f4",
    "cmd+backspace",
    "cmd+shift+delete",
    "ctrl+alt+del",
}

_DESTRUCTIVE_TEXT_RE = re.compile(
    r"(?i)(\brm\s+-rf\b|\bdrop\s+table\b|\bgit\s+push\s+--force\b|\bformat\s+[a-z]:|\bshutdown\b)"
)


def evaluate_desktop_action(
    *,
    action: str,
    target_app: str = "",
    text: str = "",
    shortcut: str = "",
    human_active: bool = False,
    confirmed: bool = False,
) -> dict[str, Any]:
    """Evaluate whether an automated desktop action may execute safely."""
    act = str(action or "").strip().lower()
    app_norm = str(target_app or "").strip().lower()
    sc_norm = str(shortcut or "").strip().lower().replace(" ", "")

    if human_active:
        return {
            "allowed": False,
            "requires_confirmation": False,
            "reason": "human_takeover_yield",
            "message": "Physical user input detected; yielding desktop control immediately.",
        }

    if act in ("observe", "screenshot", "snapshot", "read_accessibility_tree"):
        return {
            "allowed": True,
            "requires_confirmation": False,
            "reason": "read_only_observation",
            "message": "Read-only observation permitted.",
        }

    if app_norm and any(p in app_norm for p in PROTECTED_APPS):
        return {
            "allowed": False,
            "requires_confirmation": True,
            "reason": "protected_credential_app",
            "message": f"Automated input into protected app {target_app!r} is blocked.",
        }

    is_destructive = (
        act in ("delete", "quit", "destructive")
        or sc_norm in _DESTRUCTIVE_SHORTCUTS
        or bool(_DESTRUCTIVE_TEXT_RE.search(text or ""))
    )
    if is_destructive and not confirmed:
        return {
            "allowed": False,
            "requires_confirmation": True,
            "reason": "destructive_action_requires_confirmation",
            "message": "Destructive desktop action requires explicit user confirmation.",
        }

    return {
        "allowed": True,
        "requires_confirmation": False,
        "reason": "confirmed_destructive" if is_destructive else "safe_action",
        "message": "Desktop action permitted.",
    }
