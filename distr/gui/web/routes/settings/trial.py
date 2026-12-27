"""Trial status & graduation routes — /trial/status, /trial/dismiss."""

from __future__ import annotations

from fastapi.responses import JSONResponse

from ._shared import route_handler


def register_routes(router, templates):

    @router.get("/trial/status")
    @route_handler("trial status")
    async def get_trial_status():
        """Return current Tensology instant-trial countdown state, or inactive."""
        from distr.core.settings import load_settings_from_db
        from distr.core.trial_proxy import is_trial_token, load_trial_session

        settings = load_settings_from_db() or {}
        has_personal_key = any(
            bool((settings.get(k) or "").strip()) and not is_trial_token(settings.get(k))
            for k in ("openrouter_key", "openai_key", "anthropic_key", "groq_key")
        )
        if has_personal_key or not settings.get("trial_mode"):
            return JSONResponse({"trial_mode": False, "active": False, "expired": False, "remaining_seconds": 0})

        session = load_trial_session()
        if session is None:
            return JSONResponse({"trial_mode": False, "active": False, "expired": False, "remaining_seconds": 0})
        return JSONResponse({"trial_mode": True, **session.to_status_dict()})

    @router.post("/trial/dismiss")
    @route_handler("dismiss trial")
    async def dismiss_trial():
        """Disable trial mode banner once user switches to own keys or local models."""
        from distr.core.trial_proxy import clear_trial_session
        from distr.core.utils import save_settings_to_db

        clear_trial_session()
        save_settings_to_db({"trial_mode": False})
        return JSONResponse({"ok": True})
