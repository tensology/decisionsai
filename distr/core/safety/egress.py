"""Provider and decider egress allowlist for screen frames and microphone audio.

Ensures an MCP caller, workflow parameter, or untrusted project repo config
cannot silently redirect desktop screenshots or audio streams to an unapproved
external model provider. Adapted from Freefall 0.3.0's ``safety/egress.py`` (MIT).
"""

from __future__ import annotations

import ipaddress
from typing import Iterable, Literal
from urllib.parse import urlsplit

EgressKind = Literal["provider", "decider", "live_provider"]

OFFLINE_DECIDERS = frozenset({"local", "heuristic", "none", "fake"})
OFFLINE_PROVIDERS = frozenset({"fake", "demo"})
SELF_HOSTED_VENDORS = frozenset({"ollama", "lmstudio", "vllm", "openai-compatible", "nemotron", "local"})


class EgressDeniedError(ValueError):
    """Raised when a requested provider/decider violates the user's egress allowlist."""


def split_spec(spec: str) -> tuple[str, str]:
    raw = (spec or "").strip()
    if ":" not in raw:
        return raw.lower(), ""
    vendor, rest = raw.split(":", 1)
    return vendor.strip().lower(), rest.strip()


def is_loopback_url(url: str | None) -> bool:
    if not url:
        return False
    host = (urlsplit(url).hostname or "").strip().lower()
    if not host:
        return False
    if host in ("localhost", "localhost.localdomain"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def is_local_spec(kind: EgressKind, spec: str, *, base_url: str | None = None) -> bool:
    """Return True when ``spec`` keeps all frames and audio strictly on this machine."""
    vendor, rest = split_spec(spec)
    if not vendor:
        return False
    if kind == "decider":
        if vendor in OFFLINE_DECIDERS:
            return True
        if vendor == "structured":
            return bool(rest) and is_local_spec("provider", rest, base_url=base_url)
    elif vendor in OFFLINE_PROVIDERS:
        return True
    if vendor in SELF_HOSTED_VENDORS:
        if not base_url:
            return vendor in ("ollama", "lmstudio", "local")
        return is_loopback_url(base_url)
    return False


def _matches_allowlist_entry(spec: str, entry: str) -> bool:
    clean_entry = (entry or "").strip()
    if not clean_entry:
        return False
    if clean_entry == "*":
        return True
    spec_vendor, spec_model = split_spec(spec)
    entry_vendor, entry_model = split_spec(clean_entry)
    if spec_vendor != entry_vendor:
        return False
    if not entry_model:
        # Vendor-only entry ("openai", "gemini", "openrouter") allows any model of that vendor
        return True
    return spec_model.lower() == entry_model.lower()


def check_egress_allowed(
    kind: EgressKind,
    spec: str,
    *,
    configured_spec: str | None = None,
    allowed_specs: Iterable[str] | None = None,
    base_url: str | None = None,
) -> str:
    """Validate ``spec`` against local-only rules, configured default, and user allowlist."""
    candidate = (spec or "").strip()
    if not candidate:
        raise EgressDeniedError(f"Empty {kind} spec is not allowed.")
    if is_local_spec(kind, candidate, base_url=base_url):
        return candidate
    if configured_spec and candidate.lower() == configured_spec.strip().lower():
        return candidate
    allowed = [e.strip() for e in (allowed_specs or ()) if isinstance(e, str) and e.strip()]
    for entry in allowed:
        if _matches_allowlist_entry(candidate, entry):
            return candidate
    raise EgressDeniedError(
        f"{kind} {candidate!r} is not on the user's egress allowlist "
        f"(configured={configured_spec!r}, allowed={allowed!r})."
    )
