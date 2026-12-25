"""Check explicitly linked mail and local channel conversations for proposals."""
from email.utils import parseaddr
import logging
import re
import threading

from .project_links import mail_project_links
from .expiry import ACTIVE_STATUSES

logger = logging.getLogger(__name__)
_lock = threading.Lock()
_status = {}


def mail_check_status():
    with _lock:
        return dict(_status)


def start_mail_check():
    """Queue one local linked-proposal check (mail + WhatsApp/Telegram + authority sync)."""
    with _lock:
        if _status.get("source_state") in {"queued", "running"}:
            return dict(_status)
        links = mail_project_links()
        _status.update(source_state="queued", recalibration={"updated": 0})
        threading.Thread(target=_run, args=(links,), name="incoming-linked-check", daemon=True).start()
        return dict(_status)


def _run(links):
    from .events import publish_incoming_change
    from .proposals import invalidate_proposals_list_cache

    with _lock:
        _status["source_state"] = "running"
    updated, failed = 0, False
    settings = {}
    try:
        from distr.core.settings import load_settings_from_db

        settings = load_settings_from_db() or {}
    except Exception:
        settings = {}

    try:
        discovered, discover_failed = _discover_linked_mail()
        failed |= discover_failed
        links = {**discovered, **links}
    except Exception:
        failed = True
        logger.exception("Could not discover linked incoming conversations")

    try:
        if links:
            mail_updated, check_failed = check_linked_mail(links)
            updated += mail_updated
            failed |= check_failed
    except Exception:
        failed = True
        logger.exception("Could not check linked incoming mail")

    remote_rows = []
    try:
        from .proposal_sync import proposal_authority, fetch_remote_proposals

        if proposal_authority(settings):
            remote_rows = fetch_remote_proposals()
    except Exception:
        logger.debug("Could not read canonical proposals before local check", exc_info=True)

    try:
        updated += check_linked_local_proposals(settings, remote_rows=remote_rows)
    except Exception:
        failed = True
        logger.exception("Could not check linked local channel conversations")

    try:
        sync_updated, sync_failed = sync_local_proposals_to_authority(settings, remote_rows=remote_rows)
        updated += sync_updated
        failed |= sync_failed
    except Exception:
        failed = True
        logger.exception("Could not synchronize local proposals")

    invalidate_proposals_list_cache()
    with _lock:
        _status.update(source_state="failed" if failed else "complete", recalibration={"updated": updated})
    publish_incoming_change(status="proposal_sync")


def _discover_linked_mail():
    from .service import list_development_incoming

    incoming = list_development_incoming(limit=250)
    links = {}
    # Inbox items arrive newest first. Use the newest inbound item anchor per
    # linked conversation, including canonical server links from project_links.
    for item in incoming.get("items", []):
        source = item.get("source")
        thread, message = item.get("source_thread_id"), item.get("source_message_id")
        if source not in {"gmail", "mailshot"} or item.get("from_me") or not (thread and message):
            continue
        project = item.get("project_id")
        project_ids = item.get("project_ids")
        if isinstance(project_ids, list):
            unique = {int(value) for value in project_ids if type(value) is int or str(value).isdigit()}
            if len(unique) != 1:
                continue
            project = next(iter(unique))
        if not project:
            continue
        links.setdefault((source, thread), (int(project), str(message)))
    failed = any((incoming.get("channels", {}).get(source) or {}).get("error") for source in ("gmail", "mailshot"))
    return links, failed


def _django_failure(item):
    subject = str(item.get("conversation_label") or "").strip()
    text = str(item.get("text") or "")
    return (not item.get("from_me") and subject.lower().startswith("[django]")
            and re.search(r"\b(?:failed|failure|error|exception)\b", subject, re.I)
            and re.search(r"\btraceback\b", text, re.I))


