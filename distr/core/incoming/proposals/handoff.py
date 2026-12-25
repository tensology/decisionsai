"""Proposal project corrections, review snapshots, and Development thread handoff."""
from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
from contextlib import nullcontext
from datetime import datetime, timezone
from typing import Any

from distr.core.incoming.expiry import (
    ACTIVE_STATUSES,
    proposal_expiry,
    proposal_source_order_key,
    proposal_source_started_at,
    source_instant,
)
from distr.core.incoming.telegram_topics import split_telegram_source
from distr.core.incoming.proposals._runtime import prop_mod as _p

def _proposal_handoff_key(proposal: dict[str, Any]) -> str:
    """Identify this work snapshot, allowing later work in the same conversation."""
    identity = str(proposal.get("id") or proposal.get("dedupe_key") or "").strip()
    if _p()._tensology_id(identity) is not None:
        return identity
    message_ids = sorted({str(value) for value in proposal.get("message_ids", []) if value})
    snapshot = message_ids or [proposal.get("created_at"), proposal.get("title"),
                               proposal.get("description"), proposal.get("tasks")]
    digest = hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()[:24]
    if identity.endswith(f':{digest}'):
        return identity
    return f"{identity}:{digest}"


def apply_project_corrections(proposals: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Resolve saved corrections at read and execution time, never mutate triage data."""
    from distr.core.db import get_session
    from distr.core.db.projects import IncomingProposalProject, Project

    keys = {_proposal_handoff_key(row) for row in proposals}
    with get_session() as db:
        corrections = {
            row.key: (project_id, name or 'Project unavailable')
            for row, project_id, name in db.query(IncomingProposalProject, Project.id, Project.name).outerjoin(
                Project, Project.id == IncomingProposalProject.project_id
            ).filter(IncomingProposalProject.key.in_(keys)).all()
        } if keys else {}
    return [
        {**row, 'project_id': corrections[key][0], 'project_name': corrections[key][1],
         'project_corrected': True, 'needs_project': False, 'can_push_to_thread': True} if row.get('origin') != 'tensology' and (key := _proposal_handoff_key(row)) in corrections else row
        for row in proposals
    ]


def reassign_proposal_project(proposal: dict[str, Any], project_id: int) -> dict[str, Any]:
    """Persist only the requested assignment; leave the source brief and messages intact."""
    from distr.core.db import get_session
    from distr.core.db.projects import IncomingProposalProject, Project
    from distr.core.db.time import utc_now_naive
    from distr.core.incoming.project_links import proposal_in_scope
    if not proposal_in_scope({**proposal, 'project_id': project_id, 'needs_project': False}):
        raise ValueError("Choose one of this source conversation's linked projects.")

    if _p()._tensology_id(proposal.get('id')) is not None:
        from distr.core.incoming.proposal_sync import update_proposal
        return update_proposal(proposal, {'project_id': project_id}, expected_updated_at=proposal.get('updated_at'))

    with _p()._HANDOFF_LOCK:
        if not str(proposal.get('id') or '').strip():
            raise ValueError('A proposal identity is required.')
        key = _proposal_handoff_key(proposal)
        if key in _p()._accepted_proposal_keys(include_terminal=True):
            raise ValueError('This proposal already has a thread. Review the project on its existing thread.')
        with get_session() as db:
            if type(project_id) is not int or project_id <= 0 or db.get(Project, project_id) is None:
                raise ValueError('Select an existing project.')
            db.merge(IncomingProposalProject(key=key, project_id=project_id, updated_at=utc_now_naive()))
            db.commit()
        result = _p().apply_project_corrections([proposal])[0]
    _p().invalidate_proposals_list_cache()
    from distr.core.incoming.events import publish_incoming_change
    publish_incoming_change(status='project_changed')
    return result


def _record_proposal_handoff(chat_id: int, proposal: dict[str, Any], *, project_id: int, started: bool = False,
                             start_pending: bool = False, start_failed: bool = False, merge_receipt: dict | None = None,
                             merge_ack_ready: bool = False, followup: bool = False) -> None:
    from distr.core.chat import _chat_params
    from distr.core.db import Chat, IncomingMixedMergeIntent, get_session

    for _ in range(5):
        with get_session() as db:
            chat = db.get(Chat, int(chat_id))
            if chat is None:
                raise ValueError("The proposal thread could not be found. Refresh and retry.")
            if chat.project_id != project_id:
                raise ValueError("The existing proposal thread belongs to another project. Refresh and check its project link.")
            original = chat.params
            params = _chat_params(original)
            prior = params.get("incoming_proposal_handoff") or {}
            key = _proposal_handoff_key(proposal)
            if prior.get('key') and prior['key'] != key:
                history = list(params.get('incoming_proposal_history') or [])
                if not any(row.get('key') == prior['key'] for row in history):
                    history.append(prior)
                params['incoming_proposal_history'] = history
            params["incoming_proposal_handoff"] = {"key": key, "proposal": json.loads(_p().proposal_brief_json(proposal)),
                                                  "followup": bool(followup or (prior.get('key') == key and prior.get('followup'))),
                                                  "started": bool(started or (prior.get('key') == key and prior.get('started')))}
            if start_pending:
                params["incoming_proposal_handoff"]["start_pending"] = True
            if start_failed:
                params["incoming_proposal_handoff"]["start_failed"] = True
            if prior.get("key") == key:
                for field in ("telegram_approval", "telegram_previous_approvals"):
                    if field in prior:
                        params["incoming_proposal_handoff"][field] = prior[field]
            if merge_ack_ready or (prior.get('key') == key and prior.get('merge_ack_ready')):
                params['incoming_proposal_handoff']['merge_ack_ready'] = True
            if merge_receipt is not None:
                params['incoming_merge'] = merge_receipt
            changed = db.query(Chat).filter(Chat.id == int(chat_id), Chat.project_id == project_id,
                                            Chat.params == original).update(
                {Chat.params: json.dumps(params), Chat.is_archived: False}, synchronize_session=False)
            if changed:
                if merge_receipt is not None:
                    db.query(IncomingMixedMergeIntent).filter_by(key=merge_receipt['key']).delete()
                db.commit()
                return
    raise ValueError("The proposal thread changed while saving its handoff. Refresh and retry.")


def _accepted_proposal_keys(*, include_terminal: bool = False) -> set[str]:
    """Visibility excludes failed work; durable scope ownership never does."""
    from distr.core.chat import _chat_params
    from distr.core.db import Chat, get_session
    from distr.core.db.workflow import DevelopmentWorkItem

    with get_session() as db:
        rows = db.query(Chat.params).join(DevelopmentWorkItem, DevelopmentWorkItem.chat_id == Chat.id).filter(
            Chat.parent_id.is_(None), Chat.params.contains('"incoming_proposal_handoff"')
        ).all()
        from distr.core.incoming.followups import handoff_receipts
        return {str(receipt["key"]) for (params,) in rows
                for receipt in handoff_receipts(_chat_params(params))
                if receipt.get("key")
                and (include_terminal or receipt != _chat_params(params).get('incoming_proposal_handoff') or (not receipt.get("start_pending")
                     and not receipt.get("start_failed")
                     and ((_chat_params(params).get("development") or {}).get("execution") or {}).get("status")
                     not in {"failed", "blocked", "cancelled"}))}


def _existing_proposal_thread(proposal: dict[str, Any], project_id: int, *, require_started: bool = False) -> int | None:
    """A later ticket link may change work-item identity, but not proposal ownership."""
    from distr.core.chat import _chat_params
    from distr.core.db import Chat, get_session
    from distr.core.db.workflow import DevelopmentWorkItem
    from distr.core.kanban.proposal_tickets import find_thread_for_proposal

    key = _proposal_handoff_key(proposal)
    with get_session() as db:
        for chat in db.query(Chat).join(DevelopmentWorkItem, DevelopmentWorkItem.chat_id == Chat.id).all():
            from distr.core.incoming.followups import handoff_receipts
            receipts = handoff_receipts(_chat_params(chat.params))
            receipt = next((row for row in receipts if row.get('key') == key), None)
            if receipt:
                if chat.project_id != project_id:
                    raise ValueError("The proposal thread belongs to another project.")
                if require_started and not receipt.get("started"):
                    return None
                return int(chat.id)
    found = find_thread_for_proposal(proposal, int(project_id) if project_id else None)
    if found is None:
        return None
    if require_started:
        with get_session() as db:
            chat = db.get(Chat, int(found))
            receipt = _chat_params(chat.params).get("incoming_proposal_handoff") or {} if chat is not None else {}
            if not receipt.get("started"):
                # A Tensology-created thread for the same request still counts as the
                # existing card/thread even if Incoming has not marked it started.
                if chat is None:
                    return None
    return int(found)


def resolve_proposal_review(review_key: str, *, submitted_only: bool = False) -> dict[str, Any]:
    """Resolve a proposal snapshot to its current review or existing Development thread."""
    from distr.core.chat import _chat_params
    from distr.core.db import Chat, get_session
    from distr.core.db.projects import Project
    from distr.core.db.workflow import DevelopmentWorkItem
    from distr.core.incoming.source_context import scope_whatsapp_proposal

    matches = []
    with get_session() as db:
        candidates = (
            db.query(Chat.id, Chat.project_id, Chat.params, DevelopmentWorkItem.project_id)
            .join(DevelopmentWorkItem, DevelopmentWorkItem.chat_id == Chat.id)
            .filter(Chat.parent_id.is_(None), Chat.params.contains('"incoming_proposal_handoff"'))
            .yield_per(100)
        )
        for chat_id, project_id, params, owner_project_id in candidates:
            from distr.core.incoming.followups import handoff_receipts
            # A submitted-source lookup must match a recorded handoff, not the reply
            # pack that handoff_receipts synthesizes for history (bc8a3ffc let a newer
            # reply context unlock the source view of a thread it was never submitted to).
            receipts = handoff_receipts(_chat_params(params), include_reply_context=not submitted_only)
            receipt = next((row for row in receipts
                            if _review_key_for_handoff(str(row.get('key'))) == review_key), None)
            handoff_key = receipt.get("key") if isinstance(receipt, dict) else None
            if not isinstance(handoff_key, str) or _review_key_for_handoff(handoff_key) != review_key:
                continue
            project = db.get(Project, project_id) if project_id is not None else None
            if not project or project.deleted_at is not None or owner_project_id != project_id:
                return {"status": "unavailable"}
            if not receipt.get("start_pending"):
                matches.append((int(chat_id), receipt.get("proposal")))
    if len(matches) > 1:
        return {"status": "unavailable"}
    if matches:
        chat_id, proposal = matches[0]
        result = {"status": "thread", "chat_id": chat_id}
        if submitted_only and isinstance(proposal, dict):
            result["proposal"] = proposal
        return result
    if submitted_only:
        return {"status": "unavailable"}

    inbox = _p().list_incoming_proposals(limit=150)
    proposals = [row for row in inbox.get("proposals", []) if proposal_review_key(row) == review_key]
    if len(proposals) == 1:
        return {"status": "proposal", "proposal": {**scope_whatsapp_proposal(proposals[0]), "review_key": review_key}}
    if len(proposals) > 1:
        return {"status": "unavailable"}
    if (inbox.get("tensology") or {}).get("error"):
        return {"status": "unconfirmed"}
    return {"status": "unavailable"}


def _review_key_for_handoff(handoff_key: str) -> str:
    return hashlib.sha256(f"proposal-review:{handoff_key}".encode()).hexdigest()


def proposal_review_key(proposal: dict[str, Any]) -> str:
    """Keep channel and conversation identifiers out of copied review links."""
    return _review_key_for_handoff(_proposal_handoff_key(proposal))


def _record_attachment_report(
    chat_id: int, failed: list[dict[str, Any]], ticket_report: dict[str, Any],
    transcript_report: dict[str, Any] | None = None,
) -> None:
    """Keep the handoff's file and transcript reports on the thread."""
    from distr.core.chat import _chat_params
    from distr.core.db import Chat, get_session

    for _ in range(5):
        with get_session() as db:
            chat = db.get(Chat, int(chat_id))
            if chat is None:
                return
            original = chat.params
            params = _chat_params(original)
            params["incoming_attachment_failures"] = failed
            params["incoming_ticket_file_failures"] = list(ticket_report.get("failed") or [])
            if isinstance(transcript_report, dict):
                params["incoming_transcript_report"] = transcript_report
            changed = db.query(Chat).filter(Chat.id == int(chat_id), Chat.params == original).update(
                {Chat.params: json.dumps(params)}, synchronize_session=False)
            if changed:
                db.commit()
                return
    raise ValueError("The proposal thread changed while saving its attachment report. Refresh and retry.")


def proposal_thread_attachment_report(chat_id: int) -> dict[str, Any]:
    from distr.core.db import Chat, get_session

    with get_session() as db:
        chat = db.get(Chat, int(chat_id))
        try:
            params = json.loads((chat.params if chat else None) or "{}")
        except (TypeError, ValueError):
            params = {}
    return {"failed_attachments": params.get("incoming_attachment_failures") or [],
            "ticket_file_failures": params.get("incoming_ticket_file_failures") or [],
            "transcript_report": params.get("incoming_transcript_report") or {}}


def unavailable_thread_attachment_names(chat, media: list[dict] | None = None) -> list[str]:
    """Expose unresolved preparation failures and files lost since registration."""
    from distr.core.chat import _chat_params
    from distr.core.incoming.media import public_thread_attachments

    params = _chat_params(chat.params)
    report = params.get('incoming_attachment_failures')
    failures = [{key: row[key] for key in ('name', 'sha256', 'api_path') if isinstance(row.get(key), str)}
                for row in (report if isinstance(report, list) else []) if isinstance(row, dict)]
    if media is None:
        media = public_thread_attachments(chat.id)
    verified = [item for item in media if item.get('url')]
    unresolved = _unresolved_merge_file_failures({'file_failures': failures}, verified)
    unresolved.extend(item for item in media if item.get('download_error'))
    return list(dict.fromkeys(str(row.get('name') or 'file') for row in unresolved))


class MergeHandoffPending(ValueError):
    def __init__(self):
        super().__init__('Finish merging the original proposals before starting the replacement.')


class ReviewedMergeAttachmentUnavailable(ValueError):
    def __init__(self, names: list[str]):
        files = ', '.join(dict.fromkeys(names))
        super().__init__(f'Work did not start. Restore the reviewed attachment files and retry: {files}')


class ProposalReviewChanged(ValueError):
    def __init__(self):
        super().__init__("The linked proposal changed. Reopen the proposal to review it again.")


def proposal_review_snapshot(proposal: dict[str, Any]) -> dict[str, Any]:
    """Return the reviewed work and source evidence without derived display state."""
    from distr.core.incoming.source_context import scope_whatsapp_proposal

    proposal = scope_whatsapp_proposal(proposal)
    scalar_fields = ("updated_at", "title", "description", "priority", "source", "source_thread_id",
                     "participant", "merge_revision")
    list_fields = ("tasks", "task_completed_indexes", "message_ids", "source_context_message_ids",
                   "source_scope", "evidence", "context_evidence", "attachments")
    return {
        **{field: proposal.get(field) for field in scalar_fields},
        **{field: proposal.get(field) or [] for field in list_fields},
        "project_id": str(proposal.get("project_id") or ""),
        "source_conversation": proposal.get("source_conversation") or {},
        "requires_merge_receipt": bool(proposal.get("requires_merge_receipt")),
    }


def require_same_proposal_review(reviewed: dict[str, Any], current: dict[str, Any]) -> None:
    if proposal_review_snapshot(reviewed) != proposal_review_snapshot(current):
        raise ProposalReviewChanged()


def _thread_merge_receipt(chat_id: int, proposal: dict[str, Any]) -> dict | None:
    from distr.core.chat import _chat_params
    from distr.core.db import Chat, get_session

    with get_session() as db:
        chat = db.get(Chat, chat_id)
        if chat is None or chat.project_id != proposal.get('project_id'):
            return None
        merge = _chat_params(chat.params).get('incoming_merge')
    merged = merge.get('merged') if isinstance(merge, dict) else None
    if (isinstance(merged, dict) and merged.get('id') == proposal.get('id')
            and merged.get('project_id') == proposal.get('project_id')):
        return merge
    return None


def _unresolved_merge_file_failures(merge: dict, available_attachments: list[dict]) -> list[dict]:
    recovered_checksums = {row.get('sha256') for row in available_attachments}
    recovered_links = {row.get('api_path') for row in available_attachments}
    return [
        row for row in merge.get('file_failures') or []
        if (row['sha256'] not in recovered_checksums if row.get('sha256')
            else not row.get('api_path') or row['api_path'] not in recovered_links)
    ]


def _registered_merge_attachments(params: dict) -> list[dict]:
    records = params.get('incoming_attachments')
    return [record for record in records if isinstance(record, dict)] if isinstance(records, list) else []


def restore_reviewed_thread_merge_attachments(chat_id: int, project_id: int) -> None:
    """Recover exact reviewed originals before dispatch, outside its write transaction."""
    from distr.core.chat import _chat_params
    from distr.core.db import Chat, get_session
    from distr.core.incoming.media import thread_attachment_error
    from distr.core.tensology_client import TensologyApiError, configured_tensology_client

    with get_session() as db:
        chat = db.get(Chat, chat_id)
        if chat is None or chat.parent_id is not None or chat.project_id != project_id:
            return
        params = _chat_params(chat.params)
        merge = _p().require_ready_merge_handoff(params, project_id, db=db)
    if merge is None:
        return
    missing = [record for record in _registered_merge_attachments(params) if thread_attachment_error(record, cached=True)]
    if missing:
        client = None
        if any(record.get('api_path') for record in missing):
            try:
                client = configured_tensology_client(source='incoming-proposal-media')
            except TensologyApiError:
                pass
        _require_merged_launch_attachments(merge, missing, project_id, client, recover_local=True)


def _restore_local_merge_attachment(merge, original_keys, record, project_id):
    from distr.core.incoming.mail_attachments import restore_prepared_mail_attachment
    from distr.core.incoming.media import restore_prepared_whatsapp_attachment
    from distr.core.incoming.project_links import proposal_in_scope

    merged = merge['merged']
    references = merged.get('source_scope')
    message_id = record.get('source_message_id')
    if not isinstance(references, list) or not isinstance(message_id, str) or not message_id:
        return False
    for reference in references:
        if not isinstance(reference, dict) or reference.get('source') not in ('whatsapp', 'gmail', 'mailshot', 'email'):
            continue
        source = reference['source']
        thread_id, message_ids = reference.get('source_thread_id'), reference.get('message_ids')
        if not isinstance(thread_id, str) or not thread_id or not isinstance(message_ids, list) or message_id not in message_ids:
            continue
        original = {'id': f'local:{source}:{thread_id}', 'source': source, 'source_thread_id': thread_id,
                    'message_ids': message_ids, 'project_id': project_id}
        if _proposal_handoff_key(original) not in original_keys or not proposal_in_scope(original):
            continue
        try:
            restore = restore_prepared_whatsapp_attachment if source == 'whatsapp' else restore_prepared_mail_attachment
            restore(record, original, project_id)
            return True
        except (OSError, ValueError):
            continue
    return False


def _require_merged_launch_attachments(merge: dict, records: list[dict], project_id: int, client, *, recover_local=False) -> None:
    from distr.core.incoming.media import refetch_prepared_tensology_attachment, thread_attachment_error
    from distr.core.incoming.project_links import proposal_in_scope
    from distr.core.incoming.source_context import scope_whatsapp_proposal
    from distr.core.tensology_client import TensologyApiError

    original_keys = _p()._verified_merge_keys(merge) or set()
    originals = {
        f'work-requests/{source_id}/attachment?': source_id
        for key in original_keys
        if (source_id := _p()._tensology_id(key)) is not None
    }
    manifests = {}
    unavailable = []
    for record in records:
        if not thread_attachment_error(record, cached=True):
            continue
        location = str(record.get('api_path') or '')
        source_id = next((source_id for prefix, source_id in originals.items() if location.startswith(prefix)), None)
        if source_id is not None and client is not None:
            try:
                if source_id not in manifests:
                    manifests[source_id] = None
                    canonical = _p()._from_tensology(client.get(f'work-requests/{source_id}'), _p()._project_map())
                    if canonical and _p()._tensology_id(canonical.get('id')) == source_id:
                        original = _p().apply_project_corrections([canonical])[0]
                        if original.get('project_id') == project_id and proposal_in_scope(original):
                            manifests[source_id] = scope_whatsapp_proposal(original)
                if original := manifests[source_id]:
                    refetch_prepared_tensology_attachment(record, original, project_id, client)
                    continue
            except (OSError, ValueError, TensologyApiError):
                pass
        if not location and recover_local and _restore_local_merge_attachment(merge, original_keys, record, project_id):
            continue
        unavailable.append(str(record.get('name') or 'file'))
    if unavailable:
        raise ReviewedMergeAttachmentUnavailable(unavailable)


def _fetch_handoff_work_request(proposal_id: int):
    from distr.core.tensology_client import configured_tensology_client

    client = configured_tensology_client(source="incoming-proposal-media")
    # The browser may have an old proposal. Refetch the authoritative media set.
    return client, client.get(f"work-requests/{proposal_id}")


def _client_issue_accepted(proposal_id: Any, start_work: bool) -> None:
    """Accepting a proposal the client-issue pipeline filed also applies ITS plan (guarded live write,
    see client_issue_pipeline.apply_approved). A no-op for every other proposal. Never raises."""
    if not start_work or proposal_id is None:
        return
    try:
        from distr.core.initiative.client_issue_pipeline import on_proposal_accepted

        on_proposal_accepted(proposal_id)
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).warning("client issue: accept hook failed for proposal %s", proposal_id, exc_info=True)


