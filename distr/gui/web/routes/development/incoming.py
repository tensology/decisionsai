"""Incoming HTTP boundary. Existing URLs remain compatible."""
from fastapi import Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, Field
from typing import Literal
import asyncio
import re
from pathlib import Path
import logging

from .review_document import development_review_document
from distr.gui.web.pagination import clamp_limit


def _inline_content_disposition(name: str) -> str:
    """Inline disposition with an ASCII fallback plus RFC 5987 filename* for non-ASCII names."""
    from urllib.parse import quote

    clean = "".join(ch for ch in str(name or "") if ch >= " " and ch not in '"\\\x7f') or "attachment"
    fallback = clean.encode("ascii", "ignore").decode("ascii").strip() or "attachment"
    if fallback == clean:
        return f'inline; filename="{clean}"'
    return f"inline; filename=\"{fallback}\"; filename*=UTF-8''{quote(clean, safe='')}"


def _preview_filename(resolved_name: str, filename_hint: str) -> str:
    """Provider name unless it is the generic default; then the link's filename (basename only)."""
    resolved = str(resolved_name or "").strip()
    if resolved.lower() in {"", "attachment"}:
        resolved = str(filename_hint or "").strip()
    return Path(resolved or "attachment").name.replace('"', "") or "attachment"

logger = logging.getLogger(__name__)
PROPOSAL_READ_TIMEOUT_SECONDS = 60


class MailProjectLinkRequest(BaseModel):
    source: Literal["gmail", "mailshot"]
    thread_id: str = Field(min_length=1, max_length=255)
    message_id: str = Field(min_length=1, max_length=255)
    project_id: int = Field(strict=True, gt=0)
    remove: bool = Field(default=False, strict=True)


def proposal_review_document() -> str:
    """Assemble the same checked-in Development UI for an opaque-origin frame."""
    return development_review_document(
        "Development proposal review", styles=("incoming/styles.css",),
        scripts=(
            "shared/ticket-modal.js",
            "incoming/sorting.js",
            "incoming/attachments.js",
            "incoming/email-sanitize.js",
            "incoming/file-preview.js",
            "incoming/dismissed.js",
            "incoming/proactive.js",
            "incoming/index.js",
            "incoming/review-frame.js",
        ), media=True,
    )