def check_linked_mail(links):
    from distr.core.settings import load_settings_from_db
    from .proposal_conversation import _mail_conversation
    from .proposal_sync import fetch_remote_proposals
    from . import proposals

    settings = load_settings_from_db()
    projects = {row["id"]: row for row in proposals._candidate_projects(project_ids={link[0] for link in links.values()})}
    saved = proposals.apply_project_corrections(proposals._saved_local_proposals())
    accepted = proposals._accepted_proposal_keys(include_terminal=True)
    covered = proposals._dismissed_message_coverage()
    try:
        remote = fetch_remote_proposals()
    except Exception:
        remote = []
    for row in remote:
        source = row.get("source")
        thread = (row.get("source_conversation") or {}).get("thread_id")
        local = links.get((source, thread))
        project = row.get("project") or {}
        if local and (str(row.get("stored_status") or row.get("status") or "") not in ACTIVE_STATUSES
                      or project.get("decisions_project_id") == local[0]):
            covered.setdefault(f"{source}:{thread}", set()).update(map(str, row.get("source_message_ids") or []))
    updated, failed = 0, False
    for (source, thread), (project_id, message_id) in links.items():
        project = projects.get(project_id)
        if not project:
            continue
        try:
            key = f"{source}:{thread}"
            seen = set(covered.get(key, ()))
            for row in saved:
                if row.get("dedupe_key") != key:
                    continue
                if proposals._proposal_handoff_key(row) not in accepted and row.get("project_id") != project_id:
                    proposals.reassign_proposal_project(row, project_id)
                    updated += 1
                seen.update(map(str, row.get("message_ids") or []))
            items, anchor = _mail_conversation(source, thread, [message_id])
            if not anchor:
                raise LookupError("The linked message is no longer available")
            fresh = [
                {**item, "project_id": project_id, "project_ids": [project_id], "project_links_authoritative": True}
                for item in items if item.get("from_me") or str(item.get("source_message_id")) not in seen
            ]
            incidents = [item for item in fresh if _django_failure(item)]
            classified = []
            for incident in incidents:
                conversation = proposals._group_conversations([incident])[0]
                classified.append(proposals._proposal_from_triage(conversation, project, {
                    "title": f"Investigate {conversation['label'].removeprefix('[Django]').strip()}",
                    "description": "The linked Django alert reports a failed operation. Use the original alert and traceback to investigate.",
                    "tasks": ["Confirm the failed operation and its impact.", "Trace the exception and identify the likely cause.", "Verify the appropriate fix or recovery on the affected workflow."],
                    "priority": "medium",
                }))
            other = [item for item in fresh if item not in incidents]
            if any(not item.get("from_me") for item in other):
                try:
                    classified += proposals._triage_conversations(other, settings, strict=True)
                except Exception:
                    failed = True
                    logger.warning("Could not classify linked %s mail", source, exc_info=True)
            scoped = proposals._scoped_proposals(classified)
            proposals._record_local_proposals(scoped)
            updated += len(scoped)
        except Exception:
            failed = True
            logger.warning("Could not check a linked %s conversation", source, exc_info=True)
    return updated, failed


def _covered_message_ids(proposals_module, remote_rows):
    covered = proposals_module._dismissed_message_coverage()
    for row in remote_rows or []:
        if not isinstance(row, dict):
            continue
        source = row.get("source")
        thread = (row.get("source_conversation") or {}).get("thread_id")
        if source and thread:
            covered.setdefault(f"{source}:{thread}", set()).update(map(str, row.get("source_message_ids") or []))
    return covered


def check_linked_local_proposals(settings, *, remote_rows=None):
    """Triage linked WhatsApp/Telegram conversations not already covered remotely."""
    from .service import list_development_incoming
    from . import proposals as inc

    incoming = list_development_incoming(limit=250, network=False)
    items = incoming.get("items") or []
    covered = _covered_message_ids(inc, remote_rows)
    fresh = []
    for item in items:
        source = str(item.get("source") or "").lower()
        if source not in {"whatsapp", "telegram"}:
            continue
        if not item.get("project_ids") and not item.get("project_id"):
            continue
        source_thread = item.get("source_thread_id")
        message_id = str(item.get("source_message_id") or "")
        if source_thread and message_id in covered.get(f"{source}:{source_thread}", ()):  # pragma: no cover - defensive
            continue
        fresh.append(item)
    if not fresh:
        return 0
    classified = inc._triage_conversations(fresh, settings, strict=False)
    # A newly linked chat can contain months of history. Keep proposals anchored
    # to the latest unhandled inbound window instead of backfilling stale work.
    recent_inbound = {}
    inbound_rows = sorted(
        (item for item in fresh if not item.get("from_me") and item.get("direction") != "outbound"),
        key=lambda row: str(row.get("created_at") or ""),
        reverse=True,
    )
    for item in inbound_rows:
        source = str(item.get("source") or "").lower()
        thread = str(item.get("source_thread_id") or "")
        key = (source, thread)
        bucket = recent_inbound.setdefault(key, [])
        message_id = str(item.get("source_message_id") or "")
        if message_id and message_id not in bucket and len(bucket) < 3:
            bucket.append(message_id)
    recent_ids = {mid for bucket in recent_inbound.values() for mid in bucket}
    if recent_ids:
        classified = [
            proposal for proposal in classified
            if not proposal.get("message_ids") or set(map(str, proposal.get("message_ids") or [])) & recent_ids
        ]
    scoped = inc._scoped_proposals(inc.apply_project_corrections(classified))
    inc._record_local_proposals(scoped)
    return len(scoped)


def sync_local_proposals_to_authority(settings, *, remote_rows=None):
    """Upload saved local proposals to Tensology when it is the configured authority."""
    from . import proposals as inc
    from .proposal_sync import proposal_authority, reconcile

    if not proposal_authority(settings):
        return 0, False
    saved = inc.apply_project_corrections(inc._saved_local_proposals())
    if not saved:
        return 0, False
    remote = remote_rows
    if remote is None:
        from .proposal_sync import fetch_remote_proposals

        remote = fetch_remote_proposals()
    _, result = reconcile(saved, remote)
    uploaded = int(result.get("uploaded") or 0) + int(result.get("updated") or 0)
    failed = bool(result.get("error")) or any(
        isinstance(row, dict) and row.get("reason", "").startswith("This proposal's project is not linked")
        for row in result.get("conflicts") or []
    )
    return uploaded, failed
