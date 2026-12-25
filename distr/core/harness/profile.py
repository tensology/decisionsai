"""Single-switch harness profile: one env var (DECISIONS_HARNESS_PROFILE) selects the default footprint.

Profiles
--------
``minimal``  — skills router keyword + code graph + policy check. Smallest footprint for small repos.
``standard`` — default: hybrid router + code graph + policy check + proofs + judgment + substrate + ops.
``full``     — everything in standard plus skill factory, fleet, replay/time-travel and pack marketplace.

Per-subsystem env vars still override the profile (``DECISIONS_SKILLS_ROUTER`` etc); policy mutation
enforcement remains explicitly fail-closed via ``DECISIONS_PROPOSE_CONFIRM=enforce`` unless set.
"""

from __future__ import annotations

import os
from typing import Any

DEFAULT_PROFILE = "standard"

PROFILES: dict[str, dict[str, Any]] = {
    "minimal": {
        "router": "keyword",
        "subsystems": {
            "skills": True, "codegraph": True, "policy_check": True,
            "proofs": False, "judgment": False, "factory": False, "fleet": False,
            "replay": False, "packs": False, "substrate": False, "ops": False,
        },
    },
    "standard": {
        "router": "hybrid",
        "subsystems": {
            "skills": True, "codegraph": True, "policy_check": True,
            "proofs": True, "judgment": True, "factory": False, "fleet": False,
            "replay": False, "packs": False, "substrate": True, "ops": True,
        },
    },
    "full": {
        "router": "hybrid",
        "subsystems": {
            "skills": True, "codegraph": True, "policy_check": True,
            "proofs": True, "judgment": True, "factory": True, "fleet": True,
            "replay": True, "packs": True, "substrate": True, "ops": True,
        },
    },
}


def harness_profile(explicit: str | None = None) -> str:
    """Resolve the active profile (explicit > DECISIONS_HARNESS_PROFILE > standard)."""
    name = str(explicit if explicit is not None else (os.environ.get("DECISIONS_HARNESS_PROFILE") or DEFAULT_PROFILE))
    name = name.strip().lower()
    return name if name in PROFILES else DEFAULT_PROFILE


def profile_router(profile: str | None = None) -> str:
    """Default skill-router engine for a profile (DECISIONS_SKILLS_ROUTER still wins)."""
    env = (os.environ.get("DECISIONS_SKILLS_ROUTER") or "").strip().lower()
    if env:
        return env
    return str(PROFILES[harness_profile(profile)]["router"])


def profile_settings(profile: str | None = None) -> dict[str, Any]:
    """Return the resolved profile settings, subsystem switches and active override env vars."""
    name = harness_profile(profile)
    spec = PROFILES[name]
    env_overrides = {
        "DECISIONS_SKILLS_ROUTER": os.environ.get("DECISIONS_SKILLS_ROUTER") or "",
        "DECISIONS_PROPOSE_CONFIRM": os.environ.get("DECISIONS_PROPOSE_CONFIRM") or "",
        "DECISIONS_LEGACY_APPROVAL": os.environ.get("DECISIONS_LEGACY_APPROVAL") or "",
    }
    return {
        "profile": name,
        "available_profiles": list(PROFILES),
        "router": profile_router(name),
        "subsystems": dict(spec["subsystems"]),
        "enabled": sorted(k for k, v in spec["subsystems"].items() if v),
        "disabled": sorted(k for k, v in spec["subsystems"].items() if not v),
        "overrides": {k: v for k, v in env_overrides.items() if v},
    }
