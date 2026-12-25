"""Ambient capability context for in-process tool boundaries."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar, Token
from typing import Any, Iterator

_CURRENT_TOKEN: ContextVar[Any] = ContextVar("decisions_trust_capability_token", default=None)


def get_current_capability_token() -> Any:
    return _CURRENT_TOKEN.get()


def set_current_capability_token(token: Any) -> Token:
    return _CURRENT_TOKEN.set(token)


def reset_current_capability_token(reset_token: Token) -> None:
    _CURRENT_TOKEN.reset(reset_token)


@contextmanager
def capability_context(token: Any) -> Iterator[Any]:
    """Make a capability token active for every tool call inside this context."""
    if token is None:
        yield None
        return
    from distr.core.trust.capabilities import _coerce_token

    resolved = _coerce_token(token)
    if resolved is None:
        yield None
        return
    reset = _CURRENT_TOKEN.set(resolved)
    try:
        yield resolved
    finally:
        _CURRENT_TOKEN.reset(reset)


def _record_tool_gate(*, token: Any, action: str, allowed: bool, would_deny: bool,
                      blocked: bool, reasons: list[str], entry_point: str) -> None:
    try:
        from distr.core.workflow.queue_metrics import record_event

        record_event(
            "trust_tool_evaluated",
            token_id=str(getattr(token, "token_id", "") or ""),
            contract_id=str(getattr(token, "contract_id", "") or ""),
            action=str(action or ""),
            allowed=bool(allowed),
            would_deny=bool(would_deny),
            blocked=bool(blocked),
            reasons=list(reasons or []),
            entry_point=entry_point,
        )
    except Exception:
        pass


def tool_capability_error(
    token: Any,
    action: str,
    *,
    entry_point: str = "tool_boundary",
    mode: str | None = None,
    **kwargs: Any,
) -> str:
    """Return a refusal reason for a tool action, or '' when allowed.

    ``off`` does nothing. ``shadow`` records would-deny telemetry but allows.
    ``enforce`` fails closed when no token is present or the capability is absent.
    """
    from distr.core.trust.capabilities import _coerce_token, check_capability
    from distr.core.trust.gate import normalize_trust_kernel_mode, trust_kernel_mode

    resolved_mode = normalize_trust_kernel_mode(mode) if mode is not None else trust_kernel_mode()
    if resolved_mode == "off":
        return ""
    resolved = _coerce_token(token)
    if resolved is None:
        reasons = ["Trust Gate: no capability token is active for this tool call."]
        _record_tool_gate(
            token=None, action=action, allowed=False, would_deny=True,
            blocked=resolved_mode == "enforce", reasons=reasons, entry_point=entry_point,
        )
        return "" if resolved_mode == "shadow" else "; ".join(reasons)
    allowed, reasons = check_capability(resolved, action, **kwargs)
    if allowed:
        _record_tool_gate(
            token=resolved, action=action, allowed=True, would_deny=False,
            blocked=False, reasons=[], entry_point=entry_point,
        )
        return ""
    _record_tool_gate(
        token=resolved, action=action, allowed=False, would_deny=True,
        blocked=resolved_mode == "enforce", reasons=reasons, entry_point=entry_point,
    )
    return "" if resolved_mode == "shadow" else "; ".join(reasons or ["Capability denied."])


def enforce_active_capability(action: str, *, entry_point: str = "tool_boundary", **kwargs: Any) -> str:
    """Enforce the ambient capability token for a tool wrapper."""
    return tool_capability_error(
        get_current_capability_token(), action, entry_point=entry_point, **kwargs,
    )


def require_active_capability(action: str, **kwargs: Any) -> bool:
    """Raise CapabilityDenied when the ambient token refuses the tool action."""
    from distr.core.trust.capabilities import CapabilityDenied

    reason = enforce_active_capability(action, **kwargs)
    if reason:
        raise CapabilityDenied(action, [reason], token=get_current_capability_token())
    return True


def context_index_freshness(root: Any = None) -> dict:
    """Freshness check for the committed context index (``.decisions/context/index.md``)."""
    from pathlib import Path

    from distr.core.harness.context_index import check_context_index

    base = Path(root) if root is not None else Path(__file__).resolve().parents[3]
    return check_context_index(base)


def require_context_index_fresh(root: Any = None) -> dict:
    """Raise when the context index is missing or stale (callers regenerate first)."""
    result = context_index_freshness(root)
    if not result.get("ok"):
        raise RuntimeError(
            "context index is stale ("
            + (result.get("reason") or f"changed={result.get('changed')} missing={result.get('missing')}")
            + "); run `decisions context index`"
        )
    return result