_LEASE_RETRY_LOCK = __import__("threading").Lock()
_LEASE_RETRY_IN_FLIGHT: set[str] = set()


def _proposal_workspace_conflict(project_id: int, chat_id: int) -> str | None:
    from distr.core.db import get_session
    from distr.core.workflow.execution_lease import require_workspace_write_lease

    with get_session() as db:
        return require_workspace_write_lease(
            db,
            project_id=int(project_id),
            input_packet={"chat_id": int(chat_id)},
            route_type="native_turn",
        )


def _schedule_proposal_lease_retry(
    chat_id: int,
    proposal: dict[str, Any],
    project_id: int,
    *,
    require_review: bool,
    telegram_chat_id: int | None,
    interval: float = 10.0,
    max_wait: float = 1800.0,
) -> None:
    """Wait for the shared project workspace lease, then start the accepted thread."""
    import threading
    import time

    key = _p()._proposal_handoff_key(proposal)
    with _LEASE_RETRY_LOCK:
        if key in _LEASE_RETRY_IN_FLIGHT:
            return
        _LEASE_RETRY_IN_FLIGHT.add(key)

    def worker() -> None:
        deadline = time.monotonic() + max(60.0, float(max_wait))
        try:
            while time.monotonic() < deadline:
                time.sleep(max(1.0, float(interval)))
                if _proposal_workspace_conflict(project_id, chat_id):
                    continue
                try:
                    create_proposal_thread(
                        proposal,
                        start_work=True,
                        require_review=require_review,
                        telegram_chat_id=telegram_chat_id,
                    )
                    try:
                        from distr.core.initiative.outcome_flow import send_telegram

                        title = str(proposal.get("title") or "the queued proposal")
                        send_telegram(f"Started the queued work: {title}.")
                    except Exception:
                        pass
                    return
                except Exception:
                    logging.getLogger(__name__).warning(
                        "Queued proposal start retry failed for chat %s", chat_id, exc_info=True,
                    )
        finally:
            with _LEASE_RETRY_LOCK:
                _LEASE_RETRY_IN_FLIGHT.discard(key)

    threading.Thread(target=worker, name=f"proposal-lease-wait-{chat_id}", daemon=True).start()


