"""Incoming support routes: proposal auto-accept settings, intake inbox, source reply drafts."""
from __future__ import annotations

import asyncio
import json
import logging

from fastapi import Query, Request
from fastapi.responses import JSONResponse

from distr.gui.web.pagination import clamp_limit

logger = logging.getLogger(__name__)


def register_incoming_support_routes(router, templates=None):
    @router.put("/workflows/studio/incoming/proposals/auto-accept")
    async def set_proposal_auto_accept(request: Request):
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"error": "A JSON setting is required"}, status_code=422)
        if not isinstance(body, dict):
            return JSONResponse({"error": "A JSON setting is required"}, status_code=422)
        if "enabled" in body and type(body.get("enabled")) is not bool:
            return JSONResponse({"error": "enabled must be true or false"}, status_code=422)
        if "projects" in body and not isinstance(body.get("projects"), list):
            return JSONResponse({"error": "projects must be a list"}, status_code=422)
        if "enabled" not in body and "projects" not in body:
            return JSONResponse({"error": "enabled must be true or false"}, status_code=422)
        from distr.core.db import Settings, get_session

        with get_session() as db:
            settings = db.query(Settings).first()
            if settings is None:
                settings = Settings()
                db.add(settings)
            if "enabled" in body:
                settings.incoming_proposals_auto_accept = body["enabled"]
            if "projects" in body:
                cleaned = []
                for value in body.get("projects") or []:
                    if isinstance(value, bool):
                        continue
                    if isinstance(value, int) and value > 0:
                        item = value
                    elif isinstance(value, str) and value.strip():
                        text = value.strip()
                        item = int(text) if text.isdigit() else text[:120]
                    else:
                        continue
                    if item not in cleaned:
                        cleaned.append(item)
                settings.incoming_proposals_auto_accept_projects = json.dumps(cleaned, ensure_ascii=False)
            db.commit()
            auto_value = bool(settings.incoming_proposals_auto_accept)
        from distr.core.incoming.proposals import invalidate_proposals_list_cache

        invalidate_proposals_list_cache()
        response = {"auto_accept": auto_value}
        if "projects" in body:
            response["auto_accept_projects"] = cleaned
        return JSONResponse(response)

    @router.get("/workflows/intake/inbox")
    async def workflow_intake_inbox(limit: int = 40):
        """Mission Control inbox for channel WorkIntake decisions."""
        try:
            from distr.core.work_intake import get_work_intake_service

            items = await asyncio.to_thread(get_work_intake_service().list_inbox, limit=clamp_limit(limit, default=40))
            return JSONResponse({"items": items})
        except Exception as e:
            logger.error("Workflow intake inbox failed: %s", e, exc_info=True)
            return JSONResponse({"detail": str(e)}, status_code=500)

    @router.get("/workflows/studio/incoming/source-replies")
    async def workflow_studio_incoming_source_replies(
        source_key: str = Query(min_length=3, max_length=255),
    ):
        """Reply drafts attached to one Incoming conversation (draft-only visibility)."""
        try:
            from distr.core.incoming.source_reply import drafts_for_source

            drafts = await asyncio.to_thread(drafts_for_source, source_key)
            return JSONResponse({"drafts": drafts}, headers={"Cache-Control": "no-store"})
        except Exception as e:
            logger.error("Incoming source reply drafts load failed: %s", e, exc_info=True)
            return JSONResponse({"drafts": [], "detail": str(e)}, status_code=500)
