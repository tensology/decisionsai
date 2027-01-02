"""Rewrite assistant completion claims that are not backed by tool receipts.

The existing ``action_claim_guard`` catches zero-tool hallucinations. This
module covers the other half of the false-success class: a tool ran, the
assistant said "Sent" / "Done" / "created all N", but the receipt is missing,
queued, failed, or partial.
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from distr.core.agent.tool_outcome import (
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_PARTIAL,
    STATUS_QUEUED,
    STATUS_TIMED_OUT,
    ToolOutcome,
    outcomes_from_messages,
)

logger = logging.getLogger(__name__)

UNBACKED_SEND_FALLBACK = (
    "I queued that delivery, but I do not have a confirmation receipt yet, "
    "so I cannot say it was sent."
)
FAILED_ACTION_FALLBACK = (
    "That action did not complete. I am not going to claim it succeeded."
)
PARTIAL_ACTION_FALLBACK = (
    "That only partly completed. I am not going to claim the whole job is done."
)
PREMATURE_PROMISE_FALLBACK = (
    "I stopped before finishing the remaining work. Ask me to continue and I will "
    "run the outstanding steps instead of only promising them."
)
TIMEOUT_FALLBACK = (
    "That tool ran too long and was stopped before I could verify a result."
)

_COMPLETION_CLAIM_RE = re.compile(
    r"(?i)(?:"
    r"^\s*(?:done|all\s+done|completed|handled|sent|created|scheduled)[.!?\s]*$"
    r"|\b(?:i(?:'ve|\s+have)?\s+(?:just\s+)?(?:sent|created|scheduled|uploaded|emailed|pushed))\b"
    r"|\b(?:has\s+been\s+)?(?:sent|created|scheduled|uploaded)\b"
    r"|\bcreated\s+all\s+\d+"
    r"|\ball\s+\d+\s+(?:events|batches|weeks)\b"
    r")"
)
_HONEST_RE = re.compile(
    r"(?i)\b(?:"
    r"queued|not\s+(?:yet\s+)?(?:sent|confirmed|complete)|"
    r"did\s+not\s+complete|didn't\s+complete|partly|partial|"
    r"only\s+\d+\s+of\s+\d+|failed|timed?\s*out|could\s+not|couldn't|"
    r"cannot\s+say\s+it\s+was\s+sent"
    r")"
)
_ALL_COUNT_RE = re.compile(r"(?i)\b(?:all|every)\s+(\d+)\b")
_STAGED_CLAIM_RE = re.compile(
    r"(?i)\b(?:staged|staging complete|has been staged|i(?:'ve| have) staged)\b"
)
_STAGE_KEY_RE = re.compile(r"\b([A-Z][A-Z0-9]+-\d+)\b")


def _audit_path() -> Path:
    override = str(os.environ.get("DECISIONS_CLAIM_AUDIT_PATH") or "").strip()
    if override:
        return Path(override)
    return Path.home() / ".decisions" / "logs" / "claim_receipt_audit.jsonl"


def record_claim_mismatch(
    *,
    claim: str,
    reason: str,
    outcomes: Iterable[ToolOutcome],
    rewritten: str,
) -> None:
    """Append a compact mismatch record a watcher can read. Never logs secrets."""
    try:
        path = _audit_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "reason": reason,
            "claim": " ".join(str(claim or "").split())[:240],
            "rewritten": " ".join(str(rewritten or "").split())[:240],
            "outcomes": [
                {
                    "tool": item.tool_name,
                    "status": item.status,
                    "requested": item.requested,
                    "succeeded": item.succeeded,
                    "reason": item.reason,
                }
                for item in outcomes
            ],
        }
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, ensure_ascii=True) + "\n")
    except Exception:
        logger.debug("claim/receipt audit write failed", exc_info=True)


def _claims_completion(reply: str) -> bool:
    text = str(reply or "").strip()
    if not text:
        return False
    if _HONEST_RE.search(text):
        return False
    return bool(_COMPLETION_CLAIM_RE.search(text))


def _claimed_all_count(reply: str) -> int | None:
    match = _ALL_COUNT_RE.search(str(reply or ""))
    if not match:
        return None
    try:
        return int(match.group(1))
    except (TypeError, ValueError):
        return None


def evaluate_claim_against_receipts(
    reply: str,
    outcomes: Iterable[ToolOutcome],
) -> tuple[str, str]:
    """Return ``(reply_or_rewrite, reason)``. Empty reason means the claim stands."""
    text = str(reply or "").strip()
    items = list(outcomes or [])
    if not text or not items:
        return text, ""

    if any(item.status == STATUS_TIMED_OUT for item in items) and (
        _claims_completion(text) or not _HONEST_RE.search(text)
    ):
        if _claims_completion(text) or text.lower() in {"done", "done.", "sent", "sent."}:
            return TIMEOUT_FALLBACK, "timeout_without_receipt"

    failed = [item for item in items if item.status == STATUS_FAILED]
    if failed and _claims_completion(text):
        detail = failed[0].result.strip().splitlines()[0][:180] if failed[0].result else ""
        rewrite = FAILED_ACTION_FALLBACK if not detail else f"{FAILED_ACTION_FALLBACK} {detail}"
        return rewrite, "failed_tool_claimed_complete"

    partial = [item for item in items if item.status == STATUS_PARTIAL]
    if partial:
        worst = partial[0]
        created = worst.succeeded if worst.succeeded is not None else 0
        requested = worst.requested if worst.requested is not None else 0
        claimed_all = _claimed_all_count(text)
        if _claims_completion(text) or (claimed_all and requested and claimed_all >= requested):
            rewrite = (
                f"PARTIAL: created {created} of {requested} requested item(s). "
                "The rest did not finish."
                if requested
                else PARTIAL_ACTION_FALLBACK
            )
            return rewrite, "partial_claimed_complete"

    queued = [item for item in items if item.status == STATUS_QUEUED]
    if queued and _claims_completion(text):
        return UNBACKED_SEND_FALLBACK, "queued_claimed_sent"

    if _STAGED_CLAIM_RE.search(text):
        staged_ids: set[str] = set()
        saw_receipt = False
        for item in items:
            receipt_ids = item.evidence.get("ids") or []
            if "STAGE_RECEIPT" in (item.result or ""):
                saw_receipt = True
                staged_ids.update(str(x) for x in receipt_ids)
        claimed_keys = set(_STAGE_KEY_RE.findall(text))
        if not saw_receipt or (claimed_keys and not (claimed_keys & staged_ids) and not staged_ids):
            return (
                "That Jira/ticket staging step did not produce a stage receipt, so I cannot say it was staged.",
                "staged_without_receipt",
            )
        if claimed_keys and staged_ids and not claimed_keys.issubset(staged_ids) and not any(
            key in staged_ids for key in claimed_keys
        ):
            return (
                "That Jira/ticket staging step did not produce a stage receipt, so I cannot say it was staged.",
                "staged_key_mismatch",
            )

    claimed_all = _claimed_all_count(text)
    if claimed_all:
        for item in items:
            if item.requested and item.succeeded is not None and item.succeeded < claimed_all:
                rewrite = (
                    f"PARTIAL: created {item.succeeded} of {item.requested} requested item(s). "
                    "The rest did not finish."
                )
                return rewrite, "count_mismatch"

    return text, ""


def rewrite_assistant_reply(
    reply: str,
    messages: list[dict[str, Any]] | None,
    *,
    extra_outcomes: Iterable[ToolOutcome] | None = None,
) -> str:
    """Rewrite ``reply`` when this turn's tool receipts do not back the claim."""
    outcomes = outcomes_from_messages(messages)
    if extra_outcomes:
        outcomes.extend(extra_outcomes)
    rewritten, reason = evaluate_claim_against_receipts(reply, outcomes)
    if reason:
        record_claim_mismatch(
            claim=reply,
            reason=reason,
            outcomes=outcomes,
            rewritten=rewritten,
        )
        return rewritten
    return str(reply or "")


