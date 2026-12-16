from __future__ import annotations

import json
import os
import platform
import re
import subprocess
import uuid
from pathlib import Path
from typing import Any, ClassVar, Literal

from langchain_core.tools import BaseTool
from pydantic import BaseModel, Field

from distr.core.tensology_client import TensologyApiError, configured_tensology_client


class TensologyWorkspaceInput(BaseModel):
    action: Literal[
        "capabilities", "list_mail", "read_mail", "read_latest_mail", "download_mail_attachment",
        "list_drafts", "save_draft", "send_mail", "reply_mail", "delete_mail", "delete_mails",
        "list_customers", "list_projects", "sync_project", "list_time_entries",
        "create_time_entry", "update_time_entry", "list_invoices", "get_invoice",
        "create_invoice", "update_invoice",
        "list_repositories", "repository_status", "repository_search", "repository_read_file",
        "repository_git_metadata", "repository_find_related_files", "laya_assess_discussion",
    ] = Field(description="The Tensology operation to perform.")
    params: dict[str, Any] = Field(default_factory=dict, description="Operation parameters.")
    approved: bool = Field(
        default=False,
        description=(
            "For send_mail, delete_mail, and invoice changes. True only after the user explicitly requested or approved the exact action."
        ),
    )
    idempotency_key: str = Field(default="", description="Stable retry key for mutations; generated when omitted.")


