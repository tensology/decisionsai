"""Ticket metadata policy for source provenance, complexity, and CLI routing."""

from __future__ import annotations

import re
from typing import Any


VALID_COMPLEXITIES = {"low", "medium", "high"}


def normalize_ticket_complexity(value: str | None) -> str:
    raw = (value or "").strip().lower()
    if raw in VALID_COMPLEXITIES:
        return raw
    return "medium"


def infer_ticket_complexity(
    title: str = "",
    description: str = "",
    *,
    file_count: int = 0,
    todo_count: int = 0,
) -> str:
    """Conservative ticket complexity classifier.

    Medium is the default because most project work benefits from the reliable
    Codex path. Low is for clearly small edits; high is for broader, risky,
    multi-system work that should use the strongest available route.
    """
    text = f"{title}\n{description}".lower()
    words = re.findall(r"\w+", text)
    score = 0

    if len(words) > 180:
        score += 1
    if len(words) > 420:
        score += 1
    if file_count > 2 or todo_count > 4:
        score += 1
    if any(term in text for term in ("migration", "database", "schema", "auth", "security", "payment", "workflow")):
        score += 1
    if any(term in text for term in ("refactor", "architecture", "orchestrator", "subagent", "integration", "regression")):
        score += 1
    if any(term in text for term in ("production", "deploy", "server", "postgres", "websocket", "webrtc")):
        score += 1

    low_markers = (
        "typo",
        "copy",
        "label",
        "small css",
        "button text",
        "rename",
        "simple",
        "readme",
        "documentation",
        "docs",
    )
    if score == 0 and len(words) <= 80 and any(term in text for term in low_markers):
        return "low"
    if score >= 3:
        return "high"
    return "medium"


def resolve_ticket_complexity(
    title: str = "",
    description: str = "",
    *,
    requested: str | None = None,
    file_count: int = 0,
    todo_count: int = 0,
) -> str:
    """Resolve user-requested complexity into the stored routing level.

    `auto` means the orchestrator/system should assess the ticket. Explicit
    low/medium/high values are treated as manual overrides.
    """
    raw = (requested or "").strip().lower()
    if raw in VALID_COMPLEXITIES:
        return raw
    return infer_ticket_complexity(
        title,
        description,
        file_count=file_count,
        todo_count=todo_count,
    )


def normalize_source_provider(value: str | None) -> str:
    raw = (value or "").strip().lower().replace("-", "_").replace(" ", "_")
    aliases = {
        "": "",
        "wa": "whatsapp",
        "gmail": "gmail",
        "email": "gmail",
        "google_mail": "gmail",
        "jira_issue": "jira",
        "trello_card": "trello",
    }
    return aliases.get(raw, raw)


DEFAULT_COMPLEXITY_ROUTES: dict[str, dict[str, str]] = {
    "low": {"backend": "cursor", "model": "auto"},
    "medium": {"backend": "codex", "model": "auto"},
    "high": {"backend": "codex", "model": "gpt-5.3-codex"},
}


def tier_auto_enabled(level: str, settings: dict[str, Any] | None) -> bool:
    """True when the Complexity routing tier has its Auto box ticked."""
    raw = (settings or {}).get(f"project_cli_{level}_auto")
    if isinstance(raw, str):
        return raw.strip().lower() in {"1", "true", "yes", "on"}
    return bool(raw)


