"""60-second First Magic Moment onboarding practice endpoints."""

from __future__ import annotations

from fastapi import Request
from fastapi.responses import JSONResponse

from distr.core.onboarding_state import (
    MAGIC_MOMENT_STEPS,
    load_onboarding_state,
    magic_moment_status,
    save_onboarding_state,
)

_VALID_STEP_IDS = {step["id"] for step in MAGIC_MOMENT_STEPS}


def register_routes(router, templates) -> None:
    del templates

    @router.get("/onboarding/magic-moment")
    async def get_magic_moment():
        state = load_onboarding_state()
        return JSONResponse({"status": "ok", **magic_moment_status(state)})

    @router.post("/onboarding/magic-moment/step")
    async def mark_magic_moment_step(request: Request):
        try:
            body = await request.json()
        except Exception:
            body = {}
        step_id = str((body or {}).get("step") or "").strip()
        if step_id not in _VALID_STEP_IDS:
            return JSONResponse({"status": "error", "detail": f"Unknown step: {step_id}"}, status_code=400)
        state = load_onboarding_state()
        state.practice_steps[step_id] = True
        if all(state.practice_steps.get(sid) for sid in _VALID_STEP_IDS):
            state.practice_completed = True
            state.advance_to("done")
        save_onboarding_state(state)
        return JSONResponse({"status": "ok", **magic_moment_status(state)})

    @router.post("/onboarding/magic-moment/complete")
    async def complete_magic_moment(request: Request):
        try:
            body = await request.json()
        except Exception:
            body = {}
        state = load_onboarding_state()
        state.practice_completed = True
        if not bool((body or {}).get("skipped", False)):
            for sid in _VALID_STEP_IDS:
                state.practice_steps[sid] = True
        state.advance_to("done")
        save_onboarding_state(state)
        return JSONResponse({"status": "ok", **magic_moment_status(state)})
