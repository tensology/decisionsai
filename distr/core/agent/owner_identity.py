"""Pinned owner identity for every chat persona.

On 13 Nov the owner opened a chat with the Hayley Williams agent and said "Hello,
my name is <owner>." The agent replied "Hey <owner>, good to meet you", treating the
owner of the install as a stranger. The owner block is placed right after the
persona (so agent personas and the condensed local-model prompt keep it) and
says who the owner is and that a self-introduction is not a first meeting.
"""

from __future__ import annotations

import os
import re

_GENERIC = {"", "user", "root", "admin", "owner"}


def system_owner_name() -> str:
    """Resolve the OS account's first name (macOS/Linux GECOS full name, else login user)."""
    import getpass
    import platform

    try:
        if platform.system() == "Windows":
            raw = os.getenv("USERNAME") or os.getenv("USER") or getpass.getuser() or ""
        else:
            os_username = getpass.getuser() or ""
            raw = os_username
            try:
                import pwd

                user_info = pwd.getpwnam(os_username)
                full_name = (user_info.pw_gecos or "").split(",")[0].strip()
                if full_name:
                    raw = full_name
            except (ImportError, KeyError, AttributeError):
                pass
        cleaned = str(raw).replace("_", " ").replace(".", " ").strip()
        first = cleaned.split()[0] if cleaned.split() else ""
        if not first or first.lower() in _GENERIC:
            return ""
        return first if any(ch.isupper() for ch in first) else first.title()
    except Exception:
        return ""


def configured_owner_name() -> str:
    """Explicit owner name override: DECISIONS_OWNER_NAME env var, then Settings DB override."""
    env_name = str(os.environ.get("DECISIONS_OWNER_NAME") or "").strip()
    if env_name:
        return env_name
    try:
        from distr.core.settings import load_settings_from_db

        saved = str((load_settings_from_db() or {}).get("owner_display_name") or "").strip()
        if saved:
            return saved
    except Exception:
        pass
    return ""


def owner_name(fallback: str = "") -> str:
    """Owner's preferred name: env/Settings override, else fallback/OS account's first name."""
    configured = configured_owner_name()
    if configured:
        return "" if configured.lower() in _GENERIC else configured
    raw_fallback = str(fallback or "").strip() or system_owner_name()
    first = raw_fallback.split()[0] if raw_fallback.split() else ""
    if not first or first.lower() in _GENERIC:
        return ""
    return first if any(ch.isupper() for ch in first) else first.title()


def owner_label(default: str = "the user") -> str:
    """Owner's preferred name for runtime text (override, then OS account), else ``default``."""
    return owner_name(system_owner_name()) or default


def owner_identity_block(name: str) -> str:
    if not name:
        return ""
    return (
        "## Owner\n"
        f"{name} owns this Decisions install and is the person you work for; every chat and agent here is "
        f"{name}'s. You already know {name}. If someone says \"my name is {name}\", \"it's {name}\" or "
        f"\"I'm {name}\", that is {name} re-introducing themselves: greet them as someone you know "
        "(e.g. \"Hey " + name + ", good to have you back\"), never as a first meeting, and never say \"nice to "
        "meet you\" or \"good to meet you\" to them. Only treat a speaker as someone else when they give a "
        f"different name, and then remember {name} is still the owner."
    )


def introduces_as_owner(text: str, name: str) -> bool:
    if not name:
        return False
    pattern = rf"\b(?:my\s+name\s+is|i'?m|i\s+am|it'?s|this\s+is)\s+{re.escape(name)}\b"
    return bool(re.search(pattern, str(text or ""), re.IGNORECASE))