def register_routes(router, templates):
    from .incoming_support_routes import register_incoming_support_routes

    register_incoming_support_routes(router, templates)
    @router.get("/workflows/studio/incoming/proposals/review-surface")
    async def workflow_studio_proposal_review_surface():
        return JSONResponse({"version": 1, "document": await asyncio.to_thread(proposal_review_document)},
                            headers={"Cache-Control": "no-store"})

    @router.get("/workflows/studio/incoming")
    async def workflow_studio_incoming(limit: int = 100, refresh: int = 0):
        """Unified channel messages and board links for Development."""
        try:
            from distr.core.incoming.service import list_development_incoming

            kwargs = {"limit": clamp_limit(limit, default=100)}
            if refresh:
                kwargs["force"] = True
            return JSONResponse(await asyncio.to_thread(list_development_incoming, **kwargs))
        except Exception as e:
            logger.error("Development incoming load failed: %s", e, exc_info=True)
            return JSONResponse({"detail": str(e)}, status_code=500)


    @router.get("/development/incoming/proposals", summary="List incoming proposals")
    @router.get("/workflows/studio/incoming/proposals", include_in_schema=False)
    async def workflow_studio_incoming_proposals(limit: int = 100, refresh: int = 0):
        """Incoming proposals: Tensology (canonical) reconciled with local channel candidates.

        Cached in-process; pass refresh=1 (Resync) to rebuild from Tensology/local sources.
        """
        try:
            from distr.core.incoming.proposals import incoming_merge_recovery, list_incoming_proposals, proposal_review_key
            from distr.core.incoming.source_context import scope_whatsapp_proposal

            payload = await asyncio.to_thread(
                list_incoming_proposals, limit=clamp_limit(limit, default=100), force=bool(refresh),
            )
            payload = await asyncio.to_thread(incoming_merge_recovery, payload)
            return JSONResponse({
                **payload,
                "proposals": [{**scope_whatsapp_proposal(row), "review_key": proposal_review_key(row)}
                              for row in payload.get("proposals") or []],
            })
        except Exception as e:
            logger.error("Incoming proposals load failed: %s", e, exc_info=True)
            return JSONResponse({"proposals": [], "counts": {}, "error": str(e)}, status_code=500)

    @router.get("/workflows/studio/incoming/proposals/review")
    async def workflow_studio_proposal_review(review_key: str = Query(pattern=r"^[a-f0-9]{64}$")):
        from distr.core.incoming.proposals import resolve_proposal_review

        return JSONResponse(await asyncio.to_thread(resolve_proposal_review, review_key))

    @router.get("/workflows/studio/incoming/proposals/local-review")
    async def workflow_studio_local_proposal_imports():
        from distr.core.incoming.proposal_sync import review_local_imports
        from distr.core.tensology_client import TensologyApiError

        try:
            return JSONResponse({"proposals": await asyncio.to_thread(review_local_imports)},
                                headers={"Cache-Control": "no-store"})
        except (ValueError, TensologyApiError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)

    @router.post("/workflows/studio/incoming/proposals/local-review")
    async def workflow_studio_import_local_proposal(request: Request):
        from distr.core.incoming.proposal_sync import import_reviewed_local_proposal
        from distr.core.tensology_client import TensologyApiError

        try:
            body = await request.json()
            if not isinstance(body, dict) or not all(isinstance(body.get(field), str) for field in ("key", "revision")):
                return JSONResponse({"error": "Review a saved proposal before importing it."}, status_code=400)
            result = await asyncio.to_thread(import_reviewed_local_proposal, body["key"], body["revision"])
            return JSONResponse(result)
        except (ValueError, TensologyApiError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)

    @router.get("/workflows/studio/incoming/proposals/source")
    async def workflow_studio_proposal_source(
        review_key: str = Query(pattern=r"^[a-f0-9]{64}$"),
        chat_id: int | None = Query(default=None, gt=0),
        source_key: str | None = Query(default=None, pattern=r"^[a-f0-9]{32}$"),
    ):
        from distr.core.incoming.proposals import resolve_proposal_review
        from distr.core.incoming.proposal_conversation import read_proposal_conversation

        def read():
            if chat_id is not None:
                resolved = resolve_proposal_review(review_key, submitted_only=True)
                if resolved.get("status") == "thread" and resolved.get("chat_id") == chat_id and resolved.get("proposal"):
                    return read_proposal_conversation(resolved["proposal"], source_key)
                raise LookupError("The original proposal source is no longer linked to this thread.")
            resolved = resolve_proposal_review(review_key)
            if resolved["status"] == "unconfirmed":
                raise RuntimeError("The proposal could not be checked.")
            if resolved["status"] != "proposal":
                raise LookupError("The linked proposal is no longer available. Reopen it before viewing its source.")
            return read_proposal_conversation(resolved["proposal"], source_key)

        try:
            return JSONResponse(await asyncio.to_thread(read), headers={"Cache-Control": "no-store"})
        except LookupError as error:
            return JSONResponse({"detail": str(error)}, status_code=404)
        except Exception:
            logger.exception("Could not read the proposal conversation")
            return JSONResponse({"detail": "The original conversation could not be checked. Try again."}, status_code=503)

    @router.get("/workflows/studio/incoming/whatsapp/history")
    async def incoming_whatsapp_history(
        thread_id: str = Query(min_length=1, max_length=255),
        before_id: int = Query(default=0, ge=0),
        limit: int = Query(default=40, ge=1, le=100),
    ):
        from distr.core.incoming.service import list_whatsapp_history

        try:
            return await asyncio.to_thread(list_whatsapp_history, thread_id, before_id, limit)
        except LookupError as error:
            return JSONResponse({"error": str(error)}, status_code=404)


    @router.api_route('/workflows/studio/incoming/check', methods=['GET', 'POST'])
    async def workflow_studio_check_incoming(request: Request):
        from distr.core.incoming.mail_check import mail_check_status, start_mail_check
        from distr.core.tensology_client import TensologyApiError, configured_tensology_client
        import uuid
        sources = ['whatsapp', 'gmail', 'mailshot']
        specific_check = False
        if request.method == 'POST' and await request.body():
            try:
                body = await request.json()
                if not isinstance(body, dict):
                    raise ValueError()
                if 'sources' in body:
                    requested = body['sources']
                    if not isinstance(requested, list) or not requested or any(item not in sources for item in requested):
                        raise ValueError()
                    sources = list(dict.fromkeys(requested))
                    specific_check = True
            except ValueError:
                return JSONResponse({'success': False, 'error': 'Choose only supported incoming sources.'}, status_code=400)

        local_status = None
        if request.method == 'POST':
            # Local linked conversations are checked even when Tensology is the
            # canonical proposal store; its check may skip conversations it cannot
            # classify. Local candidates are reconciled/uploaded afterwards.
            try:
                started = await asyncio.to_thread(start_mail_check)
                local_status = started if isinstance(started, dict) and started else {}
            except Exception:
                logger.exception('Could not start local incoming proposal check')
                local_status = {'source_state': 'failed', 'recalibration': {'updated': 0}}

        def _with_local(payload):
            result = dict(payload) if isinstance(payload, dict) else {}
            checks = dict(result.get('checks') or {})
            if request.method == 'POST':
                if local_status is not None:
                    checks['local_mail'] = local_status
            else:
                current = mail_check_status()
                if current:
                    checks['local_mail'] = current
            result['checks'] = checks
            return result

        try:
            client = configured_tensology_client(source='incoming-manual-check')
        except TensologyApiError as exc:
            if exc.code == 'not_configured' and not specific_check:
                if request.method == 'POST':
                    return JSONResponse({'success': True, 'checks': {
                        'local_mail': local_status or {}, 'tensology': {'source_state': 'failed'},
                    }})
                local = mail_check_status()
                if local:
                    return JSONResponse({'success': True, 'checks': {
                        'local_mail': local, 'tensology': {'source_state': 'failed'},
                    }})
            client = None
        except Exception:
            logger.exception('Could not load the Tensology Incoming connection')
            client = None
        try:
            if client is None:
                return JSONResponse({'success': False, 'error': 'Tensology source checking is unavailable.'}, status_code=503)
            if request.method == 'POST':
                result = await asyncio.to_thread(client.post, 'incoming/check',
                    {'sources': sources}, idempotency_key='incoming-check-' + uuid.uuid4().hex)
            else:
                result = await asyncio.to_thread(client.get, 'incoming/check')
            return JSONResponse(_with_local({'success': True, **result}))
        except Exception:
            return JSONResponse({'success': False, 'error': 'Tensology source checking is unavailable.'}, status_code=503)

    @router.put("/workflows/studio/incoming/mail/project")
    async def workflow_studio_link_mail_project(body: MailProjectLinkRequest):
        from distr.core.incoming.project_links import set_mail_project_link

        try:
            return await asyncio.to_thread(
                set_mail_project_link, body.source, body.thread_id, body.message_id, body.project_id,
                remove=body.remove,
            )
        except ValueError as error:
            return JSONResponse({"error": str(error)}, status_code=422)

        except Exception as error:
            from distr.core.tensology_client import TensologyApiError
            if isinstance(error, TensologyApiError) and error.status == 409:
                return JSONResponse({"error": str(error)}, status_code=409)
            return JSONResponse({"error": "The project assignment could not be synchronized with Tensology. Refresh and try again."}, status_code=503)


    @router.get("/workflows/studio/incoming/proposals/attachment")
    async def workflow_studio_proposal_attachment(path: str = ""):
        """Serve a Tensology proposal attachment from managed local cache (download once)."""
        try:
            from distr.core.incoming.media import cached_tensology_attachment_file

            cached, mime = await asyncio.to_thread(cached_tensology_attachment_file, path)
            headers = {"Cache-Control": "private, max-age=600", "X-Content-Type-Options": "nosniff"}
            if mime == 'application/octet-stream':
                headers['Content-Disposition'] = 'attachment'
            return FileResponse(cached, media_type=mime, headers=headers)
        except ValueError as e:
            logger.warning("Proposal attachment rejected: %s", e)
            return JSONResponse({"success": False, "error": str(e)}, status_code=404)
        except Exception as e:
            # Upstream provider/download failures must surface in the UI, not as a silent blank.
            logger.warning("Proposal attachment fetch failed: %s", e)
            return JSONResponse({"success": False, "error": str(e)}, status_code=502)

    @router.post("/workflows/studio/incoming/proposals/files/ensure")
    async def workflow_studio_proposal_files_ensure(request: Request):
        """Download/store proposal files once and return public URLs + any download errors."""
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"success": False, "error": "A proposal is required."}, status_code=422)
        body = body if isinstance(body, dict) else {}
        proposal = body.get("proposal")
        review_key = body.get("review_key")
        if review_key is not None:
            if not isinstance(review_key, str) or not re.fullmatch(r"[a-f0-9]{64}", review_key):
                return JSONResponse({"error": "The proposal link is invalid."}, status_code=422)
            from distr.core.incoming.proposals import resolve_proposal_review

            resolved = await asyncio.to_thread(resolve_proposal_review, review_key)
            if resolved["status"] != "proposal":
                status = 503 if resolved["status"] == "unconfirmed" else 409
                return JSONResponse({"error": "The linked proposal could not be confirmed. Reopen it before preparing attachments."}, status_code=status)
            proposal = resolved["proposal"]
        if not isinstance(proposal, dict):
            return JSONResponse({"success": False, "error": "A proposal is required."}, status_code=422)
        try:
            from distr.core.incoming.media import ensure_proposal_attachments, public_managed_attachments

            def _run():
                project_id = proposal.get("project_id")
                result = ensure_proposal_attachments(
                    proposal,
                    int(project_id) if project_id else None,
                    strict=False,
                )
                scope = {"proposal_id": str(proposal.get("id") or ""), "review_key": review_key or ""}
                public = public_managed_attachments(result["attachments"], **scope)
                failures = public_managed_attachments(result["failures"], **scope)
                return {"attachments": public, "failures": failures}

            payload = await asyncio.to_thread(_run)
            return JSONResponse({"success": True, **payload})
        except Exception as e:
            logger.warning("Proposal files ensure failed: %s", e, exc_info=True)
            return JSONResponse({"success": False, "error": str(e)}, status_code=500)

    @router.get("/workflows/studio/incoming/proposals/files/{attachment_id}")
    async def workflow_studio_proposal_managed_file(
        attachment_id: str, proposal_id: str = "", review_key: str | None = Query(default=None, pattern=r"^[a-f0-9]{64}$"),
    ):
        """Serve a previously ensured managed proposal attachment by id."""
        # Prefer proposal from list cache; fall back to query body is not available on GET.
        try:
            from distr.core.incoming.media import resolve_proposal_managed_attachment
            from distr.core.incoming.proposals import list_incoming_proposals, resolve_proposal_review

            if review_key is not None:
                resolved = await asyncio.to_thread(resolve_proposal_review, review_key)
                if resolved["status"] != "proposal":
                    status = 503 if resolved["status"] == "unconfirmed" else 404
                    return JSONResponse({"error": "The linked proposal could not be confirmed. Reopen it before viewing attachments."}, status_code=status)
                current = resolved["proposal"]
            else:
                current = None

            def _run():
                if current is not None:
                    project_id = current.get("project_id")
                    return resolve_proposal_managed_attachment(current, attachment_id, int(project_id) if project_id else None)
                listing = list_incoming_proposals(refresh_local=False)
                proposal = next((row for row in listing.get("proposals") or [] if str(row.get("id")) == str(proposal_id)), None)
                if proposal is None and str(proposal_id).startswith("tensology:"):
                    # Dismissed/sent proposals are absent from Incoming list but may still have
                    # managed files or a Tensology work-request detail we can ensure from.
                    from distr.core.incoming.proposals import _from_tensology, _project_map
                    from distr.core.tensology_client import configured_tensology_client
                    wid = str(proposal_id).split(":", 1)[1]
                    client = configured_tensology_client(source="decisionsai-incoming-attachment")
                    detail = client.get(f"work-requests/{wid}")
                    proposal = _from_tensology(detail, _project_map())
                if proposal is None:
                    raise FileNotFoundError("The proposal is no longer available. Refresh Incoming.")
                path, record = resolve_proposal_managed_attachment(
                    proposal, attachment_id, int(proposal["project_id"]) if proposal.get("project_id") else None,
                )
                return path, record

            path, record = await asyncio.to_thread(_run)
            mime = str(record.get("mime_type") or "application/octet-stream")
            # Browsers accept audio/ogg; drop long parameter lists that break <audio>.
            media_type = mime.split(";", 1)[0].strip() or "application/octet-stream"
            if media_type == "audio/ogg" and "codecs=" in mime.lower():
                media_type = "audio/ogg"
            filename = Path(str(record.get("name") or path.name)).name
            headers = {
                "Cache-Control": "private, no-store" if review_key else "private, max-age=600",
                "X-Content-Type-Options": "nosniff",
            }
            if record.get("sha256"):
                headers["ETag"] = f'"{record["sha256"]}"'
            return FileResponse(
                path, media_type=media_type, headers=headers, filename=filename,
                content_disposition_type="attachment" if media_type == "application/octet-stream" else "inline",
            )
        except FileNotFoundError as e:
            return JSONResponse({"success": False, "error": str(e)}, status_code=404)
        except Exception as e:
            logger.warning("Managed proposal file serve failed: %s", e)
            return JSONResponse({"success": False, "error": str(e)}, status_code=502)



    @router.get("/workflows/studio/incoming/mail/attachment")
    async def workflow_studio_incoming_mail_attachment(
        message_id: str = "",
        attachment_id: str = "",
        content_id: str = "",
        provider: str = "",
        filename: str = "",
    ):
        """Serve a Gmail or Mailshot Incoming attachment/inline image for the mail reader.

        Session-auth only — no internal_token. Used for cid: rewrite and the
        fixed attachment bar previews. Mailshot uses the local tunnel; Gmail
        uses the connected Google Workspace account.
        """
        message_id = str(message_id or "").strip()
        attachment_id = str(attachment_id or "").strip()
        content_id = str(content_id or "").strip().strip("<>")
        provider_key = str(provider or "").strip().lower()
        filename_hint = str(filename or "").strip()
        if not provider_key and message_id.startswith("email-"):
            provider_key = "mailshot"
        if not message_id or (not attachment_id and not content_id):
            return JSONResponse({"success": False, "error": "message_id and attachment_id or content_id are required."}, status_code=422)
        try:
            if provider_key in {"mailshot", "tensology"}:
                if not attachment_id:
                    return JSONResponse({"success": False, "error": "attachment_id is required for Mailshot previews."}, status_code=422)
                from distr.core.incoming.mailshot_media import fetch_mailshot_attachment_bytes

                def _run_mailshot():
                    return fetch_mailshot_attachment_bytes(
                        message_id,
                        attachment_id,
                        filename_hint=filename_hint,
                    )

                data, mime, resolved_name = await asyncio.to_thread(_run_mailshot)
            else:
                from distr.core.agent.services.integrations.google_workspace import GoogleWorkspaceConnector

                def _run_gmail():
                    connector = GoogleWorkspaceConnector()
                    if not connector.is_connected():
                        raise FileNotFoundError("Connect Gmail in Settings to preview attachments.")
                    result = connector.fetch_email_attachment_bytes(
                        message_id,
                        attachment_id,
                        content_id=content_id,
                        filename_hint=filename_hint,
                    )
                    if not result:
                        raise FileNotFoundError("Attachment could not be loaded.")
                    return result

                data, mime, resolved_name = await asyncio.to_thread(_run_gmail)
            media_type = (mime or "application/octet-stream").split(";", 1)[0].strip() or "application/octet-stream"
            safe_name = _preview_filename(resolved_name, filename_hint)
            return Response(
                content=data,
                media_type=media_type,
                headers={
                    "Cache-Control": "private, max-age=600",
                    "Content-Disposition": _inline_content_disposition(safe_name),
                },
            )
        except FileNotFoundError as e:
            return JSONResponse({"success": False, "error": str(e)}, status_code=404)
        except Exception as e:
            logger.warning("Incoming mail attachment serve failed: %s", e)
            return JSONResponse({"success": False, "error": str(e)}, status_code=502)


    @router.put("/workflows/studio/incoming/proposals/details")
    async def workflow_studio_proposal_details(request: Request):
        try:
            body = await request.json()
            if not isinstance(body, dict) or not isinstance(body.get('proposal_id'), str) or not isinstance(body.get('message_ids'), list):
                raise ValueError('A proposal and exact source messages are required.')
            from distr.core.incoming.proposals import list_incoming_proposals, proposal_review_key, require_same_proposal_review
            from distr.core.incoming.proposal_sync import update_proposal
            listing = await asyncio.to_thread(list_incoming_proposals, refresh_local=False)
            proposal = next((row for row in listing['proposals'] if row['id'] == body['proposal_id']), None)
            if proposal is None:
                return JSONResponse({'error': 'The proposal is no longer available. Refresh Incoming.'}, status_code=404)
            if sorted(map(str, body['message_ids'])) != sorted(map(str, proposal.get('message_ids') or [])):
                return JSONResponse({'error': 'The source snapshot changed. Reload Incoming.'}, status_code=409)
            if 'reviewed_proposal' in body:
                if not isinstance(body['reviewed_proposal'], dict):
                    raise ValueError('Reopen the proposal before editing.')
                require_same_proposal_review(body['reviewed_proposal'], proposal)
            changes = {key: value for key, value in body.items()
                       if key not in {'proposal_id', 'message_ids', 'expected_updated_at', 'reviewed_proposal'}}
            updated = await asyncio.to_thread(update_proposal, proposal, changes, expected_updated_at=body.get('expected_updated_at'))
            return JSONResponse({'success': True, 'proposal': {**updated, 'review_key': proposal_review_key(updated)}})
        except ValueError as exc:
            return JSONResponse({'error': str(exc)}, status_code=409)
        except Exception as exc:
            from distr.core.tensology_client import TensologyApiError
            status_code = exc.status if isinstance(exc, TensologyApiError) and exc.status in {400, 403, 404, 409} else 502
            return JSONResponse({'error': str(exc)}, status_code=status_code)

    @router.put("/workflows/studio/incoming/proposals/project")
    async def workflow_studio_proposal_project(request: Request):
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({'error': 'A project assignment is required.'}, status_code=422)
        if (not isinstance(body, dict) or not isinstance(body.get('proposal_id'), str)
                or type(body.get('project_id')) is not int
                or not isinstance(body.get('message_ids'), list)):
            return JSONResponse({'error': 'A proposal and project are required.'}, status_code=422)
        from distr.core.incoming.proposals import (
            ProposalReviewChanged, list_incoming_proposals, proposal_review_key,
            reassign_proposal_project, require_same_proposal_review,
        )

        listing = await asyncio.to_thread(list_incoming_proposals, refresh_local=False)
        proposal = next((row for row in listing['proposals'] if row['id'] == body['proposal_id']), None)
        if proposal is None:
            return JSONResponse({'error': 'The proposal is no longer available. Refresh Incoming.'}, status_code=404)
        if body.get('expected_updated_at') is not None and body['expected_updated_at'] != proposal.get('updated_at'):
            return JSONResponse({'error': 'The proposal changed. Reload Incoming before saving.'}, status_code=409)
        if sorted(str(v) for v in body['message_ids']) != sorted(str(v) for v in proposal.get('message_ids', [])):
            return JSONResponse({'error': 'The proposal has changed. Refresh Incoming before changing its project.'}, status_code=409)
        try:
            if 'reviewed_proposal' in body:
                if not isinstance(body['reviewed_proposal'], dict):
                    return JSONResponse({'error': 'Reopen the proposal before editing.'}, status_code=422)
                require_same_proposal_review(body['reviewed_proposal'], proposal)
            updated = await asyncio.to_thread(reassign_proposal_project, proposal, body['project_id'])
        except ProposalReviewChanged as exc:
            return JSONResponse({'error': str(exc)}, status_code=409)
        except ValueError as exc:
            return JSONResponse({'error': str(exc)}, status_code=422)
        return JSONResponse({'success': True, 'proposal': {**updated, 'review_key': proposal_review_key(updated)}})


    @router.post("/workflows/studio/incoming/proposals/merge/{chat_id}/resume")
    async def workflow_studio_resume_proposal_merge(chat_id: int, request: Request):
        from distr.core.incoming.proposals import proposal_review_key, resume_proposal_merge

        try:
            body = await request.json()
        except ValueError:
            body = None
        merge_key = body.get("merge_key") if isinstance(body, dict) else None
        if not isinstance(merge_key, str) or not re.fullmatch(r"merge:[a-f0-9]{64}", merge_key):
            return JSONResponse({"error": "The saved merge reference is invalid."}, status_code=422)
        try:
            result = await asyncio.to_thread(resume_proposal_merge, chat_id, merge_key)
        except LookupError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        except Exception:
            logger.warning("Could not resume Incoming merge %s", chat_id, exc_info=True)
            return JSONResponse({"error": "The merge could not resume. Try again."}, status_code=503)
        return JSONResponse({"success": True, "chat_id": result["chat_id"],
                             "review_key": proposal_review_key(result["merged"]),
                             "failed_attachments": result.get("failed_attachments", [])})

    @router.post("/workflows/studio/incoming/proposals/merge")
    async def workflow_studio_proposal_merge(request: Request):
        """Rebuild two same-project proposals into one ticket (AI merge)."""
        from distr.core.incoming.proposals import (
            merge_proposals, merge_retry_reference, proposal_review_key, resume_mixed_proposal_merge,
            retry_upstream_proposal_merge,
        )

        try:
            body = await request.json()
        except Exception:
            body = {}
        first = (body or {}).get("first") if isinstance(body, dict) else None
        second = (body or {}).get("second") if isinstance(body, dict) else None
        retry = merge_retry_reference(body.get("retry")) if isinstance(body, dict) else None
        local_recovery = body.get("local_recovery") if isinstance(body, dict) else None
        if isinstance(body, dict) and "retry" in body and not retry:
            return JSONResponse({"success": False, "error": "The saved merge reference is invalid."}, status_code=422)
        if isinstance(body, dict) and "local_recovery" in body and (
                not isinstance(local_recovery, str) or not re.fullmatch(r"merge:[a-f0-9]{64}", local_recovery) or retry):
            return JSONResponse({"success": False, "error": "The saved merge reference is invalid."}, status_code=422)
        if not (retry or local_recovery) and not (isinstance(first, dict) and isinstance(second, dict)):
            return JSONResponse({"success": False, "error": "Two proposals are required."}, status_code=422)
        if not (retry or local_recovery) and (not first.get("project_id") or str(first.get("project_id")) != str(second.get("project_id"))):
            return JSONResponse(
                {"success": False, "error": "Only proposals on the same project can be merged."},
                status_code=422,
            )
        try:
            if retry or local_recovery:
                result = (await asyncio.to_thread(resume_mixed_proposal_merge, local_recovery) if local_recovery
                          else await asyncio.to_thread(retry_upstream_proposal_merge, retry))
                return JSONResponse({"success": True, "chat_id": result["chat_id"],
                                     "review_key": proposal_review_key(result["merged"]),
                                     "failed_attachments": result.get("failed_attachments", [])})
            result = await asyncio.to_thread(merge_proposals, first, second)
            return JSONResponse({"success": True, **result})
        except LookupError as exc:
            return JSONResponse({"success": False, "error": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"success": False, "error": str(exc)}, status_code=409)
        except Exception as e:
            from distr.core.tensology_client import TensologyApiError

            if isinstance(e, TensologyApiError) and e.status == 409:
                return JSONResponse({"success": False, "error": str(e)}, status_code=409)
            logger.error("Proposal merge failed: %s", e, exc_info=True)
            return JSONResponse({"success": False, "error": str(e)}, status_code=500)


    @router.post("/workflows/studio/incoming/proposals/thread")
    async def workflow_studio_proposal_thread(request: Request):
        """Push an Incoming proposal into a Development thread."""
        try:
            body = await request.json()
        except Exception:
            body = {}
        proposal = (body or {}).get("proposal") if isinstance(body, dict) else None
        if not isinstance(proposal, dict) or not str(proposal.get("title") or "").strip():
            return JSONResponse({"success": False, "error": "A proposal with a title is required."}, status_code=422)
        from distr.core.incoming.proposals import (
            MergeHandoffPending, ProposalReviewChanged, ReviewedMergeAttachmentUnavailable, create_proposal_thread,
            proposal_thread_attachment_report, require_same_proposal_review, resolve_proposal_review,
        )

        try:

            review_key = body.get("review_key")
            if review_key is not None:
                if not isinstance(review_key, str) or not re.fullmatch(r"[a-f0-9]{64}", review_key):
                    return JSONResponse({"error": "The proposal link is invalid."}, status_code=422)
                resolved = await asyncio.to_thread(resolve_proposal_review, review_key)
                if resolved["status"] == "thread":
                    report = await asyncio.to_thread(proposal_thread_attachment_report, resolved["chat_id"])
                    return JSONResponse({"success": True, "chat_id": resolved["chat_id"], **report})
                if resolved["status"] != "proposal":
                    status = 503 if resolved["status"] == "unconfirmed" else 409
                    return JSONResponse({"error": "The linked proposal could not be confirmed. Reopen the link before starting work."}, status_code=status)
                current = resolved["proposal"]
                require_same_proposal_review(proposal, current)
                proposal = current

            chat_id = await asyncio.to_thread(create_proposal_thread, proposal, start_work=True,
                                              **({"require_review": True} if review_key is not None else {}))
            # Report files that were unavailable during initial preparation.
            report = await asyncio.to_thread(proposal_thread_attachment_report, chat_id)
            return JSONResponse({"success": True, "chat_id": chat_id, **report})
        except ProposalReviewChanged as exc:
            return JSONResponse({"success": False, "code": "proposal_review_changed", "error": str(exc)}, status_code=409)
        except MergeHandoffPending as exc:
            return JSONResponse({"success": False, "error": str(exc)}, status_code=409)
        except ReviewedMergeAttachmentUnavailable as exc:
            return JSONResponse({"success": False, "code": "proposal_attachment_unavailable", "error": str(exc)}, status_code=409)
        except Exception as e:
            logger.error("Proposal thread creation failed: %s", e, exc_info=True)
            return JSONResponse({"success": False, "error": str(e)}, status_code=500)


    @router.post("/workflows/studio/incoming/proposals/read")
    async def workflow_studio_proposal_read(request: Request):
        """Read an Incoming proposal aloud: LLM spoken summary + oracle direct TTS."""
        try:
            body = await request.json()
        except Exception:
            body = {}
        body = body if isinstance(body, dict) else {}
        text = body.get("text")
        if not isinstance(text, str):
            return JSONResponse({"success": False, "error": "Text to read must be a string."}, status_code=422)
        text = text.strip()
        if not text:
            return JSONResponse({"success": False, "error": "Text to read is required."}, status_code=422)
        proposal_id = body.get("proposal_id")
        title = str(body.get("title") or "").strip()
        # Phone read-aloud asks with remote_device=true: stream to the remote app
        # only — never play it on the desktop. The desktop web UI reads locally.
        remote_device = bool(body.get("remote_device"))

        from distr.core import read_response as rr
        from distr.core.settings import load_settings_from_db
        from distr.core.chat import ChatService

        if len(text) > rr.MAX_INPUT_CHARS:
            return JSONResponse({"success": False, "error": "This proposal is too long to read aloud."}, status_code=413)
        try:
            # Capture the originating Oracle chat before waiting on the model.
            current = ChatService.get_current_chat_id()
            settings = load_settings_from_db()
            spoken, provider, model = await asyncio.wait_for(
                asyncio.to_thread(rr.generate_spoken_text, text, settings),
                timeout=PROPOSAL_READ_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            return JSONResponse({"success": False, "error": "Preparing speech timed out. Please try again."}, status_code=504)
        except Exception as e:
            logger.warning("Proposal read-aloud generation failed: %s", e)
            return JSONResponse({"success": False, "error": "Could not prepare the spoken version."}, status_code=502)

        if await request.is_disconnected():
            return JSONResponse({"success": False, "error": "The read request was cancelled."}, status_code=499)
        remote_streamed = False
        if remote_device:
            try:
                from distr.core.integrations.telegram.remote_tts_delivery import (
                    enqueue_remote_tts_delivery, is_remote_delivery_available,
                )
                from distr.core.kanban.ticket_workflow_engagement import _telegram_manager_from_app

                if is_remote_delivery_available(_telegram_manager_from_app()):
                    remote_streamed = bool(enqueue_remote_tts_delivery(
                        spoken,
                        data={
                            "mode": "proactive",
                            "source_command": "proposal_read",
                            "proposal_id": proposal_id,
                            "title": title,
                        },
                    ))
            except Exception:
                logger.warning("Proposal remote read delivery failed", exc_info=True)
            if not remote_streamed:
                return JSONResponse({"success": False, "error": "Could not play this on the remote app. Check the remote is connected and try again."}, status_code=503)
            spoken_ok = True
        else:
            try:
                spoken_ok = bool(rr.speak_spoken_text(spoken))
            except Exception:
                logger.warning("Proposal speech dispatch failed", exc_info=True)
                spoken_ok = False
            if not spoken_ok:
                return JSONResponse({"success": False, "error": "Speech is unavailable. Check that the Oracle is running and try again."}, status_code=503)
        note_id = None
        if spoken_ok:
            try:
                from distr.core.db import get_session

                with get_session() as session:
                    note_id = rr.add_oracle_context_note_for_proposal(
                        session, spoken,
                        proposal_id=proposal_id, title=title, current_chat_id=current,
                    )
            except Exception as e:
                logger.warning("Proposal oracle context note failed: %s", e)
        return JSONResponse({
            "success": True,
            "spoken_text": spoken,
            "provider": provider,
            "model": model,
            "oracle_note_row_id": note_id,
            "remote_streamed": remote_streamed,
        })


    @router.post("/workflows/studio/incoming/proposals/dismiss")
    async def workflow_studio_proposal_dismiss(request: Request):
        """Dismiss an Incoming proposal (clears it on Tensology too when it exists there)."""
        try:
            body = await request.json()
        except Exception:
            body = {}
        proposal = (body or {}).get("proposal") if isinstance(body, dict) else None
        if not isinstance(proposal, dict):
            return JSONResponse({"success": False, "error": "A proposal is required."}, status_code=422)
        try:
            from distr.core.incoming.proposals import dismiss_proposal

            from distr.core.incoming.proposals import dismissal_receipt_keys

            dismissed = await asyncio.to_thread(dismiss_proposal, proposal)
            receipt_keys = dismissal_receipt_keys(proposal)
            return JSONResponse({
                "success": True, "dismissed": dismissed,
                "key": receipt_keys[0], "receipt_keys": receipt_keys,
                "upstream_dismissed": any(k.startswith("tensology:") for k in receipt_keys),
            })
        except ValueError as exc:
            return JSONResponse({"success": False, "error": str(exc)}, status_code=409)
        except Exception as e:
            logger.error("Proposal dismiss failed: %s", e, exc_info=True)
            return JSONResponse({"success": False, "error": str(e)}, status_code=500)

    @router.post("/workflows/studio/incoming/proposals/restore")
    async def workflow_studio_proposal_restore(request: Request):
        """Undo a dismissal: delete the local receipt(s). Never calls Tensology."""
        try:
            body = await request.json()
        except Exception:
            body = {}
        key = str((body or {}).get("key") or "").strip() if isinstance(body, dict) else ""
        if not key:
            return JSONResponse({"success": False, "error": "A dismissal key is required."}, status_code=422)
        try:
            from distr.core.incoming.proposals import undismiss_proposal

            result = await asyncio.to_thread(undismiss_proposal, key)
            return JSONResponse({"success": True, **result})
        except ValueError as exc:
            return JSONResponse({"success": False, "error": str(exc)}, status_code=409)
        except Exception as e:
            logger.error("Proposal restore failed: %s", e, exc_info=True)
            return JSONResponse({"success": False, "error": str(e)}, status_code=500)

    @router.delete("/workflows/studio/incoming/proposals/dismissed")
    async def workflow_studio_hide_dismissed_proposal(request: Request):
        try:
            body = await request.json()
        except ValueError:
            body = {}
        key = str(body.get('key') or '').strip() if isinstance(body, dict) else ''
        if not key:
            return JSONResponse({'success':False, 'error':'A dismissal key is required.'}, status_code=422)
        try:
            from distr.core.incoming.proposals import hide_dismissed_proposal
            result = await asyncio.to_thread(hide_dismissed_proposal, key)
            return JSONResponse({'success':True, **result})
        except Exception:
            logger.exception('Dismissal history hide failed')
            return JSONResponse({'success':False, 'error':'Could not remove the entry from history.'}, status_code=500)

    @router.get("/workflows/studio/incoming/proposals/dismissed")
    async def workflow_studio_proposals_dismissed(limit: int = 20):
        """Recently dismissed proposals (titles only when still cached in memory)."""
        try:
            from distr.core.incoming.proposals import list_dismissed_proposals

            rows = await asyncio.to_thread(list_dismissed_proposals, limit)
            return JSONResponse({"success": True, "dismissed": rows,
                                 "restore_immediate": True, "history_delete": True})
        except Exception as e:
            logger.error("Dismissed proposals load failed: %s", e, exc_info=True)
            return JSONResponse({"success": False, "dismissed": [], "error": str(e)}, status_code=500)


    @router.post("/workflows/intake/inbox/{event_id}/action")
    async def workflow_intake_inbox_action(event_id: int, request: Request):
        """Continue / stop / steer / push / dismiss an inbox item."""
        try:
            body = await request.json()
        except Exception:
            body = {}
        action = str((body or {}).get("action") or "").strip()
        message = str((body or {}).get("message") or "").strip()
        try:
            from distr.core.work_intake import get_work_intake_service

            result = await asyncio.to_thread(
                get_work_intake_service().resolve_inbox_item,
                int(event_id),
                action=action,
                message=message,
            )
            status = 200 if result.get("success") else 400
            return JSONResponse(result, status_code=status)
        except Exception as e:
            logger.error("Workflow intake inbox action failed: %s", e, exc_info=True)
            return JSONResponse({"success": False, "error": str(e)}, status_code=500)


    @router.post("/workflows/intake/ingest")
    async def workflow_intake_ingest(request: Request):
        """Web Mission Control entry into the shared WorkIntake pipeline."""
        try:
            body = await request.json()
        except Exception:
            body = {}
        try:
            from distr.core.work_intake import WorkIntake, get_work_intake_service

            payload = dict(body or {})
            payload.setdefault("source", "web")
            decision = await asyncio.to_thread(
                get_work_intake_service().ingest,
                WorkIntake.from_payload(payload),
            )
            return JSONResponse({"success": True, "decision": decision.to_dict()})
        except Exception as e:
            logger.error("Workflow intake ingest failed: %s", e, exc_info=True)
            return JSONResponse({"success": False, "error": str(e)}, status_code=500)


    @router.post("/workflows/incoming/gmail/ingest")
    async def workflow_incoming_gmail_ingest(request: Request):
        """Promote a displayed Gmail thread into WorkIntake(source=gmail)."""
        try:
            body = await request.json()
        except Exception:
            body = {}
        try:
            from distr.core.incoming.service import ingest_gmail_as_work

            decision = await asyncio.to_thread(
                ingest_gmail_as_work,
                subject=str((body or {}).get("subject") or ""),
                body=str((body or {}).get("text") or (body or {}).get("body") or ""),
                message_id=str((body or {}).get("source_message_id") or (body or {}).get("message_id") or ""),
                thread_id=str((body or {}).get("source_thread_id") or (body or {}).get("thread_id") or ""),
                sender=str((body or {}).get("sender") or ""),
                board_hint=str((body or {}).get("board_hint") or ""),
                project_hint=str((body or {}).get("project_hint") or ""),
                force_ticket=bool((body or {}).get("force_ticket", True)),
                attachments=(body or {}).get("attachments") or [],
            )
            return JSONResponse({"success": True, "decision": decision})
        except Exception as e:
            logger.error("Gmail WorkIntake ingest failed: %s", e, exc_info=True)
            return JSONResponse({"success": False, "error": str(e)}, status_code=500)


    @router.get("/workflows/studio/incoming/mail/reply/status")
    async def workflow_studio_incoming_mail_reply_status(idempotency_key: str = Query(min_length=1, max_length=200)):
        from distr.core.incoming.mail_reply import incoming_mail_reply_status

        status = await asyncio.to_thread(incoming_mail_reply_status, idempotency_key)
        return JSONResponse({"receipt_status": status}, headers={"Cache-Control": "no-store"})

    @router.post("/workflows/studio/incoming/mail/reply")
    async def workflow_studio_incoming_mail_reply(request: Request):
        """Quick Reply from Incoming Gmail/Mailshot readers. dry_run never sends."""
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            return JSONResponse({"success": False, "error": "A JSON body is required."}, status_code=422)
        try:
            from distr.core.incoming.mail_reply import MailReplyPreflightError, MailReplyUnconfirmed, send_incoming_mail_reply

            result = await asyncio.to_thread(
                send_incoming_mail_reply,
                channel=str(body.get("channel") or ""),
                to=str(body.get("to") or ""),
                subject=str(body.get("subject") or ""),
                body=str(body.get("body") or ""),
                message_id=str(body.get("message_id") or body.get("source_message_id") or ""),
                dry_run=bool(body.get("dry_run")),
                idempotency_key=str(body.get("idempotency_key") or ""),
            )
            return JSONResponse(result)
        except MailReplyUnconfirmed as e:
            return JSONResponse({'success': False, 'error': str(e), 'receipt_status': e.receipt_status}, status_code=409)
        except MailReplyPreflightError as e:
            return JSONResponse({'success': False, 'error': str(e), 'send_attempted': False}, status_code=422)
        except ValueError as e:
            return JSONResponse({"success": False, "error": str(e)}, status_code=422)
        except Exception as e:
            logger.error("Incoming mail reply failed: %s", e, exc_info=True)
            return JSONResponse({"success": False, "error": str(e)}, status_code=500)

    # ------------------------------------------------------------------
    # Proactive Value Cards (site health, disk hygiene, automation alerts)
    # ------------------------------------------------------------------

    @router.get("/development/incoming/value-suggestions", summary="List active proactive value suggestions")
    @router.get("/workflows/studio/incoming/value-suggestions", include_in_schema=False)
    async def development_incoming_value_suggestions(limit: int = 30):
        try:
            from distr.core.initiative import suggestion_store

            def _load():
                items = suggestion_store.recent(limit=clamp_limit(limit, default=30, maximum=100))
                muted = sorted(suggestion_store.muted_kinds())
                return {"items": items, "muted_kinds": muted}

            return JSONResponse(await asyncio.to_thread(_load), headers={"Cache-Control": "no-store"})
        except Exception as e:
            logger.error("Loading proactive value suggestions failed: %s", e, exc_info=True)
            return JSONResponse({"items": [], "muted_kinds": [], "error": str(e)}, status_code=500)

    @router.post("/development/incoming/value-suggestions/scan", summary="Run proactive value checks now")
    @router.post("/workflows/studio/incoming/value-suggestions/scan", include_in_schema=False)
    async def development_incoming_value_suggestions_scan():
        try:
            from distr.core.initiative import suggestion_store
            from distr.core.initiative.value_monitor import run_proactive_value_cycle
            from distr.core.settings import load_settings_from_db

            def _scan():
                cfg = load_settings_from_db() or {}
                outcome = run_proactive_value_cycle(cfg, force=True)
                items = suggestion_store.recent(limit=30)
                muted = sorted(suggestion_store.muted_kinds())
                return {
                    "success": True,
                    "items": items,
                    "muted_kinds": muted,
                    "scan": {
                        "findings_total": int(outcome.get("findings_total") or 0),
                        "recorded_count": len(outcome.get("recorded") or []),
                        "skipped": str(outcome.get("skipped") or ""),
                    },
                }

            return JSONResponse(await asyncio.to_thread(_scan), headers={"Cache-Control": "no-store"})
        except Exception as e:
            logger.error("Manual proactive value scan failed: %s", e, exc_info=True)
            return JSONResponse({"success": False, "error": str(e)}, status_code=500)

    @router.post("/development/incoming/value-suggestions/{suggestion_id}/dismiss", summary="Dismiss a proactive suggestion")
    @router.post("/workflows/studio/incoming/value-suggestions/{suggestion_id}/dismiss", include_in_schema=False)
    async def development_incoming_value_suggestion_dismiss(suggestion_id: int):
        try:
            from distr.core.initiative import suggestion_store

            dismissed = await asyncio.to_thread(suggestion_store.dismiss, suggestion_id)
            return JSONResponse({"success": True, "dismissed": bool(dismissed), "id": suggestion_id})
        except Exception as e:
            logger.error("Dismiss proactive suggestion failed: %s", e, exc_info=True)
            return JSONResponse({"success": False, "error": str(e)}, status_code=500)

    @router.post("/development/incoming/value-suggestions/mute", summary="Mute a proactive suggestion kind")
    @router.post("/workflows/studio/incoming/value-suggestions/mute", include_in_schema=False)
    async def development_incoming_value_suggestion_mute(request: Request):
        try:
            body = await request.json()
        except Exception:
            body = {}
        kind = str((body or {}).get("kind") or "").strip().lower()
        if not kind:
            return JSONResponse({"success": False, "error": "A suggestion kind is required."}, status_code=422)
        try:
            from distr.core.initiative import suggestion_store

            def _mute():
                suggestion_store.mute_kind(kind)
                for row in suggestion_store.recent(limit=100):
                    if str(row.get("kind") or "").strip().lower() == kind:
                        suggestion_store.dismiss(row.get("id"))
                return {
                    "success": True,
                    "kind": kind,
                    "muted_kinds": sorted(suggestion_store.muted_kinds()),
                }

            return JSONResponse(await asyncio.to_thread(_mute))
        except Exception as e:
            logger.error("Mute proactive suggestion kind failed: %s", e, exc_info=True)
            return JSONResponse({"success": False, "error": str(e)}, status_code=500)

    @router.post("/development/incoming/value-suggestions/unmute", summary="Unmute a proactive suggestion kind")
    @router.post("/workflows/studio/incoming/value-suggestions/unmute", include_in_schema=False)
    async def development_incoming_value_suggestion_unmute(request: Request):
        try:
            body = await request.json()
        except Exception:
            body = {}
        kind = str((body or {}).get("kind") or "").strip().lower()
        if not kind:
            return JSONResponse({"success": False, "error": "A suggestion kind is required."}, status_code=422)
        try:
            from distr.core.initiative import suggestion_store

            def _unmute():
                suggestion_store.unmute_kind(kind)
                return {
                    "success": True,
                    "kind": kind,
                    "muted_kinds": sorted(suggestion_store.muted_kinds()),
                }

            return JSONResponse(await asyncio.to_thread(_unmute))
        except Exception as e:
            logger.error("Unmute proactive suggestion kind failed: %s", e, exc_info=True)
            return JSONResponse({"success": False, "error": str(e)}, status_code=500)

    @router.post("/development/incoming/value-suggestions/{suggestion_id}/trash-files", summary="Move confirmed stale Downloads files to Trash")
    @router.post("/workflows/studio/incoming/value-suggestions/{suggestion_id}/trash-files", include_in_schema=False)
    async def development_incoming_value_suggestion_trash_files(suggestion_id: int, request: Request):
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict) or body.get("confirmed") is not True:
            return JSONResponse(
                {"success": False, "error": "Explicit user confirmation (confirmed: true) is required before moving files to Trash."},
                status_code=422,
            )
        filenames = body.get("filenames")
        if not isinstance(filenames, list) or not [f for f in filenames if str(f or "").strip()]:
            return JSONResponse({"success": False, "error": "Select at least one file to move to Trash."}, status_code=422)
        try:
            from distr.core.initiative import suggestion_store
            from distr.core.initiative.value_monitor import trash_stale_download_files

            def _trash():
                row = suggestion_store.get_by_id(suggestion_id)
                if not row:
                    return None
                if str(row.get("kind") or "").strip().lower() != "disk_hygiene":
                    raise ValueError("Trash action is only valid for disk hygiene suggestions.")
                outcome = trash_stale_download_files([str(f) for f in filenames])
                dismissed = False
                if outcome.get("trashed"):
                    dismissed = suggestion_store.dismiss(suggestion_id)
                return {"success": True, **outcome, "dismissed": bool(dismissed)}

            result = await asyncio.to_thread(_trash)
            if result is None:
                return JSONResponse({"success": False, "error": "Suggestion not found."}, status_code=404)
            return JSONResponse(result)
        except ValueError as exc:
            return JSONResponse({"success": False, "error": str(exc)}, status_code=422)
        except Exception as e:
            logger.error("Trash Downloads files from suggestion failed: %s", e, exc_info=True)
            return JSONResponse({"success": False, "error": str(e)}, status_code=500)

    @router.post("/development/incoming/value-suggestions/{suggestion_id}/investigate", summary="Open a scoped Development thread for a proactive alert")
    @router.post("/workflows/studio/incoming/value-suggestions/{suggestion_id}/investigate", include_in_schema=False)
    async def development_incoming_value_suggestion_investigate(suggestion_id: int):
        try:
            import json as _json
            from distr.core.chat import ChatService
            from distr.core.db import Chat, get_session
            from distr.core.initiative import suggestion_store
            from distr.core.initiative.value_monitor import build_investigation_brief
            from distr.core.settings import load_settings_from_db
            from distr.core.workflow.development_threads import mark_development_thread

            def _investigate():
                row = suggestion_store.get_by_id(suggestion_id)
                if not row:
                    return None
                title, prompt, project_id = build_investigation_brief(row)
                settings = load_settings_from_db() or {}
                provider = str(
                    settings.get("conversational_llm_provider")
                    or settings.get("agent_provider")
                    or "ollama"
                ).strip()
                model_name = str(
                    settings.get("conversational_llm_model")
                    or settings.get("agent_model")
                    or ""
                ).strip()
                chat_id, _ = ChatService.create_new_chat(
                    llm_provider=provider,
                    llm_model=model_name,
                    title=title,
                    starting_question=prompt,
                    project_id=project_id,
                    route_mode="auto",
                    execution_profile="operations",
                    autonomy_level="approval",
                    activate=False,
                )
                with get_session() as db:
                    root = db.get(Chat, int(chat_id))
                    if root is not None:
                        params = _json.loads(root.params or "{}")
                        params["development"] = {
                            "source_type": "proactive_suggestion",
                            "suggestion_id": int(suggestion_id),
                            "suggestion_kind": str(row.get("kind") or ""),
                        }
                        root.params = _json.dumps(params)
                        db.commit()
                mark_development_thread(int(chat_id))
                suggestion_store.dismiss(suggestion_id)
                return {
                    "success": True,
                    "chat_id": int(chat_id),
                    "title": title,
                    "project_id": project_id,
                    "thread_url": f"/development/threads/{int(chat_id)}/",
                }

            result = await asyncio.to_thread(_investigate)
            if result is None:
                return JSONResponse({"success": False, "error": "Suggestion not found."}, status_code=404)
            return JSONResponse(result)
        except Exception as e:
            logger.error("Investigate proactive suggestion failed: %s", e, exc_info=True)
            return JSONResponse({"success": False, "error": str(e)}, status_code=500)

    @router.post("/development/incoming/value-suggestions/{suggestion_id}/send-to-agent", summary="Send a proactive suggestion to the active conversational agent")
    @router.post("/workflows/studio/incoming/value-suggestions/{suggestion_id}/send-to-agent", include_in_schema=False)
    async def development_incoming_value_suggestion_send_to_agent(suggestion_id: int):
        try:
            from distr.core.chat_agents import primary_agent
            from distr.core.db import get_session
            from distr.core.initiative import suggestion_store
            from distr.core.settings import load_settings_from_db
            from distr.core.signals import signal_manager

            def _send():
                row = suggestion_store.get_by_id(suggestion_id)
                if not row:
                    return None
                kind = str(row.get("kind") or "suggestion").replace("_", " ").replace("-", " ").strip()
                body = str(row.get("text") or "").strip()
                prompt = f"Proactive note ({kind}): {body}\n\nLet's review this and decide what action to take."
                settings = load_settings_from_db() or {}
                provider = str(
                    settings.get("conversational_llm_provider")
                    or settings.get("agent_provider")
                    or ""
                ).strip()
                model_name = str(
                    settings.get("conversational_llm_model")
                    or settings.get("agent_model")
                    or ""
                ).strip()
                target_chat_id = settings.get("agent_current_chat_id")
                if not target_chat_id:
                    with get_session() as db:
                        agent = primary_agent(db)
                        if agent and agent.main_chat_id:
                            target_chat_id = int(agent.main_chat_id)
                suggestion_store.dismiss(suggestion_id)
                dispatched = False
                try:
                    if target_chat_id:
                        signal_manager.web_send_to_agent_requested.emit(
                            int(target_chat_id),
                            prompt,
                            False,
                            provider,
                            model_name,
                            {"origin_surface": "web"},
                        )
                        dispatched = True
                    else:
                        signal_manager.send_text_input.emit(prompt, False, "", {"speak": False})
                        dispatched = True
                except Exception:
                    logger.warning("Could not dispatch proactive suggestion to agent", exc_info=True)
                agent_url = f"/agents/?id={int(target_chat_id)}" if target_chat_id else "/agents/"
                return {
                    "success": True,
                    "dispatched": dispatched,
                    "chat_id": int(target_chat_id) if target_chat_id else None,
                    "agent_url": agent_url,
                }

            result = await asyncio.to_thread(_send)
            if result is None:
                return JSONResponse({"success": False, "error": "Suggestion not found."}, status_code=404)
            return JSONResponse(result)
        except Exception as e:
            logger.error("Send proactive suggestion to agent failed: %s", e, exc_info=True)
            return JSONResponse({"success": False, "error": str(e)}, status_code=500)