class TensologyWorkspaceTool(BaseTool):
    name: str = "tensology_workspace"
    description: str = (
        "Use the central Tensology connection for Mailshot inbox and drafts, customers, projects, calendar time "
        "entries, and invoices. Prefer this over Gmail when the user says Tensology mail or Mailshot, or when the "
        "active project is linked to Tensology. Reading and drafting are safe. Never send mail unless the user "
        "explicitly instructed sending the exact content or approved a recipient, subject, and body preview; "
        "otherwise save a draft and ask. Use read_latest_mail for the complete body of the newest matching message; "
        "set params.include_thread=true when the user asks for the complete conversation thread. "
        "For an explicit request to delete Mailshot email(s), use delete_mail (one params.message_id) or delete_mails "
        "(params.message_ids list for spam/inbox cleanup) with approved=true. This moves emails to Bin. "
        "For replying to a Mailshot message, use reply_mail with params.message_id and params.body (sets inReplyTo "
        "and Re: subject automatically; saves a draft when approved=false, sends when approved=true). "
        "For a reply draft, set params.inReplyTo to the original message's Message-ID returned by read_mail. "
        "Use download_mail_attachment to save a Mailshot attachment locally (params: message_id, attachment_id, "
        "optional filename and destination_dir; default is ~/Downloads)."
    )
    args_schema: type[BaseModel] = TensologyWorkspaceInput

    _ACTION_ALIASES: ClassVar[dict[str, str]] = {
        "check_inbox": "list_mail",
        "mail_inbox": "list_mail",
        "list_inbox": "list_mail",
        "check_mail": "list_mail",
        "read_emails": "list_mail",
        "read_email": "read_mail",
        "get_email": "read_mail",
        "draft_email": "save_draft",
        "create_draft": "save_draft",
        "send_email": "send_mail",
        "reply_email": "reply_mail",
        "reply": "reply_mail",
        "delete_email": "delete_mail",
        "trash_mail": "delete_mail",
        "trash_message": "delete_mail",
        "delete_emails": "delete_mails",
        "trash_mails": "delete_mails",
        "bulk_delete_mail": "delete_mails",
        "download_attachment": "download_mail_attachment",
        "download_email_attachment": "download_mail_attachment",
        "download_mailshot_attachment": "download_mail_attachment",
    }

    @classmethod
    def _canonical_action(cls, action: str) -> str:
        return cls._ACTION_ALIASES.get(str(action or "").strip().lower(), str(action or "").strip())

    def normalize_tool_args(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Canonicalize common mail vocabulary and hoist flattened params before schema validation."""
        normalized = dict(arguments or {})
        if "action" in normalized:
            normalized["action"] = self._canonical_action(normalized["action"])

        raw_params = normalized.get("params")
        if isinstance(raw_params, str):
            try:
                parsed = json.loads(raw_params)
            except (json.JSONDecodeError, ValueError):
                parsed = None
            if isinstance(parsed, dict):
                normalized["params"] = parsed

        params = normalized.get("params")
        if not isinstance(params, dict):
            params = {}
            normalized["params"] = params

        # Pull approved / idempotency_key from params if omitted at top level.
        if "approved" not in normalized and "approved" in params:
            normalized["approved"] = self._as_bool(params.pop("approved"))
        if "idempotency_key" not in normalized and "idempotency_key" in params:
            normalized["idempotency_key"] = str(params.pop("idempotency_key") or "")

        # Hoist flattened top-level keys into params before Pydantic strips unknown fields.
        _reserved = {"action", "params", "approved", "idempotency_key", "last_user_message", "is_telegram_request"}
        for key in list(normalized.keys()):
            if key not in _reserved and normalized.get(key) is not None:
                params.setdefault(key, normalized.pop(key))

        return normalized

    def _run(self, action: str, params: dict | None = None, approved: bool = False, idempotency_key: str = "") -> str:
        action = self._canonical_action(action)
        params = dict(params or {})
        if action == "delete_mail" and not (params.get("message_id") or params.get("id") or params.get("_id")) and (
            params.get("message_ids") or params.get("ids")
        ):
            action = "delete_mails"
        mutation_key = idempotency_key or f"decisionsai-{uuid.uuid4()}"
        try:
            client = configured_tensology_client(source=str(params.pop("source", "decisionsai")))
            if action == "capabilities":
                result = client.get("capabilities")
            elif action == "list_mail":
                result = self._list_mail_filtered(client, params)
            elif action == "read_mail":
                message_id = params.pop("message_id", None) or params.pop("id", None) or params.pop("_id", None)
                if not message_id:
                    raise KeyError("message_id")
                include_thread = self._as_bool(params.pop("include_thread", False))
                query = {"include_thread": "true"} if include_thread else None
                result = client.get(f"mail/messages/{message_id}", query)
            elif action == "read_latest_mail":
                include_thread = self._as_bool(params.pop("include_thread", False))
                if self._has_mail_search_filters(params):
                    listing = self._list_mail_filtered(client, {**params, "limit": 1}) or {}
                else:
                    params["limit"] = 1
                    params["page"] = 1
                    listing = client.get("mail/messages", params) or {}
                emails = listing.get("emails") if isinstance(listing, dict) else None
                if not isinstance(emails, list) or not emails:
                    result = {"emails": [], "total": 0}
                else:
                    latest = emails[0] if isinstance(emails[0], dict) else {}
                    message_id = str(
                        latest.get("_id")
                        or latest.get("id")
                        or latest.get("message_id")
                        or latest.get("messageId")
                        or ""
                    ).strip()
                    if not message_id:
                        raise ValueError("Latest mail summary did not include a message ID.")
                    query = {"include_thread": "true"} if include_thread else None
                    result = client.get(f"mail/messages/{message_id}", query)
            elif action == "download_mail_attachment":
                from distr.core.incoming.mailshot_media import fetch_mailshot_attachment_bytes

                message_id = str(params.get("message_id") or params.get("id") or params.get("_id") or "").strip()
                attachment_id = str(params.get("attachment_id") or "").strip()
                if not message_id or not attachment_id:
                    return "Error: download_mail_attachment requires params.message_id and params.attachment_id."
                filename_hint = str(params.get("filename") or params.get("name") or "").strip()
                dest = Path(str(params.get("destination_dir") or Path.home() / "Downloads")).expanduser()
                dest.mkdir(parents=True, exist_ok=True)
                data, mime, filename = fetch_mailshot_attachment_bytes(
                    message_id, attachment_id, filename_hint=filename_hint,
                )
                target = dest / Path(filename or filename_hint or "attachment").name
                target.write_bytes(data)
                result = {
                    "path": str(target),
                    "filename": target.name,
                    "mime_type": mime,
                    "size": len(data),
                    "message_id": message_id,
                    "attachment_id": attachment_id,
                }
            elif action == "list_drafts":
                result = client.get("mail/drafts", params)
            elif action == "save_draft":
                result = client.post("mail/drafts", params, idempotency_key=mutation_key)
            elif action == "send_mail":
                if not approved:
                    return "Approval required: show the recipient, subject, and message preview, then ask whether to send it."
                result = client.post("mail/send", params, idempotency_key=mutation_key, approved=True)
            elif action == "reply_mail":
                message_id = str(params.get("message_id") or params.get("id") or params.get("_id") or "").strip()
                body = str(params.get("body") or params.get("text") or "").strip()
                if not message_id or not body:
                    return "Error: reply_mail requires params.message_id and params.body."
                original = client.get(f"mail/messages/{message_id}") or {}
                orig_email = original.get("email") if isinstance(original.get("email"), dict) else original
                to_addr = str(
                    params.get("to")
                    or orig_email.get("replyTo")
                    or orig_email.get("reply_to")
                    or orig_email.get("from")
                    or orig_email.get("sender")
                    or ""
                ).strip()
                if not to_addr:
                    return "Error: Could not determine recipient from the original Mailshot message."
                orig_subj = str(orig_email.get("subject") or "").strip()
                subject = str(params.get("subject") or "").strip() or (
                    orig_subj if orig_subj.lower().startswith("re:") else f"Re: {orig_subj}"
                )
                rfc_id = str(
                    orig_email.get("messageId")
                    or orig_email.get("message_id")
                    or orig_email.get("inReplyTo")
                    or ""
                ).strip()
                mail_payload: dict[str, Any] = {
                    "to": to_addr,
                    "subject": subject,
                    "body": body,
                }
                if rfc_id:
                    mail_payload["inReplyTo"] = rfc_id
                if params.get("cc"):
                    mail_payload["cc"] = params["cc"]
                if params.get("bcc"):
                    mail_payload["bcc"] = params["bcc"]
                if not approved:
                    draft_res = client.post("mail/drafts", mail_payload, idempotency_key=mutation_key)
                    result = {"mode": "draft", "to": to_addr, "subject": subject, "draft": draft_res}
                else:
                    send_res = client.post("mail/send", mail_payload, idempotency_key=mutation_key, approved=True)
                    result = {"mode": "sent", "to": to_addr, "subject": subject, "result": send_res}
            elif action == "delete_mail":
                message_id = params.get("message_id") or params.get("id") or params.get("_id")
                if not isinstance(message_id, str) or not re.fullmatch(
                    r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", message_id
                ):
                    return "Error: delete_mail needs exactly one Mailshot record ID in params.message_id."
                if not approved:
                    return "Blocked: confirm which Mailshot email to move to Bin and obtain the user's approval."
                result = client.delete(f"mail/messages/{message_id}", idempotency_key=mutation_key)
                if not isinstance(result, dict) or result.get("id") != message_id or result.get("bin") is not True:
                    return "Error: Mailshot did not confirm that this email moved to Bin."
            elif action == "delete_mails":
                raw_ids = params.get("message_ids") or params.get("ids") or []
                if isinstance(raw_ids, str):
                    raw_ids = [item.strip() for item in raw_ids.split(",") if item.strip()]
                if not isinstance(raw_ids, list) or not raw_ids:
                    return "Error: delete_mails requires a non-empty list of Mailshot record IDs in params.message_ids."
                if len(raw_ids) > 50:
                    return "Error: delete_mails supports at most 50 emails per call."
                if not approved:
                    return "Blocked: confirm which Mailshot emails to move to Bin and set approved=true."
                moved: list[str] = []
                failed: list[dict[str, str]] = []
                for idx, raw_mid in enumerate(raw_ids):
                    mid = str(raw_mid or "").strip()
                    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", mid):
                        failed.append({"id": mid, "error": "invalid_id"})
                        continue
                    try:
                        res = client.delete(f"mail/messages/{mid}", idempotency_key=f"{mutation_key}-{idx}")
                        if isinstance(res, dict) and res.get("id") == mid and res.get("bin") is True:
                            moved.append(mid)
                        else:
                            failed.append({"id": mid, "error": "bin_not_confirmed"})
                    except TensologyApiError as exc:
                        failed.append({"id": mid, "error": str(exc)})
                result = {"moved_to_bin": moved, "failed": failed, "count": len(moved)}
            elif action == "list_customers":
                result = client.get("customers", params)
            elif action == "list_projects":
                result = client.get("projects", params)
            elif action == "list_repositories":
                result = client.get("repositories", {"project_id": params["project_id"]})
            elif action == "repository_status":
                repository = self._registered_repository(client, params)
                raw_path = str(repository.get("local_path_hint") or "").strip()
                root = Path(raw_path).expanduser().resolve(strict=False) if raw_path else None
                readable = bool(root and root.is_dir())
                result = client.post(
                    f"repositories/{repository['id']}/status",
                    {
                        "status": "online" if readable else "unavailable",
                        "detail": "Readable local repository" if readable else "Registered local path is unavailable",
                        "machine_name": platform.node(),
                    },
                    idempotency_key=mutation_key,
                )
            elif action == "repository_read_file":
                repository = self._registered_repository(client, params)
                self._authorize_context(client, params, "repository.read_file")
                path = self._inside_repository(self._repository_root(repository), params["path"])
                if not path.is_file():
                    raise ValueError("Requested path is not a file.")
                if path.stat().st_size > 262_144:
                    raise ValueError("File exceeds the 256 KiB read limit.")
                result = {"repository_id": repository["id"], "path": str(path.relative_to(self._repository_root(repository))), "content": path.read_text(encoding="utf-8", errors="replace")}
            elif action in {"repository_search", "repository_find_related_files"}:
                repository = self._registered_repository(client, params)
                operation = "repository.search" if action == "repository_search" else "repository.find_related_files"
                self._authorize_context(client, params, operation)
                query = str(params.get("query") or params.get("message") or "").strip()
                if not query:
                    raise ValueError("query is required.")
                result = self._search_repository(self._repository_root(repository), query)
            elif action == "repository_git_metadata":
                repository = self._registered_repository(client, params)
                self._authorize_context(client, params, "repository.git_metadata")
                root = self._repository_root(repository)
                status_lines = self._git(root, "status", "--short").splitlines()
                result = {
                    "repository_id": repository["id"],
                    "branch": self._git(root, "rev-parse", "--abbrev-ref", "HEAD"),
                    "revision": self._git(root, "rev-parse", "HEAD"),
                    "status": status_lines[:200],
                    "status_total": len(status_lines),
                    "status_truncated": len(status_lines) > 200,
                }
            elif action == "laya_assess_discussion":
                from distr.core.laya_runtime import assess_request

                message = str(params.get("message") or "").strip()
                ticket_context = str(params.get("ticket_context") or "").strip()
                if not message or not ticket_context:
                    raise ValueError("message and ticket_context are required.")
                message_terms = self._terms(message)
                context_terms = self._terms(ticket_context)
                overlap = sorted(message_terms & context_terms)
                result = {
                    "laya": assess_request(message),
                    "scope_signal": "related" if overlap else "needs_review",
                    "overlap_terms": overlap[:20],
                    "note": "LAYA is advisory; the discussion model must make the final scoped decision.",
                }
            elif action == "sync_project":
                result = client.post("projects", params, idempotency_key=mutation_key)
            elif action == "list_time_entries":
                result = client.get("time-entries", params)
            elif action == "create_time_entry":
                result = client.post("time-entries", params, idempotency_key=mutation_key)
            elif action == "update_time_entry":
                entry_id = params.pop("entry_id")
                result = client.patch(f"time-entries/{entry_id}", params, idempotency_key=mutation_key)
            elif action == "list_invoices":
                result = client.get("invoices", params)
            elif action == "get_invoice":
                result = client.get(f"invoices/{params['invoice_id']}")
            elif action == "create_invoice":
                if not approved:
                    return "Approval required: show the invoice preview, then ask whether to create it."
                result = client.post("invoices", params, idempotency_key=mutation_key, approved=True)
            elif action == "update_invoice":
                if not approved:
                    return "Approval required: show the invoice changes, then ask whether to apply them."
                invoice_id = params.pop("invoice_id")
                result = client.patch(
                    f"invoices/{invoice_id}",
                    params,
                    idempotency_key=mutation_key,
                    approved=True,
                )
            else:
                return f"Unsupported Tensology action: {action}"
            return json.dumps(result, ensure_ascii=False, default=str)
        except KeyError as exc:
            return f"Missing required parameter: {exc.args[0]}"
        except TensologyApiError as exc:
            if action == "delete_mail":
                return f"Error: Could not move Mailshot email to Bin ({exc.code}): {exc}"
            return f"Tensology error ({exc.code}): {exc}"
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            if action.startswith("repository_"):
                return f"Repository context error: {exc}"
            return f"Error: {exc}"

    async def _arun(self, **kwargs) -> str:
        return self._run(**kwargs)

    @staticmethod
    def _as_bool(value: Any) -> bool:
        if isinstance(value, bool):
            return value
        return str(value or "").strip().lower() in {"1", "true", "yes", "on", "thread"}

    @staticmethod
    def _registered_repository(client, params: dict[str, Any]) -> dict[str, Any]:
        project_id = int(params["project_id"])
        repository_id = int(params["repository_id"])
        repositories = client.get("repositories", {"project_id": project_id})
        repository = next((item for item in repositories if int(item.get("id", 0)) == repository_id), None)
        if not repository:
            raise ValueError("Repository is not registered, enabled, and assigned to this machine.")
        return repository

    @staticmethod
    def _authorize_context(client, params: dict[str, Any], operation: str) -> None:
        context_token = str(params.get("context_token") or "").strip()
        if not context_token:
            raise ValueError("A signed ticket context token is required.")
        client.post(
            "context/verify",
            {
                "context_token": context_token,
                "operation": operation,
                "repository_id": int(params["repository_id"]),
            },
            idempotency_key=f"context-{uuid.uuid4()}",
        )

    @staticmethod
    def _repository_root(repository: dict[str, Any]) -> Path:
        raw_path = str(repository.get("local_path_hint") or "").strip()
        if not raw_path:
            raise ValueError("Repository has no local path registered.")
        root = Path(raw_path).expanduser().resolve(strict=True)
        if not root.is_dir():
            raise ValueError("Registered repository path is not a directory.")
        return root

    @staticmethod
    def _inside_repository(root: Path, relative_path: Any) -> Path:
        requested = Path(str(relative_path or ""))
        if requested.is_absolute() or ".." in requested.parts:
            raise ValueError("Only relative paths inside the registered repository are allowed.")
        resolved = (root / requested).resolve(strict=True)
        try:
            resolved.relative_to(root)
        except ValueError as exc:
            raise ValueError("Path escapes the registered repository.") from exc
        return resolved

    @staticmethod
    def _search_repository(root: Path, query: str) -> dict[str, Any]:
        terms = TensologyWorkspaceTool._terms(query)
        terms -= {
            "and", "are", "code", "evidence", "exact", "file", "files", "for", "from", "handle",
            "how", "line", "lines", "repository", "scoped", "that", "the", "this", "ticket", "use",
            "what", "when", "where", "which", "with", "you", "your",
        }
        if not terms:
            raise ValueError("query must include searchable words.")
        matches = []
        excluded = {".git", ".venv", ".decisions", ".cursor", "node_modules", "dist", "build", "__pycache__"}
        for directory, names, files in os.walk(root, followlinks=False):
            names[:] = [name for name in names if name not in excluded and not (Path(directory) / name).is_symlink()]
            for filename in files:
                path = Path(directory) / filename
                if path.is_symlink():
                    continue
                relative = str(path.relative_to(root))
                filename_match = terms & TensologyWorkspaceTool._terms(relative)
                snippet_candidates = []
                matched_terms = set(filename_match)
                try:
                    if path.stat().st_size > 1_048_576:
                        continue
                    raw_content = path.read_bytes()
                except OSError:
                    continue
                if b"\0" in raw_content:
                    continue
                try:
                    content = raw_content.decode("utf-8")
                except UnicodeDecodeError:
                    continue
                for line_number, line in enumerate(content.splitlines(), 1):
                    line_matches = terms & TensologyWorkspaceTool._terms(line)
                    if line_matches:
                        matched_terms.update(line_matches)
                        snippet_candidates.append((
                            sum(len(term) ** 2 for term in line_matches),
                            {"line": line_number, "text": line.strip()[:240]},
                        ))
                snippet_candidates.sort(key=lambda item: (-item[0], item[1]["line"]))
                snippets = [item[1] for item in snippet_candidates[:3]]
                if filename_match or snippets:
                    matches.append({
                        "path": relative,
                        "snippets": snippets,
                        "score": sum(len(term) ** 2 for term in matched_terms),
                    })
        matches.sort(key=lambda item: (-item["score"], item["path"]))
        for match in matches:
            match.pop("score")
        return {"matches": matches[:100], "truncated": len(matches) > 100}

    @staticmethod
    def _git(root: Path, *args: str) -> str:
        completed = subprocess.run(
            ["git", *args], cwd=root, capture_output=True, text=True, timeout=10, check=True,
        )
        return completed.stdout.strip()

    @staticmethod
    def _terms(value: str) -> set[str]:
        return {term for term in ''.join(character.lower() if character.isalnum() else ' ' for character in value).split() if len(term) >= 3}

    @staticmethod
    def _has_mail_search_filters(params: dict[str, Any]) -> bool:
        return any(
            str(params.get(key) or "").strip()
            for key in ("query", "q", "search", "from", "sender", "subject")
        )

    @staticmethod
    def _email_matches_query(
        email: dict[str, Any],
        raw_query: str,
        sender_filter: str = "",
        subject_filter: str = "",
    ) -> bool:
        if not isinstance(email, dict):
            return False
        sender_haystack = " ".join(str(email.get(k) or "") for k in ("from", "sender", "replyTo", "reply_to")).lower()
        subject_haystack = str(email.get("subject") or "").lower()
        if sender_filter and sender_filter.lower() not in sender_haystack:
            return False
        if subject_filter and subject_filter.lower() not in subject_haystack:
            return False
        if not raw_query:
            return True

        haystack = " ".join(
            str(email.get(k) or "")
            for k in ("subject", "from", "sender", "to", "snippet", "preview", "body", "text_body", "text")
        ).lower()
        clauses = [c.strip() for c in re.split(r"\s+\bOR\b\s+", raw_query) if c.strip()]
        if not clauses:
            return True
        for clause in clauses:
            terms = [t.strip(" \"'()").lower() for t in clause.split()]
            terms = [t for t in terms if t]
            if terms and all(t in haystack for t in terms):
                return True
        return False

    @staticmethod
    def _mail_dedup_key(email: dict[str, Any], fallback_idx: int) -> str:
        for key in ("_id", "id", "messageId", "message_id"):
            val = str(email.get(key) or "").strip()
            if val:
                return val
        return f"row-{fallback_idx}"

    def _list_mail_filtered(self, client: Any, params: dict[str, Any]) -> Any:
        if not self._has_mail_search_filters(params):
            return client.get("mail/messages", params)

        raw_query = str(params.get("query") or params.get("q") or params.get("search") or "").strip()
        sender_filter = str(params.get("from") or params.get("sender") or "").strip()
        subject_filter = str(params.get("subject") or "").strip()

        first_response = client.get("mail/messages", dict(params))
        if not isinstance(first_response, dict):
            return first_response
        first_emails = first_response.get("emails")
        if not isinstance(first_emails, list):
            return first_response

        if first_emails and all(
            self._email_matches_query(row, raw_query, sender_filter, subject_filter)
            for row in first_emails
        ):
            return first_response

        try:
            requested_limit = max(1, min(50, int(params.get("limit") or 10)))
        except (TypeError, ValueError):
            requested_limit = 10

        matched: list[dict[str, Any]] = []
        seen: set[str] = set()
        scanned = 0

        def _collect(rows: list[Any]) -> None:
            nonlocal scanned
            for row in rows:
                scanned += 1
                if not isinstance(row, dict):
                    continue
                key = self._mail_dedup_key(row, scanned)
                if key in seen:
                    continue
                seen.add(key)
                if self._email_matches_query(row, raw_query, sender_filter, subject_filter):
                    matched.append(row)

        _collect(first_emails)
        first_limit = 0
        try:
            first_limit = int(params.get("limit") or 0)
        except (TypeError, ValueError):
            first_limit = 0
        first_page = 1
        try:
            first_page = int(params.get("page") or 1)
        except (TypeError, ValueError):
            first_page = 1

        # If the server ignored query filters and returned unrelated rows, scan up to 5 pages of 50.
        try:
            total_reported = int(first_response.get("total") or 0)
        except (TypeError, ValueError):
            total_reported = 0
        exhausted_first = (
            first_limit > 0
            and len(first_emails) < first_limit
            and first_page == 1
            and total_reported <= len(first_emails)
        )
        if len(matched) < requested_limit and not exhausted_first:
            start_page = 2 if (first_page == 1 and first_limit >= 50) else 1
            for page_num in range(start_page, 6):
                scan_params: dict[str, Any] = {"limit": 50, "page": page_num}
                if params.get("folder"):
                    scan_params["folder"] = params["folder"]
                page_resp = client.get("mail/messages", scan_params) or {}
                page_rows = page_resp.get("emails") if isinstance(page_resp, dict) else None
                if not isinstance(page_rows, list) or not page_rows:
                    break
                _collect(page_rows)
                if len(matched) >= requested_limit or len(page_rows) < 50:
                    break

        return {
            **first_response,
            "emails": matched[:requested_limit],
            "total": len(matched),
            "filtered_locally": True,
            "scanned_count": scanned,
        }
