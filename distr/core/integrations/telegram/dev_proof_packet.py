"""Phase 4: Development Proof Packets for Telegram mobile review and 1-tap merge approval."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from distr.core.integrations.telegram.life_sniffers import MobileConfirmationStore, mobile_confirmation_store


@dataclass(frozen=True)
class ProofPacket:
    project_label: str
    thread_title: str
    summary_lines: tuple[str, ...] = field(default_factory=tuple)
    files_changed: int = 0
    insertions: int = 0
    deletions: int = 0
    tests_passed: int = 0
    tests_failed: int = 0
    screenshot_path: Optional[str] = None
    thread_id: str = ""


def format_proof_packet(
    packet: ProofPacket,
    *,
    confirmation_store: Optional[MobileConfirmationStore] = None,
) -> dict[str, Any]:
    """Render a clean, humanized 1-card Development Proof Packet with single-use inline controls."""
    store = confirmation_store if confirmation_store is not None else mobile_confirmation_store
    qa_badge = (
        f"PASS ({packet.tests_passed} passed)"
        if packet.tests_failed == 0 and packet.tests_passed > 0
        else (f"FAIL ({packet.tests_failed} failed, {packet.tests_passed} passed)" if packet.tests_failed > 0 else "Checks pending")
    )

    lines = [
        f"{packet.project_label} | {packet.thread_title}",
        f"Checks: {qa_badge} | Diff: {packet.files_changed} file(s) (+{packet.insertions} / -{packet.deletions})",
    ]
    for s in packet.summary_lines[:4]:
        clean = str(s or "").strip()
        if clean:
            lines.append(f"- {clean}")

    tok_merge, _ = store.propose(
        f"Approve & Merge ({packet.project_label})",
        {"action": "approve_merge", "project": packet.project_label, "thread_id": packet.thread_id},
    )
    tok_tweak, _ = store.propose(
        f"Request Tweak ({packet.project_label})",
        {"action": "request_tweak", "project": packet.project_label, "thread_id": packet.thread_id},
    )

    reply_markup = {
        "inline_keyboard": [
            [
                {"text": "Approve / Merge", "callback_data": f"mobconfirm:ok:{tok_merge}"},
                {"text": "Ask to Tweak", "callback_data": f"mobconfirm:ok:{tok_tweak}"},
            ],
            [
                {"text": "Peek Screen", "callback_data": "flight:peek"},
            ],
        ]
    }
    return {
        "text": "\n".join(lines),
        "screenshot_path": packet.screenshot_path,
        "reply_markup": reply_markup,
        "tokens": {"merge": tok_merge, "tweak": tok_tweak},
    }


__all__ = ["ProofPacket", "format_proof_packet"]
