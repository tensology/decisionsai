from __future__ import annotations

import json
import getpass
import logging
import platform
import re
import urllib.error
import urllib.parse
import urllib.request
import uuid
import threading
import time
from pathlib import Path
from dataclasses import dataclass
from typing import Any


_LAST_DISCUSSION_POLL = 0.0
_LAST_CONTEXT_POLL = 0.0
_LAST_TICKET_POLL = 0.0
DISCUSSION_POLL_SECONDS = 30
TICKET_POLL_SECONDS = 3  # legacy constant; tickets now arrive by push (distr.core.tensology_stream)
TICKET_POLL_ACTIVE_SECONDS = 3
TICKET_POLL_IDLE_SECONDS = 15
_TICKET_POLL_INTERVAL = TICKET_POLL_IDLE_SECONDS
_LAST_STATE_SYNC = 0.0
STATE_SYNC_SECONDS = 3  # local-only thread state check; Tensology is called only on change
TENSOLOGY_LIVE_TICKET_STATUSES = (
    "awaiting_setup,awaiting_decisions,queued,development,testing,refinement,retesting,verification,blocked"
)
TENSOLOGY_LIVE_TICKET_STATUS_SET = frozenset(TENSOLOGY_LIVE_TICKET_STATUSES.split(","))
_TENSOLOGY_TICKETS: dict[int, dict[str, Any]] = {}
_ORPHANED_TENSOLOGY_THREADS: dict[int, str] = {}
_MEDIA_INCOMPLETE_UNREPORTED: set[int] = set()
_TENSOLOGY_TICKETS_LOCK = threading.Lock()
_TICKET_PROCESS_LOCK = threading.Lock()
ATTACHMENT_MAX_BYTES = 15 * 1024 * 1024
IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg", ".heic", ".tif", ".tiff"})
# Sentinel used when reporting a routing block before any thread exists. PATCH
# updates status without claiming, so a later real thread can still POST-claim.
ROUTE_BLOCKED_THREAD_ID = "decisions-route-blocked"


class TensologyApiError(RuntimeError):
    def __init__(self, message: str, *, status: int = 0, code: str = "request_failed"):
        super().__init__(message)
        self.status = status
        self.code = code