def create_proposal_thread(proposal: dict[str, Any], *, start_work: bool = False, require_review: bool = False,
                           telegram_chat_id: int | None = None, _only_unclaimed: bool = False) -> int:
    _p().require_startable(proposal, verb="start")
    key = _proposal_handoff_key(proposal)
    # Only release the acquisition below if this caller entered without the lock.
    release_for_transcription = not _p()._HANDOFF_LOCK._is_owned()
    with _p()._HANDOFF_LOCK:
        if key in _p()._HANDOFF_IN_FLIGHT:
            raise ValueError('This proposal is already being handed off. Wait for it to finish.')
        # A manual handoff may have finished since auto-accept's initial check.
        if _only_unclaimed and key in _p()._accepted_proposal_keys(include_terminal=True):
            raise ValueError('This proposal is no longer pending. Refresh Incoming before starting work.')
        _p()._HANDOFF_IN_FLIGHT.add(key)
    try:
        proposal_id = _p()._tensology_id(proposal.get("id"))
        client, authoritative = None, _p()._UNSET
        if proposal_id is not None:
            client, authoritative = _fetch_handoff_work_request(proposal_id)
        with _p()._HANDOFF_LOCK:
            thread_id = _create_proposal_thread(
                proposal, start_work=start_work, require_review=require_review, telegram_chat_id=telegram_chat_id,
                client=client, authoritative=authoritative, release_for_transcription=release_for_transcription,
            )
        _client_issue_accepted(proposal_id, start_work)
        return thread_id
    finally:
        with _p()._HANDOFF_LOCK:
            _p()._HANDOFF_IN_FLIGHT.remove(key)


