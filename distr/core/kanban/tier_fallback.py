"""Complexity-tier fallback: high -> medium -> low, never a blank route.

A blank configured fallback is replaced with the next working tier. Models
marked unavailable by the catalog probe are skipped. This module never
invents a replacement Gemini model id.
"""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

TIER_ORDER = ("high", "medium", "low")
_NEXT_TIERS = {
    "high": ("medium", "low"),
    "medium": ("low",),
    "low": (),
}


def _text(value: Any) -> str:
    return str(value or "").strip()


def _route_from_settings(settings: dict[str, Any] | None, level: str) -> dict[str, str]:
    settings = settings or {}
    backend = _text(settings.get(f"project_cli_{level}_backend")).lower()
    model = _text(settings.get(f"project_cli_{level}_model"))
    provider = _text(
        settings.get(f"project_cli_{level}_model_provider")
        or settings.get(f"project_cli_{level}_provider")
    ).lower()
    route = {"backend": backend, "model": model, "tier": level}
    if provider:
        route["model_provider"] = provider
    return route


def route_is_blank(route: dict[str, Any] | None) -> bool:
    """A route is blank when backend or model is missing."""
    route = route or {}
    backend = _text(route.get("backend") or route.get("fallback_backend"))
    model = _text(route.get("model") or route.get("fallback_model"))
    return not backend or not model


def route_is_working(route: dict[str, Any] | None) -> bool:
    """True when the route names a backend and a model that is not probe-unavailable."""
    if route_is_blank(route):
        return False
    from distr.core.project_cli_backends.model_availability import model_is_unavailable

    route = route or {}
    model = _text(route.get("model") or route.get("fallback_model"))
    backend = _text(route.get("backend") or route.get("fallback_backend"))
    provider = _text(route.get("model_provider") or route.get("fallback_model_provider"))
    if model.lower() in {"auto"}:
        return bool(backend)
    return not model_is_unavailable(model, backend=backend, provider=provider, transport="cli_harness")


def next_working_tier_route(
    level: str,
    settings: dict[str, Any] | None = None,
    *,
    skip_model: str = "",
) -> dict[str, str] | None:
    """Return the next working tier after ``level``, ending on low.

    ``skip_model`` ignores the dead model that just failed.
    """
    level = _text(level).lower() or "medium"
    skip = _text(skip_model).lower()
    candidates = list(_NEXT_TIERS.get(level, ()))
    if level == "low":
        candidates = ["low"]
    for candidate in candidates:
        route = _route_from_settings(settings, candidate)
        if skip and _text(route.get("model")).lower() == skip:
            continue
        if route_is_working(route):
            return route
    # Last resort: any configured working tier, preferring lower cost.
    for candidate in ("low", "medium", "high"):
        route = _route_from_settings(settings, candidate)
        if skip and _text(route.get("model")).lower() == skip:
            continue
        if route_is_working(route):
            return route
    return None


def default_fallback_for_tier(
    level: str,
    settings: dict[str, Any] | None = None,
) -> dict[str, str] | None:
    """Pick a working fallback for ``level``. Never returns a blank route."""
    settings = settings or {}
    configured = {
        "backend": _text(settings.get(f"project_cli_{level}_fallback_backend")).lower(),
        "model": _text(settings.get(f"project_cli_{level}_fallback_model")),
        "model_provider": _text(settings.get(f"project_cli_{level}_fallback_model_provider")).lower(),
        "tier": level,
    }
    if route_is_working(configured):
        return configured
    nxt = next_working_tier_route(level, settings, skip_model=_text(settings.get(f"project_cli_{level}_model")))
    if nxt:
        logger.warning(
            "Blank or unavailable %s-tier fallback replaced with working %s route %s/%s",
            level,
            nxt.get("tier") or "configured",
            nxt.get("backend") or "-",
            nxt.get("model") or "-",
        )
        return nxt
    primary = _route_from_settings(settings, level)
    if route_is_working(primary):
        logger.warning(
            "Blank %s-tier fallback defaulted to the configured %s primary route %s/%s",
            level,
            level,
            primary.get("backend") or "-",
            primary.get("model") or "-",
        )
        return primary
    return None


def ensure_tier_fallbacks(settings: dict[str, Any] | None) -> dict[str, Any]:
    """Return settings with every blank tier fallback filled from a working route."""
    out = dict(settings or {})
    for level in TIER_ORDER:
        backend = _text(out.get(f"project_cli_{level}_fallback_backend"))
        model = _text(out.get(f"project_cli_{level}_fallback_model"))
        if backend and model:
            from distr.core.project_cli_backends.model_availability import model_is_unavailable

            provider = _text(out.get(f"project_cli_{level}_fallback_model_provider"))
            if not model_is_unavailable(model, backend=backend, provider=provider, transport="cli_harness"):
                continue
        filled = default_fallback_for_tier(level, out)
        if not filled:
            logger.warning("No working fallback route is configured for the %s tier", level)
            continue
        if not backend or not model:
            logger.warning(
                "Rejected blank %s-tier fallback; defaulting to %s/%s",
                level,
                filled.get("backend") or "-",
                filled.get("model") or "-",
            )
        out[f"project_cli_{level}_fallback_backend"] = filled.get("backend") or ""
        out[f"project_cli_{level}_fallback_model"] = filled.get("model") or ""
        if filled.get("model_provider"):
            out[f"project_cli_{level}_fallback_model_provider"] = filled["model_provider"]
    return out


def resolve_working_tier_route(
    level: str,
    settings: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Return the requested tier when it is working, otherwise the next working tier."""
    settings = settings or {}
    level = _text(level).lower() or "medium"
    primary = _route_from_settings(settings, level)
    if route_is_working(primary):
        return primary
    nxt = next_working_tier_route(level, settings, skip_model=primary.get("model") or "")
    if nxt:
        logger.warning(
            "Tier %s route %s/%s is unavailable; using working %s route %s/%s",
            level,
            primary.get("backend") or "-",
            primary.get("model") or "-",
            nxt.get("tier") or "-",
            nxt.get("backend") or "-",
            nxt.get("model") or "-",
        )
        return nxt
    return primary