def rewrite_premature_promise(reply: str, outcomes: Iterable[ToolOutcome] | None = None) -> str:
    """Replace a leftover mid-task promise with an honest incomplete notice."""
    from distr.core.agent.services.llm.tool_routing import is_premature_promise_reply

    text = str(reply or "").strip()
    if not is_premature_promise_reply(text):
        return text
    items = list(outcomes or [])
    partial = next((item for item in items if item.status == STATUS_PARTIAL), None)
    if partial and partial.requested:
        rewrite = (
            f"PARTIAL: created {partial.succeeded or 0} of {partial.requested} requested item(s). "
            "I stopped before finishing the remaining work."
        )
    else:
        rewrite = PREMATURE_PROMISE_FALLBACK
    record_claim_mismatch(
        claim=text,
        reason="premature_promise",
        outcomes=items,
        rewritten=rewrite,
    )
    return rewrite


def replay_turn_events(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Replay a recorded turn: tool results plus the assistant claim.

    Each event is ``{"type": "tool", "name": ..., "result": ...}`` or
    ``{"type": "assistant", "content": ...}``. Returns the classified outcomes
    and the rewritten assistant reply.
    """
    messages: list[dict[str, Any]] = [{"role": "user", "content": "replay"}]
    claim = ""
    for event in events or []:
        kind = str(event.get("type") or "")
        if kind == "tool":
            messages.append(
                {
                    "role": "tool",
                    "name": str(event.get("name") or ""),
                    "content": str(event.get("result") or ""),
                }
            )
        elif kind == "assistant":
            claim = str(event.get("content") or "")
    outcomes = outcomes_from_messages(messages)
    rewritten = rewrite_assistant_reply(claim, messages)
    rewritten = rewrite_premature_promise(rewritten, outcomes)
    return {
        "outcomes": outcomes,
        "claim": claim,
        "rewritten": rewritten,
        "changed": rewritten != claim,
    }
