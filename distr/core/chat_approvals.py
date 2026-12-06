"""In-chat approval cards for Chat agents (browser actions and deletes).

Reuses the Development approval machinery end to end: the agent asks the app
over HTTP (/api/dev-approvals/request), the app posts an Approve/Deny card into
the Chat or group thread, only a real same-origin click can approve, the app
hands out a one-shot HMAC-signed approval_id, and the agent consumes it once.

Everything here fails CLOSED: no thread to show the card in, the app not
reachable, any error, a deny, or no answer within 15 minutes all mean "no",
and the agent is told not to retry. There is no Qt dialog path.
"""
from __future__ import annotations

import logging
from contextvars import ContextVar
from typing import Any, Optional

logger = logging.getLogger(__name__)

APPROVAL_TTL_S = 15 * 60          # matches routes/dev_approvals.APPROVAL_TTL
WAIT_GRACE_S = 20                 # let the server mark it expired before we give up
HEADLESS_APPROVAL_TIMEOUT_S = 90.0  # avoid 15-minute silent stalls on Telegram/voice turns
TOOL_TIMEOUT_S = APPROVAL_TTL_S + 60.0

_APPROVAL_SURFACE: ContextVar[str] = ContextVar("decisions_approval_surface", default="web")


def set_approval_surface(surface: str) -> None:
    """Record the active interaction surface ('web', 'telegram', or 'voice') for approval UX."""
    norm = str(surface or "web").strip().lower()
    _APPROVAL_SURFACE.set(norm if norm in {"web", "telegram", "voice"} else "web")


def current_approval_surface() -> str:
    return _APPROVAL_SURFACE.get()


class Decision(tuple):
    """(approved: bool, message: str) — message is what the agent should be told."""

    def __new__(cls, approved: bool, message: str = ""):
        return super().__new__(cls, (bool(approved), message))

    @property
    def approved(self) -> bool:
        return self[0]

    @property
    def message(self) -> str:
        return self[1]

    def __bool__(self) -> bool:  # `if request_in_chat(...)` reads naturally
        return self[0]


def sensitive_ask_enabled() -> bool:
    """Settings › Initiative › 'Ask before sensitive actions'. Unknown => ask."""
    try:
        from distr.core.settings import load_settings_from_db

        value = load_settings_from_db().get("initiative_ask_sensitive", True)
        return value is None or bool(value)
    except Exception:
        logger.warning("could not read initiative_ask_sensitive; asking", exc_info=True)
        return True


def current_chat_id() -> Optional[int]:
    try:
        from distr.core.chat import ChatService

        value = ChatService.get_current_chat_id()
        return int(value) if value else None
    except Exception:
        logger.warning("could not resolve the current chat for an approval", exc_info=True)
        return None


def _owner() -> str:
    from distr.core.agent.owner_identity import owner_label

    return owner_label()


def _notify_telegram_approval_pending(label: str, timeout_s: float, request_id: str = "") -> None:
    """Best-effort inline Approve/Deny card to Telegram when an approval request is waiting."""
    try:
        from distr.core.kanban.ticket_workflow_engagement import _telegram_manager_from_app

        manager = _telegram_manager_from_app()
        if manager is None or not hasattr(manager, "send_to_telegram"):
            return
        reply_markup = None
        if request_id:
            reply_markup = {
                "inline_keyboard": [[
                    {"text": "Approve", "callback_data": f"devapr:approve:{request_id}"},
                    {"text": "Deny", "callback_data": f"devapr:deny:{request_id}"},
                ]]
            }
        text = (
            f"Approval needed: {label}. "
            f"Tap Approve or Deny below, or reply approve/deny within {int(timeout_s)}s."
        )
        manager.send_to_telegram(text, reply_markup=reply_markup)
    except Exception:
        logger.debug("could not send Telegram approval notice", exc_info=True)


def request_in_chat(tool: str, action: str, args: dict[str, Any], summary: str,
                    details: Optional[dict[str, Any]] = None, *, chat_id: Optional[int] = None,
                    timeout_s: Optional[float] = None) -> Decision:
    """Show an Approve/Deny card in the Chat thread and wait for the owner's click."""
    from distr.core.workflow import dev_approvals

    surface = current_approval_surface()
    if timeout_s is None:
        effective_timeout = HEADLESS_APPROVAL_TIMEOUT_S if surface in {"telegram", "voice"} else float(APPROVAL_TTL_S + WAIT_GRACE_S)
    else:
        effective_timeout = float(timeout_s)

    chat_id = chat_id or current_chat_id()
    label = summary.strip() or f"{tool} {action}"
    if not chat_id:
        return Decision(False, f"Not done: there is no Chat thread to ask {_owner()} in ({label}). Do not retry.")
    context = {"chat_id": int(chat_id), "turn_id": None}
    try:
        req = dev_approvals.request_approval(tool, action, args or {}, label, details or {}, context=context)
        if req.get("error") or not req.get("request_id"):
            return Decision(False, f"Not done: the approval card could not be shown ({req.get('error') or 'no id'}). Do not retry.")
        rid = req["request_id"]
        if surface == "telegram":
            _notify_telegram_approval_pending(label, effective_timeout, request_id=rid)
        st = dev_approvals.wait(rid, effective_timeout)
        status = st.get("status")
        if status == "approved" and st.get("approval_id") and dev_approvals.consume(
                st["approval_id"], tool, action, args or {}, context=context):
            return Decision(True, f"Approved by {_owner()}.")
        if status == "denied":
            return Decision(False, f"{_owner()} denied this: {label}. Do not retry.")
        if status in ("expired", "pending"):
            if surface in {"telegram", "voice"}:
                return Decision(
                    False,
                    f"No approval received within {int(effective_timeout)}s on {surface} ({label}). "
                    "Tell the user an approval card is waiting in DecisionsAI or Remote and do not retry until they approve.",
                )
            return Decision(False, f"No answer within 15 minutes, treated as denied: {label}. Do not retry unless {_owner()} asks.")
        return Decision(False, f"Not done: approval failed ({st.get('detail') or status}). Do not retry.")
    except Exception:
        logger.warning("in-chat approval failed; refusing", exc_info=True)
        return Decision(False, f"Not done: the approval could not be completed ({label}). Do not retry.")