def _create_proposal_thread(proposal: dict[str, Any], *, start_work: bool, require_review: bool,
                            telegram_chat_id: int | None = None, client=None, authoritative: Any = _p()._UNSET,
                            release_for_transcription: bool = False) -> int:
    """Create a Development thread for an Incoming proposal.

    Uses the authoritative Development thread lifecycle so the result belongs
    to Development and repeated actions resolve to the same project thread.

    When the proposal also lives on Tensology, it is actioned there
    (``send_to_decisions``) so it drops off the pending list and is never
    proposed twice.
    """
    from distr.core.chat import _chat_params
    from distr.core.db import Chat, get_session
    from distr.core.workflow.development_threads import ensure_development_thread
    from distr.core.incoming.proposal_sync import require_authoritative_proposal

    require_authoritative_proposal(proposal)
    reviewed = proposal if require_review else None
    proposal = _p().apply_project_corrections([proposal])[0]
    from distr.core.incoming.project_links import proposal_in_scope
    if not proposal_in_scope(proposal):
        raise ValueError('Link this source conversation to the selected project before creating a thread.')
    project_id = proposal.get("project_id")
    proposal_id = _p()._tensology_id(proposal.get("id"))
    if proposal_id is not None:
        from distr.core.tensology_client import _resolve_tensology_project

        if authoritative is _p()._UNSET:
            client, authoritative = _fetch_handoff_work_request(proposal_id)
        target = authoritative.get('followup') if isinstance(authoritative, dict) else None
        if isinstance(target, dict) and (target.get('connection_id') or target.get('can_execute_on_connection') is False):
            raise ValueError('This follow-up belongs to the customer connection. Send it from Tensology to its owning machine.')
        if not isinstance(authoritative, dict) or 'attachments' not in authoritative:
            raise ValueError("Tensology did not supply a media manifest. Update its media handoff API before pushing this proposal.")
        status = str(authoritative.get('stored_status') or authoritative.get('status') or '').strip().lower()
        if status != 'sent_to_decisions' and (not status or status not in ACTIVE_STATUSES):
            raise ValueError('This proposal is no longer pending. Refresh Incoming before starting work.')
        proposal = _p()._from_tensology(authoritative)
        if proposal is None or _p()._tensology_id(proposal.get('id')) != proposal_id:
            raise ValueError("The source proposal is unavailable. Refresh Incoming and retry.")
        if proposal.get('merge_source_reserved'):
            raise ValueError('This proposal is reserved for a merge. Retry the original pair in Incoming to finish it.')
        proposal = _p().apply_project_corrections([proposal])[0]
        project = {'id': proposal['project_id']} if proposal.get('project_corrected') else _resolve_tensology_project({
            # The canonical project relationship takes precedence over stale
            # top-level handoff metadata or a mutable display name.
            "decisions_project_id": proposal.get("project_id") or proposal.get("decisions_project_id"),
            "project_name": proposal.get("project_name"),
        })
        if project is None:
            raise ValueError("Link the Tensology proposal to a local project before creating its thread.")
        project_id = project["id"]
        if status == 'sent_to_decisions':
            # Acknowledgement may have succeeded before the browser saw the response.
            chat_id = _existing_proposal_thread(proposal, int(project_id), require_started=start_work)
            retry_start = False
            if start_work and chat_id is None:
                # Only a launch that failed (or was left pending by one) may be
                # retried here; an unstarted thread otherwise stays as it is.
                unstarted = _existing_proposal_thread(proposal, int(project_id))
                if unstarted is not None:
                    with get_session() as db:
                        chat = db.get(Chat, int(unstarted))
                        receipt = (_chat_params(chat.params).get('incoming_proposal_handoff') or {}) if chat is not None else {}
                    if receipt.get('key') == _proposal_handoff_key(proposal) and (
                            receipt.get('start_failed') or receipt.get('start_pending')):
                        chat_id, retry_start = unstarted, True
            if chat_id is None:
                raise ValueError('This proposal is no longer pending. Refresh Incoming before starting work.')
            if start_work and not retry_start:
                with get_session() as db:
                    chat = db.get(Chat, chat_id)
                    params = _chat_params(chat.params) if chat is not None else {}
                    execution = (params.get('development') or {}).get('execution') or {}
                retry_start = execution.get('status') in {'failed', 'blocked', 'cancelled'}
            if not retry_start:
                if proposal.get('requires_merge_receipt'):
                    merge = _thread_merge_receipt(chat_id, {**proposal, 'project_id': project_id})
                    _p()._require_complete_merge(merge, project_id)
                from distr.core.kanban.proposal_tickets import bind_proposal_thread_ticket
                from distr.core.incoming.followups import followup_thread
                if not followup_thread({**proposal, 'project_id': int(project_id)}, include_accepted=True):
                    bind_proposal_thread_ticket(int(chat_id), {**proposal, "project_id": int(project_id)}, int(project_id))
                return chat_id
    else:
        from distr.core.db.projects import Project

        with get_session() as db:
            if not project_id or db.get(Project, int(project_id)) is None:
                raise ValueError("Link the proposal to a local project before creating its thread.")
    # Apply after refetching upstream so a stale browser or upstream project cannot
    # undo the user's explicit local routing correction.
    proposal = _p().apply_project_corrections([proposal])[0]
    project_id = proposal.get('project_id') if proposal.get('project_corrected') else project_id
    if not project_id:
        raise ValueError('Select an existing project before creating the thread.')
    if reviewed is not None:
        try:
            require_same_proposal_review(reviewed, {**proposal, 'project_id': project_id})
        except ProposalReviewChanged:
            _p().invalidate_proposals_list_cache()
            raise
    if not _p()._undismissed_proposals([proposal]):
        raise ValueError('This proposal is no longer pending. Refresh Incoming before starting work.')
    _p()._merge_receipt(None, {_proposal_handoff_key(proposal)})
    chat_id = _existing_proposal_thread(proposal, int(project_id))
    from distr.core.incoming.followups import followup_thread
    followup = followup_thread({**proposal, 'project_id': int(project_id)}, include_accepted=True)
    if followup:
        chat_id = followup['thread_id']
    merge = _thread_merge_receipt(chat_id, {**proposal, 'project_id': project_id}) if chat_id else None
    local_replacement = start_work and str(proposal.get('id') or '').startswith('local:merge:')
    if proposal.get('requires_merge_receipt') or local_replacement or (start_work and merge is not None):
        _p()._require_complete_merge(merge, project_id)
    if merge is not None and proposal_id is not None:
        # A replacement can flatten message IDs into one conversation. Keep
        # the source boundaries recorded when the originals were merged.
        retained = merge['merged']
        source_fields = ('source', 'source_label', 'source_thread_id', 'source_conversation',
                         'participant', 'message_ids', 'source_context_message_ids',
                         'source_scope', 'evidence', 'context_evidence')
        proposal = {**proposal, **{field: retained.get(field) for field in source_fields}}
    if not proposal_in_scope({**proposal, 'project_id': project_id}):
        raise ValueError('This source is no longer linked to the selected project. Refresh Incoming.')
    from distr.core.incoming.source_context import register_source_context, scope_whatsapp_proposal

    proposal = scope_whatsapp_proposal(proposal)
    from distr.core.incoming.media import ensure_proposal_attachments, register_thread_attachments, thread_attachments
    retained_attachments = thread_attachments(chat_id) if merge is not None else []
    if start_work and merge is not None:
        _require_merged_launch_attachments(merge, retained_attachments, int(project_id), client, recover_local=True)

    # Per the owner: a file that cannot be fetched must not block the thread. Fetch
    # leniently, keep what downloaded, log and surface the rest.
    if merge is not None and proposal_id is None:
        attachments = retained_attachments
        failed_attachments = []
    else:
        ensured = ensure_proposal_attachments(proposal, int(project_id), client=client, strict=False)
        attachments = [*retained_attachments, *ensured["attachments"]] if start_work else ensured["attachments"]
        failed_attachments = [
            {"name": str(row.get("name") or "file"), "error": str(row.get("download_error") or row.get("error") or "")}
            for row in ensured.get("failures") or []
        ]
    if merge is not None:
        failed_attachments = _p()._dedupe_preserve([
            *_unresolved_merge_file_failures(merge, [row for row in retained_attachments + attachments if row.get('path')]),
            *failed_attachments,
        ])
    for row in failed_attachments:
        logging.getLogger(__name__).warning(
            "Proposal %s file %r could not be fetched: %s", proposal.get("id"), row.get("name"),
            row.get("download_error") or row.get("error"))
    chat_id = chat_id or ensure_development_thread(
        title=str(proposal.get("title") or "Incoming proposal")[:120],
        starting_question=_p()._proposal_prompt(proposal),
        project_id=int(project_id) if project_id else None,
        source_type="incoming_proposal",
        source_ref=_proposal_handoff_key(proposal),
    )
    from distr.core.kanban.proposal_tickets import bind_proposal_thread_ticket

    # Bind or reuse a Backlog card before start_work so workflow/CLI hooks can
    # move it to In Progress and later QA.
    if not followup:
        bind_proposal_thread_ticket(int(chat_id), {**proposal, "project_id": int(project_id)}, int(project_id))
    if followup:
        from distr.core.incoming.followups import preserve_original_context
        preserve_original_context(int(chat_id))
    register_source_context(int(chat_id), {**proposal, "project_id": int(project_id)})
    ticket_report = register_thread_attachments(int(chat_id), attachments) or {}
    from distr.core.incoming.transcription import prepare_thread_transcripts

    if release_for_transcription:
        _p()._HANDOFF_LOCK.release()
    try:
        transcript_report = prepare_thread_transcripts(int(chat_id))
    finally:
        if release_for_transcription:
            _p()._HANDOFF_LOCK.acquire()
    _record_attachment_report(int(chat_id), failed_attachments, ticket_report, transcript_report=transcript_report)
    if followup:
        from distr.core.incoming.followups import append_followup
        append_followup(int(chat_id), {**proposal, 'project_id': int(project_id)}, start_work=start_work)
    if start_work and not followup:
        from distr.core.settings import load_settings_from_db
        from distr.core.automation.model_route import automation_global_default
        from distr.core.workflow.development_harness import dispatch_development_prompt, development_execution_active

        with get_session() as db:
            chat = db.get(Chat, int(chat_id))
            if chat is None or chat.project_id != int(project_id):
                raise ValueError("The proposal thread does not belong to its linked project.")
            receipt = _chat_params(chat.params).get("incoming_proposal_handoff") or {}
            prior_status = ((_chat_params(chat.params).get("development") or {}).get("execution") or {}).get("status")
        already_started = receipt.get("key") == _proposal_handoff_key(proposal) and receipt.get("started")
        if prior_status in {"failed", "blocked", "waiting", "cancelled"}:
            # An explicit retry resumes the canonical thread, never a duplicate.
            already_started = False
        if not already_started and not development_execution_active(int(chat_id)):
            # Stamp the human/approved start on the bound Backlog ticket so the
            # execution precondition does not stall on waiting_for="owner_go".
            try:
                from distr.core.db.kanban import KanbanTicket
                from distr.core.db.workflow import DevelopmentWorkItem
                from distr.core.work_intake.service import record_ui_ticket_request

                start_route = (
                    "/telegram/proposal/approve"
                    if telegram_chat_id is not None
                    else "/workflows/studio/incoming/proposals/thread"
                )
                with get_session() as db:
                    work_item = db.query(DevelopmentWorkItem).filter(DevelopmentWorkItem.chat_id == int(chat_id)).first()
                    bound_ticket = (
                        db.get(KanbanTicket, int(work_item.local_ticket_id))
                        if work_item and work_item.local_ticket_id
                        else db.query(KanbanTicket)
                        .filter(KanbanTicket.source_chat_id == int(chat_id), KanbanTicket.merged_into_ticket_id.is_(None))
                        .order_by(KanbanTicket.id.desc())
                        .first()
                    )
                    if bound_ticket is not None:
                        record_ui_ticket_request(bound_ticket, start_route)
                        try:
                            from distr.core.kanban.ticket_context_notes import structured_ticket_notes

                            notes = structured_ticket_notes(bound_ticket.context_notes or "") or {}
                            run_limits = notes.get("run_limits") if isinstance(notes.get("run_limits"), dict) else {}
                            if "TOOL_ROUNDS_MAX" not in run_limits:
                                run_limits["TOOL_ROUNDS_MAX"] = 80
                                notes["run_limits"] = run_limits
                                bound_ticket.context_notes = json.dumps(notes, ensure_ascii=False)
                        except Exception:
                            pass
                        db.commit()
            except Exception:
                logging.getLogger(__name__).warning(
                    "Could not record human start on bound ticket for proposal thread %s", chat_id, exc_info=True
                )
            # Keep the source and thread bound even if launch preparation raises.
            _p()._record_proposal_handoff(int(chat_id), proposal, project_id=int(project_id), start_pending=True)
            lease_conflict = _proposal_workspace_conflict(int(project_id), int(chat_id))
            if lease_conflict:
                _schedule_proposal_lease_retry(
                    int(chat_id), proposal, int(project_id),
                    require_review=require_review, telegram_chat_id=telegram_chat_id,
                )
                try:
                    from distr.core.incoming.events import publish_incoming_change as _publish_change

                    _publish_change(event="development_changed", request_id=proposal_id, chat_id=int(chat_id), status="queued")
                except Exception:
                    pass
                return int(chat_id)
            settings_map = load_settings_from_db()
            from distr.core.workflow.execution_router import decide_execution

            project_folder = ""
            project_name = str(proposal.get("project_name") or "")
            with get_session() as db:
                from distr.core.db.projects import Project as _Proj

                proj = db.get(_Proj, int(project_id))
                if proj is not None:
                    project_folder = str(getattr(proj, "folder_location", "") or "")
                    project_name = project_name or str(getattr(proj, "name", "") or "")
            plan = decide_execution(
                source="incoming_proposal",
                proposal=proposal,
                project_id=int(project_id),
                project_hint=project_name,
                project_folder=project_folder,
                resolve_workflow=False,
            )
            complexity = str(plan.get("complexity") or "medium").lower()
            route = automation_global_default(settings_map)
            route.pop("source", None)
            # Honor configured high-complexity model escalation when the proposal is high complexity.
            if complexity == "high":
                high_backend = str(settings_map.get("project_cli_high_backend") or "").strip()
                high_model = str(settings_map.get("project_cli_high_model") or "").strip()
                high_provider = str(settings_map.get("project_cli_high_model_provider") or "").strip()
                if high_backend and high_model:
                    route = {
                        "backend": high_backend,
                        "model_provider": high_provider,
                        "model": high_model,
                    }
            if route:
                route.update(fallback_backend=route['backend'], fallback_model_provider=route.get('model_provider', ''), fallback_model=route.get('model', ''))
                from distr.core.workflow.development_threads import update_development_model_route

                # Persist the automatic handoff's selected model as this thread's
                # explicit route so workflow review steps inherit it as well.
                update_development_model_route(
                    int(chat_id), route_mode="manual", backend=route["backend"],
                    provider=route.get("model_provider", ""), model_name=route.get("model", ""),
                )
            try:
                from distr.core.workflow.canonical_execution import authorize_proposal

                authorize_proposal(
                    proposal,
                    thread_id=int(chat_id),
                    project_id=int(project_id),
                    entry_point="incoming.proposals.handoff.create_proposal_thread",
                )
                execution = dispatch_development_prompt(
                    int(chat_id), _p()._proposal_prompt(proposal),
                    routing_assessment={"source": "incoming_proposal", "route": route, "complexity": complexity,
                                        "adaptive_model_routing": complexity == "high",
                                        "skip_human_checkpoints": True,
                                        "proposal_scope": {key: proposal.get(key) for key in ("title", "description", "tasks")}},
                    dispatch_async=True,
                    **({"telegram_proposal_approval": (_proposal_handoff_key(proposal), telegram_chat_id)}
                       if telegram_chat_id is not None else {}),
                )
                if execution.get("started") is False or execution.get("status") in {"failed", "cancelled", "blocked"}:
                    raise ValueError(execution.get("error") or execution.get("message") or "The proposal work could not be started. Retry from Proposals.")
            except Exception:
                try:
                    _p()._record_proposal_handoff(int(chat_id), proposal, project_id=int(project_id), start_failed=True)
                except Exception:
                    logging.getLogger(__name__).exception("Could not clear pending launch for proposal thread %s", chat_id)
                raise
    _p()._record_proposal_handoff(chat_id, proposal, project_id=int(project_id), started=start_work,
                             merge_ack_ready=merge is not None, followup=bool(followup))
    try:
        from distr.core.trust.receipts import append_receipt

        append_receipt(
            "proposal_handoff_started" if start_work else "proposal_thread_created",
            {
                "proposal_id": str(proposal.get("id") or ""),
                "title": str(proposal.get("title") or "")[:200],
                "project_id": int(project_id) if project_id else None,
                "thread_id": int(chat_id),
                "followup": bool(followup),
                "start_work": bool(start_work),
            },
            work_item_id=f"proposal:{proposal.get('id') or ''}",
            chat_id=int(chat_id),
            thread_id=int(chat_id),
            project_id=int(project_id) if project_id else None,
        )
    except Exception:
        pass
    from distr.core.incoming.events import publish_incoming_change
    publish_incoming_change(event="development_changed", request_id=proposal_id, chat_id=chat_id, status="started" if start_work else "created")
    # Write back to Tensology so the same proposal is not shown twice: pushing a
    # thread here is the same decision as "Send to Decisions" on the site.
    proposal_id = _p()._tensology_id(proposal.get("id"))
    if proposal_id is not None:
        try:
            from distr.core.tensology_client import configured_tensology_client

            configured_tensology_client(source='incoming-thread-receipt').post(
                f'work-requests/{proposal_id}/action', {'action': 'acknowledge_thread', 'thread_id': int(chat_id)},
                idempotency_key=f'proposal-thread-{proposal_id}-{chat_id}')
        except Exception:  # never fail the local thread because the site is down
            logging.getLogger(__name__).warning(
                "Tensology write-back failed for proposal %s", proposal_id, exc_info=True
            )
    _p().drop_cached_proposals(
        keys={_proposal_handoff_key(proposal), str(proposal.get("id") or ""), str(proposal.get("dedupe_key") or "")},
        request_ids=[proposal_id] if proposal_id is not None else [],
    )
    return int(chat_id)
