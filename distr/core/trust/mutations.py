"""Mutation entry points guarded by checksum-bound propose-and-confirm tokens.

Three migrated paths: ``board.cancel``, ``email.send``, ``deploy.commit``.

Rollout flags
-------------
``DECISIONS_PROPOSE_CONFIRM=enforce`` — tokens are mandatory on these paths.
``DECISIONS_LEGACY_APPROVAL=1``        — keep the legacy approval path (one release).
Default: legacy path (so existing UI/agent flows keep working until the GUI
shows the checksummed change list); the propose/confirm API itself always
requires a token.
"""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from typing import Any, Callable

from .propose_confirm import ChangeItem, ProposeConfirmError, confirm as _confirm, propose

TOOLS = ("board.cancel", "email.send", "deploy.commit")


def _truthy(value: str | None) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def propose_confirm_enforced() -> bool:
    raw = (os.environ.get("DECISIONS_PROPOSE_CONFIRM") or "").strip().lower()
    return raw in {"1", "true", "yes", "on", "enforce", "enforced"}


def legacy_approval_enabled() -> bool:
    raw = os.environ.get("DECISIONS_LEGACY_APPROVAL")
    if raw is not None and raw.strip() != "":
        return _truthy(raw)
    return not propose_confirm_enforced()


def current_session_id() -> str:
    return (os.environ.get("DECISIONS_SESSION_ID") or "").strip() or "default"


def _session_for(explicit: str | None) -> str:
    return str(explicit or "").strip() or current_session_id()


def enforce_or_legacy(
    tool: str,
    args: dict[str, Any],
    confirmation_token: str | None,
    *,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Consume a token when supplied; require one unless legacy approval is on."""
    if confirmation_token:
        record = _confirm(
            str(confirmation_token),
            tool=tool,
            args=args,
            session_id=_session_for(session_id),
        )
        return {"mode": "token", "confirmation": record}
    if legacy_approval_enabled():
        return {"mode": "legacy_approval"}
    from .gate import PolicyDenied

    raise PolicyDenied(
        tool,
        [
            f"{tool} requires a checksum-bound confirmation token (propose first, show the change list, "
            "then confirm); set DECISIONS_LEGACY_APPROVAL=1 only for the legacy path"
        ],
        decision={"action": "require_approval", "allowed": False,
                  "reasons": ["checksum-bound confirmation token required"]},
        entry_point="mutations",
    )


# ------------------------------------------------------------------ board.cancel


def propose_board_cancel(
    session_id_to_cancel: int | str,
    *,
    reason: str = "Stopped by the user.",
    session_id: str | None = None,
    ttl_seconds: int = 300,
) -> dict[str, Any]:
    items = [ChangeItem(
        target=f"execution_session:{session_id_to_cancel}",
        action="cancel",
        detail=str(reason),
        before={"status": "running"},
        after={"status": "cancelled", "reason": str(reason)},
    )]
    return propose(
        "board.cancel",
        {"session_id": int(session_id_to_cancel) if str(session_id_to_cancel).isdigit() else session_id_to_cancel,
         "reason": str(reason)},
        items,
        session_id=_session_for(session_id),
        ttl_seconds=ttl_seconds,
    )


def execute_board_cancel(
    token: str,
    *,
    session_id_to_cancel: int | str,
    reason: str = "Stopped by the user.",
    session_id: str | None = None,
    executor: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    args = {
        "session_id": int(session_id_to_cancel) if str(session_id_to_cancel).isdigit() else session_id_to_cancel,
        "reason": str(reason),
    }
    record = _confirm(token, tool="board.cancel", args=args, session_id=_session_for(session_id))
    if executor is not None:
        executor(session_id_to_cancel, reason=reason)
    else:
        from distr.core.kanban.project_execution import cancel_execution_session

        cancel_execution_session(session_id_to_cancel, reason=reason)
    return {"tool": "board.cancel", "confirmed": record, "executed": True, **args}


# ------------------------------------------------------------------ email.send


def _email_args(to: Any, subject: Any, body: Any, cc: Any, bcc: Any, body_type: Any) -> dict[str, Any]:
    return {
        "to": str(to or ""),
        "subject": str(subject or ""),
        "body": str(body or ""),
        "body_type": str(body_type or "plain"),
        "cc": str(cc or ""),
        "bcc": str(bcc or ""),
    }


def propose_email_send(
    *,
    to: str,
    subject: str = "",
    body: str = "",
    body_type: str = "plain",
    cc: str | None = None,
    bcc: str | None = None,
    session_id: str | None = None,
    ttl_seconds: int = 300,
) -> dict[str, Any]:
    args = _email_args(to, subject, body, cc, bcc, body_type)
    body_hash = hashlib.sha256(args["body"].encode("utf-8")).hexdigest()[:12]
    items = [ChangeItem(
        target=f"email:{args['to']}",
        action="send",
        detail=f"subject={args['subject']!r} body_sha={body_hash} cc={args['cc'] or '-'} bcc={args['bcc'] or '-'}",
        after={"to": args["to"], "subject": args["subject"], "cc": args["cc"], "bcc": args["bcc"],
               "body_chars": len(args["body"])},
    )]
    return propose("email.send", args, items, session_id=_session_for(session_id), ttl_seconds=ttl_seconds)


def execute_email_send(
    token: str,
    *,
    to: str,
    subject: str = "",
    body: str = "",
    body_type: str = "plain",
    cc: str | None = None,
    bcc: str | None = None,
    session_id: str | None = None,
    connector: Any = None,
) -> dict[str, Any]:
    if connector is None:
        raise ValueError("connector is required to execute email.send (no implicit real send)")
    args = _email_args(to, subject, body, cc, bcc, body_type)
    record = _confirm(token, tool="email.send", args=args, session_id=_session_for(session_id))
    ok = bool(connector.send_email(args["to"], args["subject"], args["body"], args["body_type"],
                                   args["cc"] or None, args["bcc"] or None))
    return {"tool": "email.send", "confirmed": record, "executed": ok}


def guard_email_send(
    *,
    to: str,
    subject: str = "",
    body: str = "",
    body_type: str = "plain",
    cc: str | None = None,
    bcc: str | None = None,
    confirmation_token: str | None = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Call-site guard: consume token if given, else require one unless legacy is on."""
    args = _email_args(to, subject, body, cc, bcc, body_type)
    return enforce_or_legacy("email.send", args, confirmation_token, session_id=session_id)


# ------------------------------------------------------------------ deploy.commit


def _deploy_args(plan: dict[str, Any]) -> dict[str, Any]:
    canonical = json.dumps(plan, sort_keys=True, default=str)
    return {
        "target": str((plan or {}).get("target") or ""),
        "plan_sha256": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
        "migrations": len((plan or {}).get("migrations") or []),
    }


def propose_deploy_commit(plan: dict[str, Any], *, session_id: str | None = None,
                          ttl_seconds: int = 300) -> dict[str, Any]:
    args = _deploy_args(plan)
    items = [ChangeItem(
        target=f"deploy:{args['target'] or 'unknown'}",
        action="commit",
        detail=f"plan_sha={args['plan_sha256'][:12]} migrations={args['migrations']}",
        after={"target": args["target"], "migrations": args["migrations"]},
    )]
    return propose("deploy.commit", args, items, session_id=_session_for(session_id), ttl_seconds=ttl_seconds)


def guard_deploy_commit(
    plan: dict[str, Any],
    *,
    confirmation_token: str | None = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    return enforce_or_legacy("deploy.commit", _deploy_args(plan), confirmation_token, session_id=session_id)