def _global_complexity_route(level: str, settings: dict[str, Any] | None = None) -> dict[str, str]:
    from distr.core.kanban.codex_prefs import normalize_codex_intelligence, normalize_codex_speed
    from distr.core.project_cli_backends import normalize_backend_id, normalize_route_backend_id

    defaults = DEFAULT_COMPLEXITY_ROUTES[level]
    if settings is None:
        from distr.core.settings import load_settings_from_db

        try:
            settings = load_settings_from_db()
        except Exception:
            settings = {}
    configured_backend = normalize_route_backend_id(
        settings.get(f"project_cli_{level}_backend") or defaults["backend"]
    )
    backend = "pi" if configured_backend == "kilocode" else configured_backend
    model = (settings.get(f"project_cli_{level}_model") or defaults["model"]).strip()
    model_provider = str(settings.get(f"project_cli_{level}_model_provider") or "").strip().lower()
    if configured_backend == "kilocode":
        model_provider = "kilocode"
    tier_auto = tier_auto_enabled(level, settings)
    if tier_auto:
        # autocol 2026-10-22: Auto ticked -> the harness/Auto policy picks the model;
        # the saved manual model/provider stay in settings but are not used.
        model = "auto"
        model_provider = "kilocode" if configured_backend == "kilocode" else ""
    from distr.core.project_cli_backends.ide_handoff import is_ide_backend

    if is_ide_backend(backend):
        model = ""
    route: dict[str, str] = {"backend": backend, "model": model}
    if tier_auto:
        route["tier_auto"] = "1"
    if model_provider:
        route["model_provider"] = model_provider
    # A blank fallback is never valid config. Default to the next working
    # tier (high -> medium -> low) and log a warning. Do not invent a model id.
    from distr.core.kanban.tier_fallback import default_fallback_for_tier, ensure_tier_fallbacks
    from distr.core.project_cli_backends.model_availability import model_is_unavailable

    settings = ensure_tier_fallbacks(settings)
    raw_fallback_backend = str(settings.get(f"project_cli_{level}_fallback_backend") or "").strip()
    fallback_route_backend = normalize_route_backend_id(raw_fallback_backend) if raw_fallback_backend else ""
    fallback_backend = "pi" if fallback_route_backend == "kilocode" else (
        normalize_backend_id(fallback_route_backend) if fallback_route_backend else ""
    )
    fallback_model = (settings.get(f"project_cli_{level}_fallback_model") or "").strip()
    fallback_provider = str(settings.get(f"project_cli_{level}_fallback_model_provider") or "").strip().lower()
    if fallback_route_backend == "kilocode":
        fallback_provider = "kilocode"
    if (not fallback_backend or not fallback_model) or (
        fallback_model and model_is_unavailable(
            fallback_model, backend=fallback_backend, provider=fallback_provider, transport="cli_harness"
        )
    ):
        filled = default_fallback_for_tier(level, settings)
        if filled:
            fallback_backend = str(filled.get("backend") or "").strip().lower()
            fallback_model = str(filled.get("model") or "").strip()
            fallback_provider = str(filled.get("model_provider") or "").strip().lower()
    if fallback_backend and fallback_model and not is_ide_backend(fallback_backend):
        route["fallback_backend"] = fallback_backend
        route["fallback_model"] = fallback_model
        if fallback_provider:
            route["fallback_model_provider"] = fallback_provider
    if backend == "codex":
        route["codex_reasoning_effort"] = normalize_codex_intelligence(
            settings.get(f"project_cli_{level}_codex_intelligence")
        )
        route["codex_service_tier"] = normalize_codex_speed(
            settings.get(f"project_cli_{level}_codex_speed")
        )
    return route


def _apply_configured_fallback(route: dict[str, str], level: str) -> dict[str, str]:
    """Deprecated no-op: never silently switch harnesses.

    Kept as an identity helper so older call sites stay importable. The
    configured primary backend/model always wins; readiness does not rewrite it.
    """
    out = {
        "complexity": level,
        "backend": str(route.get("backend") or ""),
        "model": str(route.get("model") or ""),
    }
    if route.get("model_provider"):
        out["model_provider"] = str(route.get("model_provider") or "")
    if route.get("fallback_backend"):
        out["fallback_backend"] = str(route.get("fallback_backend") or "")
        out["fallback_model"] = str(route.get("fallback_model") or "auto")
        if route.get("fallback_model_provider"):
            out["fallback_model_provider"] = str(route.get("fallback_model_provider") or "")
    if out["backend"] == "codex":
        out["codex_reasoning_effort"] = route.get("codex_reasoning_effort", "")
        out["codex_service_tier"] = route.get("codex_service_tier", "")
    return out