@dataclass(slots=True)
class TensologyClient:
    base_url: str
    api_key: str
    source: str = "decisionsai"
    timeout: int = 30

    def _request(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        approved: bool = False,
    ) -> Any:
        url = f"{self.base_url.rstrip('/')}/api/integrations/v1/{path.lstrip('/')}"
        if query:
            clean = {key: value for key, value in query.items() if value not in (None, "")}
            if clean:
                url += "?" + urllib.parse.urlencode(clean, doseq=True)
        encoded = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
            "X-Request-ID": str(uuid.uuid4()),
            "X-Tensology-Source": self.source,
        }
        if encoded is not None:
            headers["Content-Type"] = "application/json"
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        if approved:
            headers["X-Tensology-Approval"] = "explicit"
        request = urllib.request.Request(url, data=encoded, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                envelope = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                envelope = json.loads(exc.read().decode("utf-8"))
                error = envelope.get("error") or {}
                message = error.get("message") or str(exc)
                code = error.get("code") or "http_error"
            except Exception:
                message, code = str(exc), "http_error"
            raise TensologyApiError(message, status=exc.code, code=code) from exc
        except Exception as exc:
            raise TensologyApiError(str(exc), code="unavailable") from exc
        error = envelope.get("error")
        if error:
            raise TensologyApiError(error.get("message", "Tensology request failed"), code=error.get("code", "request_failed"))
        return envelope.get("data")

    def download(self, location: str, destination: Path, *, max_bytes: int = ATTACHMENT_MAX_BYTES, metadata: dict | None = None) -> int:
        """Download a ticket attachment. The API key is only ever sent to the Tensology host."""
        base = urllib.parse.urlsplit(self.base_url)
        if location.startswith(("http://", "https://")):
            url = location
        elif location.startswith("/"):
            url = f"{self.base_url.rstrip('/')}{location}"
        else:
            url = f"{self.base_url.rstrip('/')}/api/integrations/v1/{location.lstrip('/')}"
        target = urllib.parse.urlsplit(url)
        headers = {"Accept": "*/*", "X-Request-ID": str(uuid.uuid4()), "X-Tensology-Source": self.source}
        if target.netloc.lower().removeprefix("www.") == base.netloc.lower().removeprefix("www."):
            headers["Authorization"] = f"Bearer {self.api_key}"
        destination = Path(destination)
        partial = destination.with_name(destination.name + ".part")
        request = urllib.request.Request(url, method="GET", headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                if metadata is not None:
                    metadata['content_type'] = response.headers.get('Content-Type', '')
                    metadata['cache_sha256'] = response.headers.get('X-Incoming-Cache-SHA256', '')
                declared = response.headers.get("Content-Length") if getattr(response, "headers", None) else None
                if declared and str(declared).isdigit() and int(declared) > max_bytes:
                    raise TensologyApiError(f"Attachment is larger than {max_bytes} bytes.", code="attachment_too_large")
                total = 0
                with open(partial, "wb") as handle:
                    while True:
                        chunk = response.read(65536)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > max_bytes:
                            raise TensologyApiError(f"Attachment is larger than {max_bytes} bytes.", code="attachment_too_large")
                        handle.write(chunk)
            if total == 0:
                raise TensologyApiError("Attachment download was empty.", code="attachment_empty")
            partial.replace(destination)
            return total
        except urllib.error.HTTPError as exc:
            raise TensologyApiError(f"Attachment download failed: HTTP {exc.code}", status=exc.code, code="attachment_http_error") from exc
        except TensologyApiError:
            raise
        except Exception as exc:
            raise TensologyApiError(f"Attachment download failed: {exc}", code="attachment_unavailable") from exc
        finally:
            if partial.exists():
                partial.unlink()

    def restore_attachment(self, location: str, path: Path, *, sha256: str, mime_type: str) -> dict:
        """Stream a verified original back to its exact canonical proposal source."""
        import hashlib
        import re

        target = urllib.parse.urlsplit(location)
        query = urllib.parse.parse_qs(target.query)
        if target.scheme or target.netloc or not re.fullmatch(r'work-requests/[1-9][0-9]*/attachment', target.path):
            raise TensologyApiError('Unsupported source attachment scope.', code='invalid_attachment')
        if set(query) - {'snapshot_id', 'attachment_index'} or not query.get('snapshot_id'):
            raise TensologyApiError('Missing or invalid source attachment selector.', code='invalid_attachment')
        if any(len(values) != 1 or not values[0].isdigit() for values in query.values()):
            raise TensologyApiError('Invalid source attachment selector.', code='invalid_attachment')
        path = Path(path)
        size = path.stat().st_size
        if not 0 < size <= 512 * 1024 * 1024:
            raise TensologyApiError('Original attachment exceeds the media limit.', code='invalid_attachment')
        with path.open('rb') as stream:
            if hashlib.file_digest(stream, 'sha256').hexdigest() != sha256:
                raise TensologyApiError('Original attachment changed before restoration.', code='invalid_attachment')
        boundary = 'decisions-' + uuid.uuid4().hex
        name = path.name.replace('"', '').replace('\r', '').replace('\n', '')
        mime = str(mime_type or 'application/octet-stream').split(';')[0].strip()
        if '\r' in mime or '\n' in mime:
            raise TensologyApiError('Invalid attachment MIME type.', code='invalid_attachment')
        prefix = (f'--{boundary}\r\nContent-Disposition: form-data; name="sha256"\r\n\r\n{sha256}\r\n'
                  f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
                  f'Content-Type: {mime}\r\n\r\n').encode()
        suffix = f'\r\n--{boundary}--\r\n'.encode()

        def chunks():
            yield prefix
            with path.open('rb') as source:
                while chunk := source.read(65536):
                    yield chunk
            yield suffix

        url = f"{self.base_url.rstrip('/')}/api/integrations/v1/{location}"
        request = urllib.request.Request(url, data=chunks(), method='POST', headers={
            'Authorization': f'Bearer {self.api_key}', 'Accept': 'application/json',
            'Content-Type': f'multipart/form-data; boundary={boundary}',
            'Content-Length': str(len(prefix) + size + len(suffix)),
            'X-Request-ID': str(uuid.uuid4()), 'X-Tensology-Source': self.source,
        })
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                envelope = json.loads(response.read())
            if envelope.get('error'):
                raise TensologyApiError('Canonical attachment restoration was rejected.', code='attachment_restore_failed')
            return envelope.get('data') or {}
        except urllib.error.HTTPError as exc:
            raise TensologyApiError(f'Canonical attachment restoration failed: HTTP {exc.code}',
                                   status=exc.code, code='attachment_restore_failed') from exc

    def get(self, path: str, query: dict[str, Any] | None = None) -> Any:
        return self._request("GET", path, query=query)

    def post(self, path: str, body: dict[str, Any], *, idempotency_key: str, approved: bool = False) -> Any:
        return self._request("POST", path, body=body, idempotency_key=idempotency_key, approved=approved)

    def patch(
        self,
        path: str,
        body: dict[str, Any],
        *,
        idempotency_key: str,
        approved: bool = False,
    ) -> Any:
        return self._request(
            "PATCH",
            path,
            body=body,
            idempotency_key=idempotency_key,
            approved=approved,
        )

    def release_dead_ticket_thread(self, ticket_id: int, dead_thread_id: str | int) -> Any:
        """Explicitly attest that this claim's thread is dead or closed; never start work."""
        dead_id = str(dead_thread_id or '').strip()
        if not dead_id or len(dead_id) > 120:
            raise ValueError('A dead or closed thread ID is required.')
        return self.patch(
            f'tickets/{int(ticket_id)}/execution',
            {'thread_id': '', 'replace_dead_thread_id': dead_id},
            idempotency_key=f'tensology-ticket-{int(ticket_id)}-release-dead-{dead_id}',
        )

    def claim_ticket_thread(self, ticket_id: int, thread_id: str | int, *,
                            decisions_project_id: str | int,
                            replace_dead_thread_id: str | int | None = None) -> Any:
        """Claim a thread without starting it, optionally attesting the old thread is dead."""
        new_id = str(thread_id or '').strip()
        if not new_id or len(new_id) > 120:
            raise ValueError('A new thread ID is required.')
        body = {'thread_id': new_id, 'decisions_project_id': str(decisions_project_id), 'status': 'queued'}
        dead_id = None
        if replace_dead_thread_id is not None:
            dead_id = str(replace_dead_thread_id or '').strip()
            if not dead_id or len(dead_id) > 120 or dead_id == new_id:
                raise ValueError('A different dead or closed thread ID is required.')
            body['replace_dead_thread_id'] = dead_id
        return self.post(
            f'tickets/{int(ticket_id)}/execution', body,
            idempotency_key=f'tensology-ticket-{int(ticket_id)}-claim-{new_id}-from-{dead_id or "unclaimed"}',
        )

    def delete(self, path: str, *, idempotency_key: str | None = None) -> Any:
        return self._request("DELETE", path, idempotency_key=idempotency_key)


def configured_tensology_client(source: str = "decisionsai") -> TensologyClient:
    from distr.core.settings import load_settings_from_db

    settings = load_settings_from_db()
    if not settings.get("tensology_enabled"):
        raise TensologyApiError("Enable Tensology API in Settings before using Tensology tools.", code="not_configured")
    key = str(settings.get("tensology_key") or "").strip()
    if not key:
        raise TensologyApiError("Save a Tensology API key in Settings first.", code="not_configured")
    return TensologyClient(
        base_url=str(settings.get("tensology_url") or "https://www.tensology.com"),
        api_key=key,
        source=source,
    )


def fetch_pending_work_requests(*, include_decided: bool = False, strict: bool = False) -> list[dict[str, Any]]:
    """Pending Tensology work proposals awaiting a decision (queue / send / dismiss).

    Best-effort: never raises for a missing key or a Tensology outage, so it is safe
    to call while building the day plan.
    """
    try:
        client = configured_tensology_client()
    except TensologyApiError:
        if strict:
            raise
        return []
    rows: dict[str, dict[str, Any]] = {}
    # The all-status endpoint is bounded. Fetch pending independently so a
    # collection with an old start date cannot be crowded out by newer history.
    for status in (["pending", "all"] if include_decided else ["pending"]):
        try:
            data = client.get("work-requests", query={"status": status})
        except TensologyApiError:
            if strict:
                raise
            continue
        if strict and not isinstance(data, list):
            raise TensologyApiError("Tensology returned an invalid proposal collection.")
        for item in data if isinstance(data, list) else []:
            if isinstance(item, dict) and item.get('id') is not None:
                rows[str(item['id'])] = item
    return list(rows.values())


def decide_work_request(proposal_id: int, action: str, *, source: str = "", telegram_chat_id: int | str | None = None,
                        merge_revision: str | None = None, decisions_ticket_id: int | None = None) -> dict[str, Any]:
    """Queue, send to Decisions, dismiss, or mark a Decisions-origin proposal as already accepted."""
    normalized = str(action or "").strip().lower()
    aliases = {"run": "send_to_decisions", "ticket": "queue", "queue": "queue",
               "dismiss": "dismiss", "send": "send_to_decisions", "send_to_decisions": "send_to_decisions"}
    resolved = aliases.get(normalized, normalized)
    if resolved not in {"queue", "send_to_decisions", "dismiss", "accept_linked"}:
        raise TensologyApiError("Action must be run, queue, dismiss, or accept_linked.", code="invalid_action")
    client = configured_tensology_client()
    body = {"action": resolved}
    if merge_revision is not None:
        if resolved != "dismiss" or not re.fullmatch(r"[a-f0-9]{64}", merge_revision):
            raise ValueError("The saved source revision is invalid. Review the merge before retrying.")
        # An older server must reject the request rather than ignore the guard.
        body = {"action": "dismiss_merge_source", "merge_revision": merge_revision}
    if decisions_ticket_id is not None:
        body["decisions_ticket_id"] = int(decisions_ticket_id)
    if source == "telegram":
        from distr.core.incoming.telegram_updates import _recipient_id

        body["source"] = "telegram"
        if recipient := _recipient_id(telegram_chat_id):
            body["approval_telegram_chat_id"] = recipient
    return client.post(
        f"work-requests/{int(proposal_id)}/action",
        body,
        idempotency_key=(f"merge-dismiss-{int(proposal_id)}-{merge_revision}" if merge_revision
                         else f"work-request-{int(proposal_id)}-{resolved}"),
    )


def create_merged_work_request(payload: dict[str, Any], *, idempotency_key: str | None = None) -> dict[str, Any]:
    """Create a pending Tensology work proposal for a Decisions Incoming merge."""
    client = configured_tensology_client(source="incoming-merge")
    body = dict(payload or {})
    merged_from = body.get("merged_from") or []
    idem = idempotency_key or "merge-" + "-".join(str(item) for item in merged_from[:8])
    return client.post("work-requests", body, idempotency_key=idem[:120])


def create_curated_work_request(payload: dict[str, Any], *, idempotency_key: str | None = None) -> dict[str, Any]:
    """Create a pending Tensology work proposal that Decisions curated itself (root cause and fix plan
    included) from a message already in Tensology's Incoming. Tensology shows it in Incoming and
    sends its Telegram card through the normal proposal notification."""
    client = configured_tensology_client(source="client-issue")
    body = {**dict(payload or {}), "curated": True}
    idem = idempotency_key or "curated-" + str((body.get("source") or {}).get("message_ids"))[:100]
    return client.post("work-requests", body, idempotency_key=idem[:120])


_PROPOSAL_DECISION_RE = re.compile(r"^\s*(create\s+(?:a\s+)?ticket|run|queue|dismiss|send)\s+(all|#?[0-9]+)\s*$", re.IGNORECASE)
_PROPOSAL_VERB_ACTION = {
    "run": "send_to_decisions",
    "send": "send_to_decisions",
    "queue": "queue",
    "dismiss": "dismiss",
}
_PROPOSAL_ACTION_PHRASE = {
    "send_to_decisions": "queued for Decisions",
    "queue": "sent to the ticket queue",
    "dismiss": "dismissed",
}


def handle_proposal_decision_reply(text: str, *, source: str = "", telegram_chat_id: int | str | None = None) -> str | None:
    """Resolve an explicit Telegram reference, or an existing non-Telegram list command.

    Returns a short human acknowledgement, or None when the text is not a proposal
    decision (so other handlers keep it).
    """
    match = _PROPOSAL_DECISION_RE.match(str(text or ""))
    if not match:
        return None
    verb = match.group(1).lower()
    action = "send_to_decisions" if verb.startswith("create") else _PROPOSAL_VERB_ACTION[verb]
    target = match.group(2).lower()
    if source == "telegram" and not target.startswith("#"):
        return "Ask for proposals and use the review buttons, or include the proposal reference, such as run #123."

    proposals = fetch_pending_work_requests()
    if not proposals:
        return "There are no Tensology proposals waiting right now."
    if target.startswith("#"):
        reference = target[1:].lstrip("0")
        selected = next((proposal for proposal in proposals if str(proposal.get("id")) == reference), None)
        if selected is None:
            return f"Proposal {target} is no longer waiting. Ask for proposals to review the current list."
        chosen = [selected]
    elif target == "all":
        chosen = proposals
    else:
        index = int(target)
        if index < 1 or index > len(proposals):
            return f"There's no proposal {index}. {len(proposals)} are waiting."
        chosen = [proposals[index - 1]]

    applied, failed = [], []
    for proposal in chosen:
        title = " ".join(str(proposal.get("title") or "").split()) or f"proposal {proposal.get('id')}"
        try:
            from distr.core.incoming.proposals import _from_tensology, dismiss_proposal, record_remote_proposal_decision

            shaped = _from_tensology(proposal) or {
                "id": f"tensology:{int(proposal['id'])}",
                "dedupe_key": f"tensology:{int(proposal['id'])}",
                "message_ids": [],
                "title": title,
                "source": str(proposal.get("source") or ""),
                "source_thread_id": str((proposal.get("source_conversation") or {}).get("thread_id") or ""),
            }
            if action == "dismiss":
                # Shared dismiss: local ledger first, then Tensology, then UI refresh.
                dismiss_proposal(shaped)
            else:
                approval = {"source": source} if source == "telegram" else {}
                if approval and telegram_chat_id is not None:
                    approval["telegram_chat_id"] = telegram_chat_id
                decide_work_request(int(proposal["id"]), action, **approval)
                # Mirror Tensology's decision locally so intake cannot recreate it.
                record_remote_proposal_decision({
                    "request_id": int(proposal["id"]),
                    "status": "sent_to_decisions" if action == "send_to_decisions" else "approved",
                    "source": shaped.get("source"),
                    "thread_id": shaped.get("source_thread_id"),
                    "message_ids": shaped.get("message_ids") or [],
                    "title": title,
                })
                from distr.core.incoming.events import publish_incoming_change
                publish_incoming_change(request_id=int(proposal["id"]), status="accepted")
            applied.append(title)
        except Exception as exc:
            failed.append(f"{title} ({exc})")

    phrase = _PROPOSAL_ACTION_PHRASE[action]
    if not applied:
        return f"I couldn't action those proposals: {'; '.join(failed)}"
    summary = f"Done — {len(applied)} proposal(s) {phrase}: {'; '.join(applied)}."
    if failed:
        summary += f" Not applied: {'; '.join(failed)}."
    return summary


def send_tensology_heartbeat() -> None:
    """Keep the configured Tensology connection visibly online."""
    from distr.core.settings import load_settings_from_db

    settings = load_settings_from_db()
    provider = str(
        settings.get("project_cli_medium_model_provider")
        or settings.get("project_cli_medium_backend")
        or "codex"
    ).strip().lower()
    model = str(settings.get("project_cli_medium_model") or "auto").strip()
    remote = configured_tensology_client(source="decisionsai-heartbeat")._request(
        "POST",
        "presence",
        body={
            "machine_name": platform.node(),
            "account_username": getpass.getuser(),
            "default_provider": provider,
            "default_model": model,
        },
    )
    if not isinstance(remote, dict):
        return
    remote_provider = str(remote.get("default_provider") or "").strip().lower()
    remote_model = str(remote.get("default_model") or "").strip()
    if not remote_provider or not remote_model:
        return
    from distr.core.project_cli_backends import normalize_backend_id
    from distr.core.settings import save_settings_to_db

    remote_provider = normalize_backend_id(remote_provider)
    if (provider, model) == (remote_provider, remote_model):
        return
    # Presence is a report, not a routing authority: only seed the local medium
    # route from Tensology when it has never been configured locally.
    local_backend = str(settings.get("project_cli_medium_backend") or "").strip()
    local_model = str(settings.get("project_cli_medium_model") or "").strip().lower()
    if local_backend and local_model not in {"", "auto"}:
        import logging

        logging.getLogger(__name__).info(
            "Tensology presence suggested medium route %s/%s; keeping locally configured route.",
            remote_provider,
            remote_model,
        )
        return
    save_settings_to_db({
        "project_cli_medium_backend": remote_provider,
        "project_cli_medium_model": remote_model,
    })


def process_tensology_discussion_assessments(*, force: bool = False) -> int:
    """Run bounded local LAYA shadow assessments without granting mutation authority."""
    global _LAST_DISCUSSION_POLL
    now = time.monotonic()
    if not force and now - _LAST_DISCUSSION_POLL < DISCUSSION_POLL_SECONDS:
        return 0
    _LAST_DISCUSSION_POLL = now
    client = configured_tensology_client(source="decisionsai-laya-shadow")
    pending = client.get("discussion-assessments")
    if not isinstance(pending, list):
        return 0
    from distr.core.laya_runtime import LAYA_VERSION, assess_discussion

    completed = 0
    for item in pending[:10]:
        assessment_id = item.get("id") if isinstance(item, dict) else None
        if not assessment_id:
            continue
        try:
            result = assess_discussion(item)
        except Exception as exc:
            result = {
                "status": "failed",
                "version": LAYA_VERSION,
                "latency_ms": 0,
                "error": str(exc)[:500],
            }
        client.post(
            f"discussion-assessments/{assessment_id}",
            result,
            idempotency_key=f"laya-shadow-{assessment_id}",
        )
        completed += 1
    return completed


def process_tensology_discussion_context(*, force: bool = False) -> int:
    """Fulfil signed read-only repository searches for scoped discussion assessments."""
    global _LAST_CONTEXT_POLL
    now = time.monotonic()
    if not force and now - _LAST_CONTEXT_POLL < DISCUSSION_POLL_SECONDS:
        return 0
    _LAST_CONTEXT_POLL = now
    client = configured_tensology_client(source="decisionsai-discussion-context")
    pending = client.get("discussion-context")
    if not isinstance(pending, list):
        return 0
    from distr.core.agent.tools.integrations.tensology_workspace import TensologyWorkspaceTool

    completed = 0
    tool = TensologyWorkspaceTool()
    for request in pending[:10]:
        assessment_id = request.get("assessment_id") if isinstance(request, dict) else None
        tasks = request.get("tasks") if isinstance(request, dict) else None
        if not assessment_id:
            continue
        evidence = []
        errors = []
        for task in (tasks or [])[:8]:
            raw = tool._run(
                action="repository_search",
                params={
                    "project_id": request.get("project_id"),
                    "repository_id": task.get("repository_id"),
                    "query": task.get("query"),
                    "context_token": task.get("context_token"),
                    "source": "decisionsai-discussion-context",
                },
            )
            try:
                result = json.loads(raw)
            except (TypeError, json.JSONDecodeError):
                errors.append(str(raw)[:500])
                continue
            for match in result.get("matches") or []:
                snippets = match.get("snippets") or [{"line": 1, "text": "Filename matched the scoped query."}]
                for snippet in snippets:
                    evidence.append({
                        "repository_id": task.get("repository_id"),
                        "repository_name": task.get("repository_name"),
                        "path": match.get("path"),
                        "line": snippet.get("line") or 1,
                        "text": snippet.get("text") or "",
                    })
                    if len(evidence) == 50:
                        break
                if len(evidence) == 50:
                    break
            if len(evidence) == 50:
                break
        body = {"status": "complete", "evidence": evidence}
        if not tasks:
            body = {"status": "failed", "error": "No registered repository on this connected machine is in ticket scope."}
        elif not evidence:
            body = {"status": "failed", "error": "No repository evidence matched the scoped ticket query."}
        if errors and not evidence:
            body = {"status": "failed", "error": errors[0]}
        client.post(
            f"discussion-context/{assessment_id}",
            body,
            idempotency_key=f"discussion-context-{assessment_id}",
        )
        completed += 1
    return completed


def _tensology_thread_identity(ticket: dict[str, Any]) -> str:
    from distr.core.workflow.development_threads import development_identity_key

    project_id = int(ticket.get("project_id") or 0)
    return development_identity_key(
        board_provider="tensology",
        board_key=f"tensology:{project_id}",
        board_ticket_key=str(ticket.get("reference") or ""),
    )


def _root_thread_id(chat_id: int) -> int:
    """A ticket can point at a reply turn inside a thread; follow-ups belong to the thread itself."""
    from distr.core.db import Chat, get_session

    seen: set[int] = set()
    current = int(chat_id)
    with get_session() as db:
        while current not in seen:
            seen.add(current)
            row = db.get(Chat, current)
            if row is None or row.parent_id is None:
                return current
            current = int(row.parent_id)
    return current


def _existing_tensology_thread(ticket: dict[str, Any]) -> int | None:
    """Dedupe by Tensology ticket: a thread already claimed for this ticket is never recreated."""
    from distr.core.db import get_session
    from distr.core.db.workflow import DevelopmentWorkItem
    from distr.core.kanban.proposal_tickets import find_thread_for_tensology_ticket

    reused = find_thread_for_tensology_ticket(ticket)
    if reused is not None:
        return _root_thread_id(int(reused))
    claimed = str(ticket.get("decisions_thread_id") or "").strip()
    if claimed.isdigit():
        return _root_thread_id(int(claimed))
    identity = _tensology_thread_identity(ticket)
    if not identity:
        return None
    with get_session() as db:
        row = db.query(DevelopmentWorkItem).filter(
            DevelopmentWorkItem.identity_key == identity
        ).first()
        proposal_id = (ticket.get('source_metadata') or {}).get('incoming_proposal_id')
        if row is None and str(proposal_id or '').isdigit():
            row = db.query(DevelopmentWorkItem).filter(
                DevelopmentWorkItem.identity_key == f'source:incoming_proposal:tensology:{int(proposal_id)}'
            ).first()
        return int(row.chat_id) if row else None


def _tensology_thread_unavailable(
    chat_id: int, project_id: int | None, *, require_existing: bool = False,
) -> bool:
    from distr.core.db import Chat, get_session

    if project_id is None and not require_existing:
        return False
    with get_session() as db:
        chat = db.get(Chat, chat_id)
        if chat is None:
            return require_existing
        return project_id is not None and chat.project_id is not None and chat.project_id != project_id


def _resolve_tensology_project(ticket: dict[str, Any]):
    """Match the local project by ``decisions_project_id`` first, then by exact (case-insensitive) name."""
    from distr.core.db import get_session
    from distr.core.db.projects import Project

    raw_id = str(ticket.get("decisions_project_id") or "").strip()
    name = str(ticket.get("project_name") or "").strip()
    with get_session() as db:
        project = None
        if raw_id.isdigit():
            project = db.get(Project, int(raw_id))
            if project is not None and project.deleted_at is not None:
                return None
        if project is None and ticket.get('connection_id'):
            return None  # Customer mappings are explicit; a same-name project is not an execution target.
        if project is None and name:
            project = db.query(Project).filter(Project.deleted_at.is_(None), Project.name.ilike(name)).first()
        if project is None:
            return None
        snapshot = {
            "id": int(project.id),
            "name": project.name,
            "folder_location": project.folder_location or "",
            "start_time_tracker": bool(project.start_time_tracker),
            "coding_backend": str(getattr(project, "coding_backend", "") or "").strip(),
            "coding_backend_model": str(getattr(project, "coding_backend_model", "") or "").strip(),
        }
    folder = Path(snapshot["folder_location"]).expanduser() if snapshot["folder_location"] else None
    if not folder or not folder.is_dir():
        return None
    return snapshot


def _usable_repository_folder(raw_path: str, search_roots: list[Path] | None = None) -> Path | None:
    """Use the registered path when it exists here, otherwise the same folder name beside other local projects."""
    folder = Path(raw_path).expanduser()
    if folder.is_dir():
        return folder
    name = folder.name
    if not name or name in {".", ".."}:
        return None
    roots = _local_project_roots() if search_roots is None else search_roots
    matches: list[Path] = []
    for root in roots:
        if not root.is_dir():
            continue
        for pattern in (name, f"*/{name}"):
            for candidate in root.glob(pattern):
                if not candidate.is_dir() or "OLD" in candidate.parts or candidate in matches:
                    continue
                matches.append(candidate)
    if len(matches) == 1:
        return matches[0]
    return None


def _local_project_roots() -> list[Path]:
    """Parents of project folders already on this machine."""
    from distr.core.db import get_session
    from distr.core.db.projects import Project

    roots: list[Path] = []
    seen: set[Path] = set()
    with get_session() as db:
        locations = db.query(Project.folder_location).all()
    for (location,) in locations:
        if not location:
            continue
        parent = Path(location).expanduser().parent
        if parent in seen or not parent.is_dir():
            continue
        seen.add(parent)
        roots.append(parent)
    return roots


def _ticket_repository_folder(client: TensologyClient, ticket: dict[str, Any]) -> Path | None:
    """Return the repository directory on this machine, including when the registered path has moved."""
    raw_project_id = str(ticket.get("project_id") or "").strip()
    if not raw_project_id.isdigit():
        return None
    try:
        repositories = client.get("repositories", query={"project_id": int(raw_project_id)})
    except Exception:
        repositories = []
    if not isinstance(repositories, list):
        repositories = []
    for repository in repositories:
        if not isinstance(repository, dict):
            continue
        raw_path = str(repository.get("local_path_hint") or "").strip()
        if not raw_path:
            continue
        folder = _usable_repository_folder(raw_path)
        if folder is not None:
            return folder
    for domain in (ticket.get("project_dev_domain"), ticket.get("project_domain")):
        domain = str(domain or "").strip().lower().removeprefix("https://").removeprefix("http://").strip("/")
        if not domain:
            continue
        for candidate in (domain, domain if domain.startswith("www.") else f"www.{domain}"):
            folder = _usable_repository_folder(candidate)
            if folder is not None:
                return folder
    return None


def _settings_high_route() -> tuple[str, str]:
    """Return the hosted high coding route from Decisions settings."""
    from distr.core.db import Settings, get_session

    with get_session() as db:
        row = db.query(Settings).first()
        if row is None:
            return "", ""
        return (
            str(row.project_cli_high_backend or "").strip(),
            str(row.project_cli_high_model or "").strip(),
        )


def _create_tensology_project(client: TensologyClient, ticket: dict[str, Any]) -> dict[str, Any] | None:
    """Create or repair the local project from the Tensology repository path and the high route."""
    from distr.core.db import get_session
    from distr.core.db.projects import Project
    from distr.core.project_cli_backends.timing import is_local_model_route, resolve_pi_model_provider

    name = str(ticket.get("project_name") or "").strip()
    folder = _ticket_repository_folder(client, ticket)
    if not name or folder is None:
        return None
    backend, model = _settings_high_route()
    # Pi runs OpenRouter-style ``vendor/model`` ids through OpenRouter, not
    # through a provider named after the vendor prefix.
    provider = resolve_pi_model_provider(model) if backend.lower() == "pi" and "/" in model else backend
    if not backend or not model or is_local_model_route(backend_id=backend, model=model, provider=provider):
        return None
    with get_session() as db:
        source_id = str(ticket.get("decisions_project_id") or "").strip()
        source = db.get(Project, int(source_id)) if source_id.isdigit() else None
        if source is not None and source.deleted_at is not None:
            return None
        project = db.query(Project).filter(Project.name.ilike(name)).first()
        if project is not None and project.deleted_at is not None:
            return None
        if project is None:
            db.add(Project(
                name=name,
                folder_location=str(folder),
                coding_backend=backend,
                coding_backend_model=model,
                start_time_tracker=True,
                in_use=False,
            ))
        else:
            current = Path(project.folder_location or "").expanduser()
            if current.is_dir():
                return None
            project.folder_location = str(folder)
            project.coding_backend = backend
            project.coding_backend_model = model
    return _resolve_tensology_project(ticket)


class TensologyRouteError(TensologyApiError):
    """The project has no usable (non-local) route; never fall back to a local free model."""


def _tensology_project_route(project: dict[str, Any]) -> dict[str, str]:
    """Return the project's configured route or raise; local/free models (pi/ollama) are refused."""
    from distr.core.project_cli_backends.timing import is_local_model_route, resolve_pi_model_provider

    backend = str(project.get("coding_backend") or "").strip().lower()
    model = str(project.get("coding_backend_model") or "").strip()
    name = str(project.get("name") or "project")
    if not backend or not model:
        raise TensologyRouteError(
            f"No default coding route is configured for '{name}'. Set a non-local backend and model on the "
            "DecisionsAI project before this ticket can run.",
            code="route_not_configured",
        )
    configured_provider = str(project.get("coding_backend_provider") or project.get("model_provider") or "").strip()
    provider = (
        resolve_pi_model_provider(model, configured_provider)
        if backend == "pi" and "/" in model
        else (configured_provider.lower() or backend)
    )
    if is_local_model_route(backend_id=backend, model=model, provider=provider):
        raise TensologyRouteError(
            f"'{name}' is routed to a local free model ({backend}/{model}), which is not allowed for "
            "Tensology tickets. Choose a hosted backend/model for this project.",
            code="route_not_allowed",
        )
    return {"backend": backend, "provider": provider, "model": model}


def _local_api_post(path: str, body: dict[str, Any], *, timeout: float = 15) -> dict[str, Any]:
    from distr.gui.web.security import INTERNAL_AUTH_HEADER, get_internal_api_token

    encoded = json.dumps(body).encode("utf-8")
    request = urllib.request.Request(
        f"http://127.0.0.1:8765/api/{path.lstrip('/')}",
        data=encoded,
        method="POST",
        headers={
            "Content-Type": "application/json",
            INTERNAL_AUTH_HEADER: get_internal_api_token(),
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:1000]
        raise TensologyApiError(
            f"DecisionsAI thread creation failed: {detail or exc.reason}",
            status=exc.code,
            code="local_dispatch_failed",
        ) from exc


_OPS_INCIDENT_RE = re.compile(
    r"(?:\b(?:http|status|error)\s*(?:code\s*)?50[0234]\b"
    r"|\b50[0234]\s+(?:internal\s+server\s+error|bad\s+gateway|service\s+unavailable|gateway\s+time-?out)"
    r"|\binternal\s+server\s+error\b"
    r"|\bconnection\s+refused\b|\bconnectionrefusederror\b|\becconnrefused\b"
    r"|\bservice\s+(?:is\s+)?(?:down|unavailable|unreachable|not\s+responding)\b"
    r"|\bsite\s+(?:is\s+)?down\b|\boutage\b"
    r"|\b(?:redis|postgres(?:ql)?|mysql|database|db|cache|celery|rabbitmq)\b[^.\n]{0,60}"
    r"\b(?:refused|unavailable|down|timed?\s*out|connection\s+error|not\s+reachable)\b"
    r"|\boperationalerror\b|\bdjango\b[^.\n]{0,40}\berror\s+email\b)",
    re.IGNORECASE,
)


def _ticket_text(ticket: dict[str, Any]) -> str:
    tasks = ticket.get("tasks") if isinstance(ticket.get("tasks"), list) else []
    criteria = ticket.get("success_criteria") if isinstance(ticket.get("success_criteria"), list) else []
    return "\n".join(
        str(value or "")
        for value in (
            ticket.get("title"),
            ticket.get("description"),
            ticket.get("implementation_plan"),
            *tasks,
            *criteria,
        )
    )


def _is_ops_incident(ticket: dict[str, Any]) -> bool:
    """Runtime/ops incidents (500s, service down, connection refused)."""
    return bool(_OPS_INCIDENT_RE.search(_ticket_text(ticket)))


def _repo_default_branch(folder: str | Path | None) -> str:
    """Detect the repository's default branch instead of assuming ``main``."""
    import subprocess

    path = Path(str(folder or "")).expanduser()
    if not str(folder or "").strip() or not path.is_dir():
        return "main"

    def git(*args: str) -> str:
        try:
            result = subprocess.run(
                ["git", "-C", str(path), *args],
                capture_output=True,
                text=True,
                timeout=5,
            )
        except Exception:
            return ""
        return result.stdout.strip() if result.returncode == 0 else ""

    remote_head = git("symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD")
    if remote_head:
        return remote_head.split("/", 1)[-1] or "main"
    for candidate in ("main", "master"):
        if git("rev-parse", "--verify", "--quiet", f"refs/heads/{candidate}"):
            return candidate
    return git("branch", "--show-current") or "main"


_OPS_INCIDENT_PROFILE = (
    "\n\nIncident profile: investigate-and-report. This ticket reports a runtime/ops incident "
    "(server error, service down, or connection refused). Investigate first: reproduce or read the "
    "error evidence, then decide whether the root cause is infrastructure/configuration (a service "
    "or dependency down, credentials, environment) or a code defect. Do not change code for an "
    "infrastructure cause. Only make a small, targeted code fix when the evidence shows a code defect "
    "(for example missing error handling around an unavailable dependency). Playwright, screenshots, "
    "and visual/UI gates do not apply; mark them N/A. Finish with a human report: root cause, evidence, "
    "impact, what was changed (if anything), and the recommended human action."
)


def _execution_prompt(
    ticket: dict[str, Any],
    complexity: str,
    *,
    default_branch: str = "main",
    ops_incident: bool | None = None,
) -> str:
    from distr.core.incoming.source_context import proposal_evidence_prompt

    tasks = ticket.get("tasks") if isinstance(ticket.get("tasks"), list) else []
    criteria = ticket.get("success_criteria") if isinstance(ticket.get("success_criteria"), list) else []
    task_lines = "\n".join(f"- {str(item)}" for item in tasks if str(item).strip()) or "- Derive implementation tasks from the approved scope."
    criteria_lines = "\n".join(f"- {str(item)}" for item in criteria if str(item).strip()) or "- The approved request is implemented and verified without unrelated changes."
    source = ticket.get("source") if isinstance(ticket.get("source"), dict) else {}
    attachments = ticket.get("attachments") if isinstance(ticket.get("attachments"), list) else []
    discussion = ticket.get("discussion") if isinstance(ticket.get("discussion"), list) else []
    delivery_context = json.dumps({
        "project_domain": ticket.get("project_domain") or "",
        "project_dev_domain": ticket.get("project_dev_domain") or "",
        "source": source,
        "attachments": attachments,
        "discussion": discussion,
        "incoming_followups": [row for row in ticket.get('incoming_followups') or []
                               if isinstance(row, dict) and row.get('dispatched') is True],
        "discussion_truncated": bool(ticket.get("discussion_truncated")),
        "local_image_paths": ticket.get("local_image_paths") if isinstance(ticket.get("local_image_paths"), list) else [],
        "local_attachment_paths": ticket.get("local_attachment_paths") if isinstance(ticket.get("local_attachment_paths"), list) else [],
    }, ensure_ascii=False, indent=2, default=str)
    return (
        f"Execute approved Tensology ticket {ticket.get('reference')}: {ticket.get('title')}\n\n"
        "the owner has already approved this ticket for immediate execution. Do not pause, queue, or wait for another go-ahead; begin investigating and executing the work right away.\n\n"
        + ('Continue the existing work and address the accepted customer follow-ups below. Preserve earlier results and avoid repeating completed changes.\n\n'
           if ticket.get('incoming_followups') else '')
        + f"Complexity: {complexity}.\n"
        f"Description:\n{ticket.get('description') or 'No additional description.'}\n\n"
        f"Approved implementation plan:\n{ticket.get('implementation_plan') or 'Use the repository evidence and approved scope.'}\n\n"
        f"Tasks:\n{task_lines}\n\n"
        f"Acceptance criteria:\n{criteria_lines}\n\n"
        f"Source, discussion, and attachment context:\n{delivery_context}\n\n"
        + proposal_evidence_prompt(ticket.get('incoming_proposal') or {}) + "\n\n"
        + ("Original proposal task details:\n" + json.dumps(ticket['incoming_proposal']['source_task_details'], ensure_ascii=False)
           + "\n\n" if (ticket.get('incoming_proposal') or {}).get('source_task_details') else "")
        +
        "Treat this as one explicit goal. Follow these observable gates in order: Development, Testing, "
        "Polish or refinement only when evidence shows it is needed, Retesting when refinement changed behavior, "
        "Final verification, then Done. At the start of each gate, emit exactly one line in the form "
        "[DECISIONS_STAGE: development], [DECISIONS_STAGE: testing], [DECISIONS_STAGE: refinement], "
        "[DECISIONS_STAGE: retesting], [DECISIONS_STAGE: verification], or [DECISIONS_STAGE: done]. "
        "Run the repository's required tests and build. Do not emit the done marker "
        "until the final verification passes. If blocked, stop and report the concrete blocker. Preserve unrelated "
        f"working-tree changes and work on {default_branch or 'main'} (the repository's default branch). "
        "Record material changes, failed checks, corrections, phase evidence, "
        "and reusable lessons in the workflow run and project memory so later work does not repeat the same mistake."
        + (_OPS_INCIDENT_PROFILE if (_is_ops_incident(ticket) if ops_incident is None else ops_incident) else "")
    )


def _execution_skill_ids(ticket: dict[str, Any]) -> tuple[list[str], bool]:
    """Return the mandatory quality skills and browser requirement for a ticket."""
    tasks = ticket.get("tasks") if isinstance(ticket.get("tasks"), list) else []
    criteria = ticket.get("success_criteria") if isinstance(ticket.get("success_criteria"), list) else []
    text = "\n".join(
        str(value or "")
        for value in (
            ticket.get("title"),
            ticket.get("description"),
            ticket.get("implementation_plan"),
            *tasks,
            *criteria,
        )
    ).lower()
    ui_terms = (
        " ui ", "ui/ux", "user interface", "user experience", "frontend", "front-end",
        "screen", "page", "responsive", "mobile", "desktop", "viewport", "modal",
        "form", "button", "table", "dashboard", "navigation", "accessibility",
        "notification", "settings", "admin", "list view", "record editor",
    )
    normalized = f" {text} "
    # Ops incidents (500 / service down) are investigate-and-report work: the
    # word "page" or "admin" in an error email must not force Playwright gates.
    ui_bearing = any(term in normalized for term in ui_terms) and not _is_ops_incident(ticket)
    skills = ["completion-protocol"]
    if ui_bearing:
        skills.extend(["ui-ux-principles", "ui-crud-discipline"])
    return skills, ui_bearing


def _ensure_tensology_kanban_ticket(
    ticket: dict[str, Any],
    project: dict[str, Any],
    workflow_id: int | None,
) -> int:
    """Mirror an external Tensology ticket so workflow context survives compaction."""
    from distr.core.db import get_session
    from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket, KanbanTicketFile

    reference = str(ticket.get("reference") or "").strip()
    if not reference:
        raise TensologyApiError("Tensology ticket reference is required.", code="ticket_reference_missing")
    with get_session() as db:
        board = (
            db.query(KanbanBoard)
            .filter(KanbanBoard.default_project_id == int(project["id"]), KanbanBoard.archived.is_(False))
            .order_by(KanbanBoard.id.asc())
            .first()
        )
        if board is None:
            board = KanbanBoard(
                name=str(project.get("name") or "Tensology project"),
                description=f"Board for project: {project.get('name') or project['id']}",
                source="database",
                default_project_id=int(project["id"]),
                default_workflow_id=int(workflow_id) if workflow_id else None,
                in_use=True,
                archived=False,
            )
            db.add(board)
            db.flush()
            for position, name in enumerate(("Backlog", "In Progress", "QA", "Complete")):
                db.add(KanbanLane(board_id=int(board.id), name=name, position=position))
            db.flush()
        elif workflow_id and board.default_workflow_id != int(workflow_id):
            board.default_workflow_id = int(workflow_id)

        proposal_id = None
        meta = ticket.get("source_metadata") if isinstance(ticket.get("source_metadata"), dict) else {}
        pack = ticket.get("incoming_proposal") if isinstance(ticket.get("incoming_proposal"), dict) else {}
        raw_proposal = meta.get("incoming_proposal_id") or pack.get("id")
        if raw_proposal is not None and str(raw_proposal).strip():
            from distr.core.incoming.proposals import _tensology_id
            proposal_id = _tensology_id(raw_proposal) or (int(raw_proposal) if str(raw_proposal).isdigit() else None)

        mirrored = (
            db.query(KanbanTicket)
            .filter(
                KanbanTicket.external_source == "tensology",
                KanbanTicket.external_id == reference,
            )
            .first()
        )
        if mirrored is None and proposal_id is not None:
            mirrored = (
                db.query(KanbanTicket)
                .filter(KanbanTicket.source_external_id.in_([f"tensology:{proposal_id}", str(proposal_id)]))
                .first()
            )
        if mirrored is None:
            from distr.core.kanban.proposal_tickets import find_existing_ticket_for_proposal, find_thread_for_tensology_ticket
            shaped = dict(pack)
            if proposal_id is not None:
                shaped["id"] = f"tensology:{proposal_id}"
            thread_id = find_thread_for_tensology_ticket(ticket)
            reused = find_existing_ticket_for_proposal(db, shaped, int(project["id"]), chat_id=thread_id)
            if reused is not None:
                mirrored = reused
        if mirrored is None:
            from distr.core.kanban.lifecycle import DELIVERY_SOURCE_LANE, ensure_delivery_lanes
            lanes = ensure_delivery_lanes(db, int(board.id))
            lane = lanes.get(DELIVERY_SOURCE_LANE) or (
                db.query(KanbanLane)
                .filter(KanbanLane.board_id == int(board.id))
                .order_by(KanbanLane.position.asc(), KanbanLane.id.asc())
                .first()
            )
            if lane is None:
                raise TensologyApiError("The DecisionsAI project board has no lane.", code="project_board_invalid")
            tasks = ticket.get("tasks") if isinstance(ticket.get("tasks"), list) else []
            criteria = ticket.get("success_criteria") if isinstance(ticket.get("success_criteria"), list) else []
            context = {
                "provider": "tensology",
                "project_id": ticket.get("project_id"),
                "reference": reference,
                "project_domain": ticket.get("project_domain") or "",
                "project_dev_domain": ticket.get("project_dev_domain") or "",
                "source": ticket.get("source") if isinstance(ticket.get("source"), dict) else {},
                "attachments": ticket.get("attachments") if isinstance(ticket.get("attachments"), list) else [],
                "discussion": ticket.get("discussion") if isinstance(ticket.get("discussion"), list) else [],
                "local_image_paths": ticket.get("local_image_paths") if isinstance(ticket.get("local_image_paths"), list) else [],
                "local_attachment_paths": ticket.get("local_attachment_paths") if isinstance(ticket.get("local_attachment_paths"), list) else [],
                "implementation_plan": ticket.get("implementation_plan") or "",
                "tasks": tasks,
                "acceptance_criteria": criteria,
            }
            mirrored = KanbanTicket(
                lane_id=int(lane.id),
                title=str(ticket.get("title") or reference),
                description=str(ticket.get("description") or ""),
                priority=str(ticket.get("priority") or "medium"),
                complexity=str(ticket.get("execution_complexity") or "medium"),
                external_source="tensology",
                external_id=reference,
                external_url=str(ticket.get("discussion_url") or ""),
                source_provider="tensology",
                source_external_id=(f"tensology:{proposal_id}" if proposal_id is not None else reference),
                source_url=str(ticket.get("discussion_url") or ""),
                source_label=f"Tensology {reference}",
                context_notes=json.dumps(context, ensure_ascii=False),
                linked_workflow_id=int(workflow_id) if workflow_id else None,
                linked_project_id=int(project["id"]),
                send_to_cli=True,
            )
            db.add(mirrored)
            db.flush()
            try:
                from distr.core.kanban.lane_history import record_lane_change
                record_lane_change(
                    db, int(mirrored.id), from_lane=None, to_lane=lane.name,
                    actor="system", reason="created", source="tensology_mirror",
                )
            except Exception:
                pass
        else:
            if workflow_id:
                mirrored.linked_workflow_id = int(workflow_id)
            mirrored.linked_project_id = int(project["id"])
            mirrored.title = str(ticket.get("title") or mirrored.title)
            mirrored.description = str(ticket.get("description") or mirrored.description or "")
        from distr.core.work_intake.service import record_ui_ticket_request
        record_ui_ticket_request(
            mirrored,
            "tensology:proposal_approved" if proposal_id is not None else "tensology:ticket_push",
        )
        for attachment in _tensology_thread_files(ticket):
            record = db.query(KanbanTicketFile).filter_by(ticket_id=mirrored.id, file_path=attachment['path']).first()
            if record is None:
                db.add(KanbanTicketFile(ticket_id=mirrored.id, filename=attachment['name'], file_path=attachment['path'], description='Tensology source attachment'))
        db.commit()
        return int(mirrored.id)


def _imported_development_thread_title(ticket: dict[str, Any], project: dict[str, Any]) -> str:
    """Imported Development threads start with the project, then reference and title."""
    project_name = str(project.get("name") or ticket.get("project_name") or "").strip()
    reference = str(ticket.get("reference") or "").strip()
    title = str(ticket.get("title") or "").strip()
    if reference and title.startswith(reference):
        title = title[len(reference):].lstrip(" -–—:")
    head = " ".join(part for part in (project_name, reference) if part)
    if head and title:
        return f"{head} - {title}"
    return head or title or "Ticket"


def _create_tensology_thread(ticket: dict[str, Any], project: dict[str, Any]) -> tuple[int, dict[str, str]]:
    from distr.core.incoming.followups import require_unowned_ticket_followups
    from distr.core.workflow.execution_mode import proposal_execution_scope, choose_proposal_execution_mode

    if (ticket.get('source_metadata') or {}).get('incoming_proposal_id') and not ticket.get('incoming_proposal'):
        raise TensologyApiError('The originating proposal pack is missing. Refresh the ticket before starting work.', code='proposal_pack_missing')
    require_unowned_ticket_followups(ticket, int(project["id"]))
    complexity = choose_proposal_execution_mode(ticket)["complexity"]
    # Raises TensologyRouteError before anything is created when the route is unset or local.
    route = _tensology_project_route(project)
    ops_incident = _is_ops_incident(ticket)
    prompt = _execution_prompt(
        ticket,
        complexity,
        default_branch=_repo_default_branch(project.get("folder_location")),
        ops_incident=ops_incident,
    )
    # Automatic approvals use the same scope-only policy as native/web proposals.
    # Attaching a workflow here would bypass that shared dispatcher entirely.
    mirrored_ticket_id = _ensure_tensology_kanban_ticket(ticket, project, None)
    skill_ids, use_playwright = _execution_skill_ids(ticket)
    attachments = _tensology_thread_files(ticket)
    from distr.core.incoming.transcription import thread_preparation_timeout
    from distr.core.incoming.proposals import _from_tensology
    pack = ticket.get('incoming_proposal') or {}
    # Retain the same source pack for replies whether the handoff starts here
    # or through Decisions Incoming. Includes original sources on merged packs.
    source_context = _from_tensology({**pack, 'id': pack.get('id') or (ticket.get('source_metadata') or {}).get('incoming_proposal_id')}) if pack else None
    response = _local_api_post(
        "workflows/studio/tasks",
        {
            "prompt": prompt,
            "attachments": attachments,
            "incoming_source_context": source_context or None,
            "title": _imported_development_thread_title(ticket, project),
            "project_id": project["id"],
            "workflow_id": None,
            "ticket_id": mirrored_ticket_id,
            "board_key": f"tensology:{int(ticket.get('project_id') or 0)}",
            "board_provider": "tensology",
            "board_ticket_key": str(ticket.get("reference") or ""),
            "board_ticket_title": str(ticket.get("title") or ""),
            "board_ticket_lane": "Approved",
            "route_mode": "manual",
            "execution_profile": "code",
            "autonomy_level": "goal",
            "permission_mode": "standard",
            "backend": route["backend"],
            "provider": route["provider"],
            "model_name": route["model"],
            "reasoning_effort": "xhigh" if complexity == "high" else "high" if complexity == "medium" else "medium",
            "service_tier": "standard",
            "routing_assessment": {
                "proposal_scope": proposal_execution_scope(ticket),
                "skip_human_checkpoints": True,
                "complexity": complexity,
                "source": "tensology_approval",
                "reason": f"Approved ticket classified as {complexity}; routed by the project's default route.",
                **({"incident_profile": "investigate_and_report"} if ops_incident else {}),
            },
            "skill_ids": skill_ids,
            "use_playwright": use_playwright,
            # The founder already approved this ticket in Tensology by pressing Send to
            # Decisions, so start work straight away instead of pausing on the pre-run
            # briefing. The run can still be stopped or steered from the thread.
            "skip_human_checkpoints": True,
        },
        timeout=thread_preparation_timeout(attachments),
    )
    task = response.get("task") if isinstance(response, dict) else None
    chat_id = int((task or {}).get("id") or 0)
    if not chat_id:
        raise TensologyApiError("DecisionsAI did not return a Development thread id.", code="thread_missing")
    # No workflow/policy announcement here. The thread already opens on the ticket
    # itself; naming the internal policy on arrival reads as noise, not progress.
    return chat_id, {"complexity": complexity, **route}


def _execution_text(execution: dict[str, Any]) -> str:
    packet = execution.get("output_packet") if isinstance(execution.get("output_packet"), dict) else {}
    return "\n".join(
        str(value or "")
        for value in (
            execution.get("streamed_output"), execution.get("summary"), execution.get("error"),
            packet.get("summary"), packet.get("output"),
        )
    )


def _remote_execution_status(local_status: str, execution: dict[str, Any] | None = None) -> str:
    status = str(local_status or "").strip().lower()
    evidence = _execution_text(execution or {})
    markers = re.findall(
        r"\[DECISIONS_STAGE:\s*(development|testing|refinement|retesting|verification|done)\s*\]",
        evidence,
        flags=re.IGNORECASE,
    )
    marked_stage = markers[-1].lower() if markers else ""
    if status in {"initializing", "queued", "running", "paused"}:
        return marked_stage if marked_stage and marked_stage != "done" else "development"
    if status == "waiting":
        return "blocked"
    if status in {"completed", "completed_noop"}:
        verification = execution.get("verification") if isinstance(execution.get("verification"), dict) else {}
        verified = marked_stage == "done" or bool(
            re.search(r"final verification.{0,80}(?:passed|successful|complete)", evidence, flags=re.IGNORECASE | re.DOTALL)
        ) or str(verification.get("final_verdict") or "").strip().lower() == "pass"
        return "done" if verified else "failed"
    if status in {"failed", "cancelled"}:
        return "failed"
    return "queued"


def _tensology_execution_receipt(execution: dict[str, Any], *, chat_id: int) -> dict[str, Any]:
    """Return a redacted, portable proof packet for the canonical Tensology ticket."""
    receipt = execution.get("route_receipt") if isinstance(execution.get("route_receipt"), dict) else {}
    selected = receipt.get("selected") if isinstance(receipt.get("selected"), dict) else {}
    actual = receipt.get("actual") if isinstance(receipt.get("actual"), dict) else {}
    try:
        from distr.core.workflow.studio_artifacts import list_studio_artifacts

        artifacts = list_studio_artifacts(int(chat_id))
    except Exception:
        artifacts = []
    return {
        "job_id": str(execution.get("job_id") or execution.get("id") or ""),
        "route": {
            "complexity": str(receipt.get("complexity") or ""),
            "decision_engine": str(receipt.get("decision_engine") or ""),
            "selected": {key: selected.get(key) for key in ("backend", "provider", "model", "reasoning_effort", "service_tier") if selected.get(key) not in (None, "")},
            "actual": {key: actual.get(key) for key in ("backend", "provider", "model", "runtime") if actual.get(key) not in (None, "")},
        },
        "artifacts": [
            {
                "title": str(item.get("title") or item.get("artifact_type") or "Artifact")[:160],
                "type": str(item.get("artifact_type") or ""),
                "status": str(item.get("status") or ""),
                "format": str(item.get("content_format") or ""),
            }
            for item in artifacts[:30]
            if isinstance(item, dict)
        ],
        "verification": execution.get("verification") if isinstance(execution.get("verification"), dict) else {},
        "blocker": str(execution.get("error") or execution.get("worker_question") or "")[:500],
    }


def _report_tensology_route_block(client: TensologyClient, ticket: dict[str, Any], project: dict[str, Any], exc: Exception) -> None:
    """Tell Tensology the ticket is blocked on routing (once per distinct reason); never run locally."""
    import logging

    detail = f"DecisionsAI did not start: {exc}"[:500]
    logging.getLogger(__name__).error(
        "Tensology ticket %s blocked on routing for project %s: %s", ticket.get("reference") or ticket.get("id"), project.get("id"), exc
    )
    if str(ticket.get("execution_status") or "") == "blocked" and str(ticket.get("execution_status_detail") or "") == detail:
        return
    client.patch(
        f"tickets/{int(ticket['id'])}/execution",
        {
            "thread_id": str(ticket.get("decisions_thread_id") or ROUTE_BLOCKED_THREAD_ID),
            "status": "blocked",
            "detail": detail,
        },
        idempotency_key=f"tensology-ticket-{int(ticket['id'])}-route-blocked-{getattr(exc, 'code', 'route')}",
    )


UNMATCHED_PROJECT_CODE = "project_not_matched"


def _report_tensology_unmatched_project(client: TensologyClient, ticket: dict[str, Any]) -> None:
    """No local project (or its folder is missing): warn and tell Tensology the ticket is blocked, once."""
    import logging

    name = str(ticket.get("project_name") or "").strip() or f"project {ticket.get('project_id')}"
    raw_id = str(ticket.get("decisions_project_id") or "").strip()
    detail = (
        f"DecisionsAI did not start: no local DecisionsAI project matches '{name}'"
        + (f" (decisions_project_id {raw_id})" if raw_id else "")
        + " or its folder is missing. Create/link the project in DecisionsAI with an existing folder."
    )[:500]
    logging.getLogger(__name__).warning(
        "Tensology ticket %s skipped: %s", ticket.get("reference") or ticket.get("id"), detail
    )
    if str(ticket.get("decisions_thread_id") or "").strip():
        return  # Already claimed by a thread; never overwrite its projection.
    if str(ticket.get("execution_status") or "") == "blocked" and str(ticket.get("execution_status_detail") or "") == detail:
        return
    client.patch(
        f"tickets/{int(ticket['id'])}/execution",
        {"thread_id": ROUTE_BLOCKED_THREAD_ID, "status": "blocked", "detail": detail},
        idempotency_key=f"tensology-ticket-{int(ticket['id'])}-route-blocked-{UNMATCHED_PROJECT_CODE}",
    )


def _remember_tensology_tickets(tickets: list[Any], *, replace: bool = False) -> None:
    """Keep the last known Tensology projection of live tickets for local state sync."""
    with _TENSOLOGY_TICKETS_LOCK:
        if replace:
            _TENSOLOGY_TICKETS.clear()
        for ticket in tickets:
            if not isinstance(ticket, dict) or ticket.get("id") in (None, ""):
                continue
            try:
                ticket_id = int(ticket["id"])
            except (TypeError, ValueError):
                continue
            if str(ticket.get("execution_status") or "") in TENSOLOGY_LIVE_TICKET_STATUS_SET:
                _TENSOLOGY_TICKETS[ticket_id] = dict(ticket)
            else:
                _TENSOLOGY_TICKETS.pop(ticket_id, None)


def _safe_attachment_part(value: Any, fallback: str = "unknown") -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", str(value or "")).strip(".-")[:120] or fallback


def _is_image_attachment(item: dict[str, Any]) -> bool:
    mime = str(item.get("type") or item.get("mime_type") or item.get("content_type") or "").lower()
    if mime.startswith("image/"):
        return True
    name = str(item.get("name") or item.get("filename") or item.get("url") or "")
    return Path(urllib.parse.urlsplit(name).path).suffix.lower() in IMAGE_EXTENSIONS


def _tensology_attachment_root(project: dict[str, Any], ticket: dict[str, Any]) -> Path:
    """Same layout as Development thread ticket attachments (kanban._ticket_thread_attachment_root)."""
    scope = str(int(project["id"])) if project.get("id") not in (None, "") else "inbox"
    root = (
        Path.home() / ".decisions" / "workspaces" / "projects" / scope / "attachments" / "tickets"
        / "tensology"
        / _safe_attachment_part(ticket.get("project_id"))
        / _safe_attachment_part(ticket.get("reference") or ticket.get("id"))
    )
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return root


def _has_download_location(item: dict[str, Any]) -> bool:
    return any(str(item.get(key) or "").strip() for key in ("api_path", "absolute_url", "url"))


def _tensology_thread_files(ticket: dict[str, Any]) -> list[dict[str, Any]]:
    groups = [ticket.get('attachments') or []]
    groups.extend(message.get('attachments') or [] for message in ticket.get('discussion') or [] if isinstance(message, dict))
    return [{'name': item.get('name') or item.get('filename') or Path(item['local_path']).name,
             'path': item['local_path'], 'mime_type': item.get('mime_type') or item.get('type') or 'application/octet-stream',
             'size': item.get('size') or Path(item['local_path']).stat().st_size,
             **({'transcript': str(item['transcript'])} if item.get('transcript') else {})}
            for group in groups for item in group if isinstance(item, dict) and item.get('local_path') and Path(item['local_path']).is_file()]


def _localize_tensology_attachments(client: TensologyClient, ticket: dict[str, Any], project: dict[str, Any]) -> dict[str, Any]:
    """Download ticket and discussion attachments (images, voice notes, documents).

    Voice notes and images arrive from incoming WhatsApp proposals; audio is downloaded
    so the Development thread keeps the original recording alongside its transcript.
    Failures are recorded as ``download_error`` so execution can stop before
    starting work with incomplete source evidence.
    """
    import copy
    import logging

    log = logging.getLogger(__name__)
    ticket = copy.deepcopy(ticket)
    groups: list[list[Any]] = []
    if isinstance(ticket.get("attachments"), list):
        groups.append(ticket["attachments"])
    for message in ticket.get("discussion") or []:
        if isinstance(message, dict) and isinstance(message.get("attachments"), list):
            groups.append(message["attachments"])
    files = [
        item for group in groups
        for item in group
        if isinstance(item, dict)
    ]
    ticket["local_image_paths"] = []
    ticket["local_attachment_paths"] = []
    if not files:
        return ticket
    root = _tensology_attachment_root(project, ticket)
    used: set[str] = set()
    local_paths: list[str] = []
    image_paths: list[str] = []
    for item in files:
        raw_name = str(item.get("name") or item.get("filename") or Path(urllib.parse.urlsplit(str(item.get("url") or "")).path).name or "attachment")
        name = _safe_attachment_part(Path(raw_name).name, "attachment")
        stem, suffix, counter = Path(name).stem, Path(name).suffix, 1
        while name in used:
            counter += 1
            name = f"{stem}-{counter}{suffix}"
        used.add(name)
        destination = root / name
        is_image = _is_image_attachment(item)
        item.pop('download_error', None)
        item.pop('local_path', None)
        locations: list[str] = []
        for key in ("api_path", "absolute_url", "url"):
            value = str(item.get(key) or "").strip()
            if value and value not in locations:
                locations.append(value)
        errors: list[str] = []
        for location in locations:
            try:
                size = client.download(location, destination)
            except TensologyApiError as exc:
                errors.append(str(exc))
                continue
            item["local_path"] = str(destination)
            item["download_status"] = "downloaded"
            item["size"] = size
            local_paths.append(str(destination))
            if is_image:
                image_paths.append(str(destination))
            log.info("Tensology ticket %s attachment downloaded: %s (%s bytes)", ticket.get("reference"), destination, size)
            break
        else:
            item["download_error"] = "; ".join(errors) or "No downloadable URL on the attachment."
            log.warning("Tensology ticket %s attachment %r not downloaded: %s", ticket.get("reference"), raw_name, item["download_error"])
    ticket["local_attachment_paths"] = local_paths
    ticket["local_image_paths"] = image_paths
    return ticket


def _sync_tensology_ticket_state(client: TensologyClient, ticket: dict[str, Any], chat_id: int) -> bool:
    """Mirror the local Development thread state to Tensology; network only when it changed."""
    from distr.core.workflow.development_harness import development_execution_state

    execution = development_execution_state(chat_id)
    remote_status = _remote_execution_status(str(execution.get("status") or ""), execution)
    from distr.core.incoming.telegram_updates import queue_execution_update
    queue_execution_update(ticket, chat_id, execution, remote_status)
    if remote_status == str(ticket.get("execution_status") or ""):
        return False
    detail = str(execution.get("summary") or execution.get("error") or "")[:500]
    if remote_status == "failed" and str(execution.get("status") or "").lower() in {"completed", "completed_noop"}:
        detail = "Execution stopped without final verification evidence. Review the Development thread before retrying."
    updated = client.patch(
        f"tickets/{int(ticket['id'])}/execution",
        {
            "thread_id": str(chat_id),
            "status": remote_status,
            "detail": detail,
            "evidence": _tensology_execution_receipt(execution, chat_id=chat_id),
        },
        idempotency_key=f"tensology-ticket-{int(ticket['id'])}-status-{remote_status}-{execution.get('job_id') or 'run'}",
    )
    _remember_tensology_tickets([updated if isinstance(updated, dict) else {**ticket, "execution_status": remote_status}])
    return True


def _process_tensology_ticket(client: TensologyClient, ticket: dict[str, Any]) -> bool:
    """Handle one ticket waiting on DecisionsAI: project, kanban ticket, thread, state mirror.

    Shared by the catch-up fetch and pushed ticket events so both behave identically.
    Returns True when the ticket is live in a Development thread.
    """
    project = _resolve_tensology_project(ticket)
    if project is None and not ticket.get('connection_id'):
        project = _create_tensology_project(client, ticket)
    if project is None:
        _report_tensology_unmatched_project(client, ticket)
        return False
    chat_id = _existing_tensology_thread(ticket)
    if chat_id is not None and _tensology_thread_unavailable(chat_id, int(project["id"]), require_existing=True):
        logging.getLogger(__name__).warning(
            "Tensology ticket %s cannot use Development thread %s for project %s. Review the ticket's thread link.",
            ticket.get("reference") or ticket.get("id"), chat_id, project["id"],
        )
        return False
    created_for_ticket = chat_id is None
    route = {
        "complexity": str(ticket.get("execution_complexity") or ""),
        "backend": str(ticket.get("decisions_backend") or ""),
        "provider": str(ticket.get("decisions_provider") or ""),
        "model": str(ticket.get("decisions_model") or ""),
    }
    try:
        ticket = _localize_tensology_attachments(client, ticket, project)
    except Exception:
        client.patch(f"tickets/{int(ticket['id'])}/execution", {
            'status': 'failed', 'detail': 'Media could not be stored locally. Restore source access and retry.'
        }, idempotency_key=f"tensology-ticket-{int(ticket['id'])}-media-storage-failed")
        return False
    groups = [ticket.get('attachments') or []] + [message.get('attachments') or [] for message in ticket.get('discussion') or [] if isinstance(message, dict)]
    missing = [item.get('name') or item.get('filename') or 'attachment' for group in groups for item in group if isinstance(item, dict) and item.get('download_error')]
    if missing:
        if chat_id is None:
            # The execution endpoint rejects updates without a thread_id; do not send one.
            with _TENSOLOGY_TICKETS_LOCK:
                first_miss = int(ticket['id']) not in _MEDIA_INCOMPLETE_UNREPORTED
                _MEDIA_INCOMPLETE_UNREPORTED.add(int(ticket['id']))
            if first_miss:
                logging.getLogger(__name__).warning(
                    "Tensology ticket %s has incomplete media and no Development thread; not reporting it remotely.",
                    ticket.get("reference") or ticket.get("id"),
                )
            return False
        client.patch(f"tickets/{int(ticket['id'])}/execution", {
            'thread_id': str(chat_id),
            'status': 'failed', 'detail': 'Media transfer incomplete: '+', '.join(missing)+'. Restore the files and retry.'
        }, idempotency_key=f"tensology-ticket-{int(ticket['id'])}-media-incomplete")
        return False
    if chat_id is not None:
        from distr.core.incoming.media import register_thread_attachments
        register_thread_attachments(chat_id, _tensology_thread_files(ticket))
    if chat_id is None:
        try:
            chat_id, route = _create_tensology_thread(ticket, project)
        except TensologyRouteError as exc:
            _report_tensology_route_block(client, ticket, project, exc)
            return False
        except TensologyApiError as exc:
            if exc.status != 409 or "already running a ticket for this project" not in str(exc):
                raise
            # Keep only this approved, busy-deferred ticket for the existing
            # local state-sync tick. No network polling or extra worker is needed.
            _remember_tensology_tickets([{**ticket, "_deferred_project_id": int(project["id"]),
                                         "_retry_after": time.monotonic() + STATE_SYNC_SECONDS}])
            return False
        try:
            from distr.core.tensology_notify import notify_tensology_ticket_incoming

            notify_tensology_ticket_incoming(ticket=ticket, project=project, chat_id=chat_id)
        except Exception:
            logging.getLogger(__name__).debug("Incoming ticket notification failed", exc_info=True)

    thread_url = f"http://127.0.0.1:8765/development/threads/{chat_id}/"
    from distr.core.incoming.followups import append_ticket_followups
    append_ticket_followups(ticket, chat_id, int(project['id']), included_in_initial_prompt=created_for_ticket)
    if str(ticket.get("decisions_thread_id") or "") != str(chat_id):
        claimed = client.post(
            f"tickets/{int(ticket['id'])}/execution",
            {
                "thread_id": str(chat_id),
                "decisions_project_id": str(project["id"]),
                "thread_url": thread_url,
                "status": "development",
                "detail": "Development thread created and execution started.",
                **route,
            },
            idempotency_key=f"tensology-ticket-{int(ticket['id'])}-thread-{chat_id}",
        )
        _remember_tensology_tickets([
            claimed if isinstance(claimed, dict)
            else {**ticket, "decisions_thread_id": str(chat_id), "execution_status": "development"}
        ])
    else:
        _sync_tensology_ticket_state(client, ticket, chat_id)
    from distr.core.incoming.events import publish_incoming_change
    publish_incoming_change(event="development_changed", chat_id=chat_id)
    return True


def _fetch_and_process_tensology_tickets(ticket_ids: list[int] | None = None) -> int:
    """Fetch full ticket payloads from GET /api/integrations/v1/tickets and process them."""
    global _TICKET_POLL_INTERVAL
    with _TICKET_PROCESS_LOCK:
        _TICKET_POLL_INTERVAL = TICKET_POLL_IDLE_SECONDS
        client = configured_tensology_client(source="decisionsai-ticket-runner")
        query: dict[str, Any] = {"execution_status": TENSOLOGY_LIVE_TICKET_STATUSES}
        wanted: set[int] = set()
        if ticket_ids:
            wanted = {int(item) for item in ticket_ids}
            query["id"] = ",".join(str(item) for item in sorted(wanted))
        tickets = client.get("tickets", query=query)
        if not isinstance(tickets, list):
            return 0
        if wanted:
            # Older servers ignore ?id=; only handle the tickets the event named.
            tickets = [item for item in tickets if isinstance(item, dict) and _safe_int(item.get("id")) in wanted]
            _remember_tensology_tickets(tickets)
        else:
            tickets = tickets[:20]
            _remember_tensology_tickets(tickets, replace=True)
        processed = 0
        for ticket in tickets:
            if not isinstance(ticket, dict):
                continue
            try:
                if _process_tensology_ticket(client, ticket):
                    processed += 1
            except Exception as exc:
                # One blocked ticket (bad route, missing project, project already
                # running another ticket) must not abort the rest of the batch.
                import logging

                logging.getLogger(__name__).warning(
                    "Tensology ticket %s skipped this pass: %s",
                    ticket.get("reference") or ticket.get("id"),
                    exc,
                )
        if processed:
            _TICKET_POLL_INTERVAL = TICKET_POLL_ACTIVE_SECONDS
        return processed


def _safe_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _ticket_push_paused() -> bool:
    """Honour ``tensology_push_paused``: no ticket fetch/claim/PATCH while the push is paused."""
    try:
        from distr.core.tensology_stream import tensology_push_paused

        return tensology_push_paused()
    except Exception:
        return False


def process_tensology_ticket_events(ticket_ids: list[int]) -> int:
    """Handle pushed ``decisions_ticket`` events: fetch those tickets' full payloads, then process."""
    if _ticket_push_paused():
        import logging

        logging.getLogger(__name__).info("Tensology ticket push paused; ignoring pushed tickets %s", ticket_ids)
        return 0
    ids = [item for item in (_safe_int(value) for value in ticket_ids or []) if item is not None]
    if not ids:
        return process_tensology_approved_tickets(force=True)
    return _fetch_and_process_tensology_tickets(ids)


def process_tensology_approved_tickets(*, force: bool = False) -> int:
    """Catch-up fetch: create/reuse Development threads for every ticket waiting on DecisionsAI.

    Tickets arrive by push over the outbound Tensology websocket
    (``distr.core.tensology_stream``); this full fetch is no longer polled. It runs when
    the stream connects or reconnects so tickets sent while DecisionsAI was offline are
    not lost. Per-ticket handling and idempotency are shared with pushed events.
    """
    global _LAST_TICKET_POLL
    now = time.monotonic()
    if not force and now - _LAST_TICKET_POLL < _TICKET_POLL_INTERVAL:
        return 0
    if _ticket_push_paused():
        import logging

        logging.getLogger(__name__).info("Tensology ticket push paused; skipping ticket catch-up fetch")
        return 0
    _LAST_TICKET_POLL = now
    return _fetch_and_process_tensology_tickets(None)


def sync_tensology_execution_states(*, force: bool = False) -> int:
    """Local-only mirror of Development thread state for tickets already claimed by a thread.

    Replaces the state-sync half of the old poll: it reads local thread state every few
    seconds and only calls Tensology (PATCH) when a ticket's status actually changed.
    """
    import logging

    from sqlalchemy.exc import OperationalError
    from distr.core.incoming.telegram_updates import (
        flush_execution_updates,
        flush_retained_workflow_reports,
        sync_local_proposal_outcomes,
    )

    global _LAST_STATE_SYNC
    now = time.monotonic()
    if not force and now - _LAST_STATE_SYNC < STATE_SYNC_SECONDS:
        return 0
    _LAST_STATE_SYNC = now
    log = logging.getLogger(__name__)
    try:
        sync_local_proposal_outcomes()
    except OperationalError:
        log.warning("Local Telegram proposal outcome sync could not access SQLite. It will retry on the next pass.")
    try:
        flush_retained_workflow_reports()
        flush_execution_updates()
    except OperationalError:
        log.warning("Telegram delivery sync could not access SQLite. It will retry on the next pass.")
    if _ticket_push_paused():
        return 0  # paused: no ticket status PATCHes to Tensology
    if not _TICKET_PROCESS_LOCK.acquire(blocking=False):
        return 0  # a fetch is running and mirrors state itself
    try:
        # A push may have updated or removed a ticket before we obtained the lock.
        with _TENSOLOGY_TICKETS_LOCK:
            known = [dict(ticket) for ticket in _TENSOLOGY_TICKETS.values()]
        claimed = [ticket for ticket in known if str(ticket.get("decisions_thread_id") or "").strip()]
        deferred = [ticket for ticket in known if ticket.get("_deferred_project_id") and not str(ticket.get("decisions_thread_id") or "").strip()]
        client = None
        changed = 0
        for ticket in claimed:
            ticket_id = int(ticket["id"])
            try:
                chat_id = _existing_tensology_thread(ticket)
                thread_id = str(chat_id)
                if chat_id is None or str(ticket.get("decisions_thread_id") or "") != thread_id:
                    continue
                if _tensology_thread_unavailable(chat_id, _safe_int(ticket.get("decisions_project_id"))):
                    continue
                with _TENSOLOGY_TICKETS_LOCK:
                    if _ORPHANED_TENSOLOGY_THREADS.get(ticket_id) == thread_id:
                        continue
                client = client or configured_tensology_client(source="decisionsai-ticket-runner")
                try:
                    updated = _sync_tensology_ticket_state(client, ticket, chat_id)
                except LookupError:
                    with _TENSOLOGY_TICKETS_LOCK:
                        _ORPHANED_TENSOLOGY_THREADS[ticket_id] = thread_id
                    log.warning(
                        "Tensology ticket %s points at missing Development thread %s; "
                        "skipping its state sync until the ticket is re-linked.",
                        ticket.get("reference") or ticket_id, chat_id,
                    )
                    continue
                with _TENSOLOGY_TICKETS_LOCK:
                    _ORPHANED_TENSOLOGY_THREADS.pop(ticket_id, None)
                if updated:
                    changed += 1
            except (OperationalError, TensologyApiError) as exc:
                # Keep the live snapshot until this ticket's status is acknowledged.
                log.warning("Tensology ticket %s could not sync (%s). It will retry on the next pass.",
                            ticket.get("id"), type(exc).__name__)
        # At most one approved pending item per tick, only once its project has
        # no executing workflow. A blocked item generates no HTTP/model calls.
        for ticket in deferred:
            if now < float(ticket.get("_retry_after") or 0):
                continue
            try:
                if not _tensology_project_slot_free(int(ticket["_deferred_project_id"])):
                    continue
            except OperationalError:
                log.warning("Could not check the project slot for deferred Tensology ticket %s. It will retry on the next pass.",
                            ticket.get("id"))
                continue
            try:
                client = client or configured_tensology_client(source="decisionsai-ticket-runner")
                fresh_rows = client.get("tickets", query={"id": str(ticket['id']), "execution_status": TENSOLOGY_LIVE_TICKET_STATUSES})
                fresh = next((row for row in fresh_rows if isinstance(row, dict) and _safe_int(row.get('id')) == int(ticket['id'])), None) if isinstance(fresh_rows, list) else None
                if (
                    fresh is None
                    or str(fresh.get('execution_status') or '') not in TENSOLOGY_LIVE_TICKET_STATUS_SET
                    or not (fresh.get('approved_at') or fresh.get('sent_to_decisions_at'))
                    or _safe_int(fresh.get('project_id')) != _safe_int(ticket.get('project_id'))
                ):
                    with _TENSOLOGY_TICKETS_LOCK:
                        _TENSOLOGY_TICKETS.pop(int(ticket['id']), None)
                    break
                if str(fresh.get('decisions_thread_id') or '').strip():
                    _remember_tensology_tickets([fresh])
                    break
                project = _resolve_tensology_project(fresh)
                if project is None or int(project['id']) != int(ticket['_deferred_project_id']):
                    with _TENSOLOGY_TICKETS_LOCK:
                        _TENSOLOGY_TICKETS.pop(int(ticket['id']), None)
                    break
                if _process_tensology_ticket(client, fresh):
                    changed += 1
            except Exception:
                log.warning("Deferred Tensology ticket %s could not start", ticket.get("id"), exc_info=True)
                with _TENSOLOGY_TICKETS_LOCK:
                    if int(ticket['id']) in _TENSOLOGY_TICKETS:
                        _TENSOLOGY_TICKETS[int(ticket['id'])]['_retry_after'] = now + 30
            break
        return changed
    finally:
        _TICKET_PROCESS_LOCK.release()


def _tensology_project_slot_free(project_id: int) -> bool:
    """Read local execution state before retrying a busy approved ticket."""
    from distr.core.db import get_session
    from distr.core.db.workflow import AutoWorkflowRun
    from distr.core.workflow.dispatcher import _run_project_id, workflow_run_occupies_execution_slot

    with get_session() as db:
        runs = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.status.in_(["running", "waiting"])).all()
        return not any(_run_project_id(run) == str(project_id) and workflow_run_occupies_execution_slot(run) for run in runs)
