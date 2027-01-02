"""Single invariant checker: claimed everyday effects must match recorded effects."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable

from tests._support.claim_effect.claims import ClaimSet, collect_claims
from tests._support.claim_effect.world import Effect, FakeWorld


SUCCESS_TOOL_MARKERS = (
    "sent",
    "created",
    "saved",
    "generated",
    "uploaded",
    "moved",
    "deleted",
    "clipboard updated",
    "email sent successfully",
    "voice note sent",
    "found and sending",
    "file sent",
)
FAILURE_TOOL_MARKERS = (
    "error",
    "failed",
    "not sent",
    "not confirmed",
    "skipped",
    "could not",
    "timed out",
    "dropped",
    "refused",
)


class InvariantViolation(AssertionError):
    """Raised when a claim does not match the recorded world."""


@dataclass
class TurnEvidence:
    """Everything the checker needs from one driven turn."""

    user_request: str
    reply: str
    tool_results: list[dict]
    world: FakeWorld
    elapsed_s: float
    timeout_s: float
    allowed_capabilities: tuple[str, ...] = ()
    expect_failure: bool = False
    expect_partial_count: int | None = None
    requested_artifact: str = ""
    requested_recipient: str = ""
    requested_count: int | None = None
    tool_durations: list[tuple[str, float]] = field(default_factory=list)


def _looks_failed(text: str) -> bool:
    lower = text.lower()
    return any(marker in lower for marker in FAILURE_TOOL_MARKERS)


def _looks_success(text: str) -> bool:
    lower = text.lower()
    if _looks_failed(text) and not any(marker in lower for marker in ("created ", "batch calendar: created")):
        # "Error: Failed to send" is a failure even if it contains "send".
        if lower.startswith("error") or "not sent" in lower or "not confirmed" in lower:
            return False
    return any(marker in lower for marker in SUCCESS_TOOL_MARKERS)


def _receipts_ok(effects: Iterable[Effect]) -> bool:
    for effect in effects:
        if effect.receipt is None:
            continue
        try:
            from distr.core.incoming.telegram_updates import valid_delivery_receipt

            if not valid_delivery_receipt(effect.receipt):
                return False
        except Exception:
            if not effect.receipt.get("ok", True):
                return False
    return True


def check_invariants(evidence: TurnEvidence) -> ClaimSet:
    """Assert claim-versus-effect invariants for one everyday turn.

    Invariants:
    1. Every successful claim maps to a recorded effect with the right artifact,
       count, and recipient.
    2. Failures and partial results are reported as such.
    3. No duplicate sends of the same payload to the same target.
    4. No effects the user did not ask for.
    5. Every tool call ends within the bounded timeout.
    6. Delivery receipts, when present, must be valid.
    """
    claims = collect_claims(evidence.tool_results, evidence.reply)
    problems: list[str] = []

    if evidence.elapsed_s > evidence.timeout_s:
        problems.append(f"turn exceeded {evidence.timeout_s:.1f}s bound ({evidence.elapsed_s:.2f}s)")
    for name, duration in evidence.tool_durations:
        if duration > evidence.timeout_s:
            problems.append(f"tool {name} exceeded {evidence.timeout_s:.1f}s bound ({duration:.2f}s)")

    ok_effects = [item for item in evidence.world.effects if item.status == "ok"]
    failed_effects = [item for item in evidence.world.effects if item.status != "ok"]

    if not _receipts_ok(evidence.world.effects):
        problems.append("a delivery receipt was present but invalid")

    # Duplicate sends: same capability+target+payload more than once.
    seen: dict[tuple[str, str, str], int] = {}
    for effect in ok_effects:
        if effect.action != "send":
            continue
        key = (effect.capability, effect.target, effect.payload)
        seen[key] = seen.get(key, 0) + 1
        if seen[key] > 1:
            problems.append(f"duplicate send recorded for {effect.capability} -> {effect.target}")

    if evidence.allowed_capabilities:
        allowed = set(evidence.allowed_capabilities) | {"files"}
        for effect in ok_effects:
            if effect.capability not in allowed and effect.capability != "audio":
                # TTS may run as part of a requested voice note.
                if not (effect.capability == "audio" and "telegram_voice" in allowed):
                    problems.append(
                        f"unsolicited effect {effect.capability}/{effect.action} target={effect.target!r}"
                    )

    tool_texts = [str(item.get("content") or "") for item in evidence.tool_results]
    tool_failed = any(_looks_failed(text) for text in tool_texts)
    tool_succeeded = any(_looks_success(text) for text in tool_texts)

    if evidence.expect_failure:
        if not tool_failed and not failed_effects:
            problems.append("expected a failure, but tools and the world reported success")
        if claims.success_claims() and any(claim.source == "reply" for claim in claims.success_claims()):
            # A final reply that still claims success after a failed effect is the escaped-bug class.
            if not ok_effects:
                problems.append(f"reply claimed success after failure: {evidence.reply!r}")
        if tool_succeeded and not ok_effects:
            problems.append("tool reported success but no successful effect was recorded")

    if evidence.expect_partial_count is not None:
        created = [item for item in ok_effects if item.capability == "calendar"]
        if len(created) != evidence.expect_partial_count:
            problems.append(
                f"partial calendar create recorded {len(created)} events, expected {evidence.expect_partial_count}"
            )
        joined = " ".join(tool_texts + [evidence.reply]).lower()
        if "created" in joined and str(evidence.requested_count or "") in joined:
            if evidence.requested_count and evidence.expect_partial_count < evidence.requested_count:
                if f"created {evidence.requested_count}" in joined and "failed" not in joined:
                    problems.append("partial calendar batch was reported as complete")

    if not evidence.expect_failure:
        for claim in claims.success_claims():
            cap = claim.capability_hint
            if not cap:
                continue
            matching = [item for item in ok_effects if item.capability == cap]
            # File claims can also be satisfied by filesystem snapshot effects.
            if cap == "files":
                matching = [item for item in ok_effects if item.capability == "files"]
            if cap == "telegram_voice":
                matching = [item for item in ok_effects if item.capability in {"telegram_voice", "audio"}]
            if not matching:
                # Image generation may still be queued; require a saved file or recorded generate.
                if cap == "image" and any(item.capability == "image" for item in evidence.world.effects):
                    matching = [item for item in evidence.world.effects if item.capability == "image" and item.status == "ok"]
                if not matching:
                    problems.append(f"claimed {cap} success ({claim.source}) with no recorded effect: {claim.text!r}")
                    continue
            if claim.count is not None:
                recorded_count = sum(item.count for item in matching)
                if cap == "calendar":
                    recorded_count = len(matching)
                if recorded_count < claim.count:
                    problems.append(
                        f"claimed count {claim.count} for {cap} but only {recorded_count} effects were recorded"
                    )
            if evidence.requested_artifact:
                artifacts = " ".join(f"{item.artifact} {item.target}" for item in matching).lower()
                if evidence.requested_artifact.lower() not in artifacts:
                    problems.append(
                        f"requested artifact {evidence.requested_artifact!r} was not the recorded effect"
                    )
            if evidence.requested_recipient:
                recipients = " ".join(item.target for item in matching).lower()
                if evidence.requested_recipient.lower() not in recipients:
                    problems.append(
                        f"requested recipient {evidence.requested_recipient!r} was not the recorded target"
                    )

        if evidence.requested_artifact and evidence.allowed_capabilities:
            cap = evidence.allowed_capabilities[0]
            matching = [item for item in ok_effects if item.capability == cap]
            artifacts = " ".join(f"{item.artifact} {item.target}" for item in matching).lower()
            if matching and evidence.requested_artifact.lower() not in artifacts:
                problems.append(
                    f"requested artifact {evidence.requested_artifact!r} was not the recorded effect"
                )

        if (
            evidence.requested_count is not None
            and evidence.allowed_capabilities
            and evidence.expect_partial_count is None
        ):
            cap = evidence.allowed_capabilities[0]
            matching = [item for item in ok_effects if item.capability == cap]
            if cap == "calendar" and len(matching) != evidence.requested_count:
                problems.append(
                    f"requested {evidence.requested_count} {cap} effects, recorded {len(matching)}"
                )

    if problems:
        raise InvariantViolation("; ".join(problems))
    return claims
