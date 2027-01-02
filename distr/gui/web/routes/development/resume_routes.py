"""Startup resume notice, per-item cancel, and the auto-resume setting."""
from fastapi import Body, Depends
from fastapi.responses import JSONResponse

from distr.gui.web.security import require_internal_token_dependency


def register_routes(router, templates):
    @router.get("/workflows/studio/resume", dependencies=[Depends(require_internal_token_dependency)])
    async def resume_status():
        from distr.core.resume_recovery import auto_resume_enabled, last_resume_report

        report = last_resume_report()
        return {
            "auto_resume_enabled": auto_resume_enabled(),
            "notice": report.get("notice") or "",
            "resumed": report.get("resumed") or [],
            "declined": report.get("declined") or [],
        }

    @router.post("/workflows/studio/resume/settings", dependencies=[Depends(require_internal_token_dependency)])
    async def resume_settings(data: dict = Body(default={})):
        from distr.core.resume_recovery import auto_resume_enabled, set_auto_resume_enabled

        if "auto_resume_enabled" not in data:
            return JSONResponse({"detail": "auto_resume_enabled is required"}, status_code=422)
        set_auto_resume_enabled(bool(data.get("auto_resume_enabled")))
        return {"auto_resume_enabled": auto_resume_enabled()}

    @router.post("/workflows/studio/resume/cancel", dependencies=[Depends(require_internal_token_dependency)])
    async def resume_cancel(data: dict = Body(default={})):
        from distr.core.resume_recovery import cancel_resume_item

        kind = str(data.get("kind") or "")
        unit_id = data.get("unit_id")
        if not kind or unit_id in (None, ""):
            return JSONResponse({"detail": "kind and unit_id are required"}, status_code=422)
        return cancel_resume_item(kind, unit_id, reason=str(data.get("reason") or "cancelled by user"))