def resolve_ticket_cli_route(
    project: Any,
    complexity: str | None,
    board: Any | None = None,
    *,
    settings: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Return the intended backend/model for a ticket complexity.

    Ticket complexity is global routing policy by default. Boards may override
    per-complexity backend/model via ``orchestrator_policy.complexity_routing``.
    """
    level = normalize_ticket_complexity(complexity)
    route = _global_complexity_route(level, settings)

    if board is not None:
        try:
            from distr.core.orchestrator import parse_board_orchestrator_policy

            policy = parse_board_orchestrator_policy(getattr(board, "orchestrator_policy", None))
            board_routes = policy.get("complexity_routing") or {}
            if isinstance(board_routes, dict):
                override = board_routes.get(level) or {}
                if isinstance(override, dict):
                    from distr.core.project_cli_backends import normalize_backend_id, normalize_route_backend_id
                    from distr.core.project_cli_backends.ide_handoff import is_ide_backend

                    if override.get("backend"):
                        # Same Kilo handling as the global route: "kilocode"
                        # is Pi with the kilocode provider, not plain Pi.
                        override_backend = normalize_route_backend_id(override["backend"])
                        backend = "pi" if override_backend == "kilocode" else override_backend
                        previous_backend = "kilocode" if route.get("model_provider") == "kilocode" else route["backend"]
                        if override_backend != previous_backend:
                            route["model"] = "" if is_ide_backend(backend) else "auto"
                            route.pop("model_provider", None)
                        route["backend"] = backend
                        if override_backend == "kilocode" and not (
                            override.get("model_provider") or override.get("provider")
                        ):
                            route["model_provider"] = "kilocode"
                    if override.get("model"):
                        route["model"] = str(override["model"]).strip()
                        route.pop("tier_auto", None)
                    if override.get("model_provider") or override.get("provider"):
                        route["model_provider"] = str(
                            override.get("model_provider") or override.get("provider") or ""
                        ).strip().lower()
                    override_fallback = normalize_route_backend_id(override.get("fallback_backend") or "") if override.get("fallback_backend") else ""
                    if override_fallback and not is_ide_backend(override_fallback):
                        route["fallback_backend"] = "pi" if override_fallback == "kilocode" else normalize_backend_id(override_fallback)
                        route["fallback_model"] = str(override.get("fallback_model") or "auto").strip() or "auto"
                        route.pop("fallback_model_provider", None)
                        if override.get("fallback_model_provider") or override.get("fallback_provider"):
                            route["fallback_model_provider"] = str(
                                override.get("fallback_model_provider") or override.get("fallback_provider") or ""
                            ).strip().lower()
                        elif override_fallback == "kilocode":
                            route["fallback_model_provider"] = "kilocode"
                    if route.get("backend") == "codex":
                        if override.get("codex_reasoning_effort"):
                            route["codex_reasoning_effort"] = str(override["codex_reasoning_effort"]).strip()
                        if override.get("codex_service_tier"):
                            route["codex_service_tier"] = str(override["codex_service_tier"]).strip()
        except Exception:
            import logging

            logging.getLogger(__name__).debug("Board complexity override ignored", exc_info=True)

    backend = route["backend"]
    model = route["model"]
    from distr.core.project_cli_backends.model_availability import model_is_unavailable
    from distr.core.kanban.tier_fallback import resolve_working_tier_route

    if model and model_is_unavailable(
        model, backend=backend, provider=route.get("model_provider"), transport="cli_harness"
    ):
        working = resolve_working_tier_route(level, settings)
        if working.get("backend") and working.get("model"):
            backend = working["backend"]
            model = working["model"]
            route["backend"] = backend
            route["model"] = model
            if working.get("model_provider"):
                route["model_provider"] = working["model_provider"]
            else:
                route.pop("model_provider", None)
    # Deterministic single configured harness: never rewrite on readiness miss.
    out: dict[str, str] = {"complexity": level, "backend": backend, "model": model}
    if route.get("tier_auto"):
        out["tier_auto"] = "1"
    if route.get("model_provider"):
        out["model_provider"] = route["model_provider"]
    # Pass the configured fallback through so callers (run coordination plan,
    # step executor failover, Development harness) can use it.
    if route.get("fallback_backend") and route.get("fallback_model"):
        out["fallback_backend"] = route["fallback_backend"]
        out["fallback_model"] = route["fallback_model"]
        if route.get("fallback_model_provider"):
            out["fallback_model_provider"] = route["fallback_model_provider"]
    if backend == "codex":
        out["codex_reasoning_effort"] = route.get("codex_reasoning_effort", "")
        out["codex_service_tier"] = route.get("codex_service_tier", "")
    return out
