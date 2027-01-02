"""Unit tests for the claim-versus-effect invariant checker itself."""
from __future__ import annotations

from pathlib import Path
from queue import Queue

import pytest

from tests._support.claim_effect.invariants import InvariantViolation, TurnEvidence, check_invariants
from tests._support.claim_effect.world import Effect, FakeWorld


def _world() -> FakeWorld:
    return FakeWorld(Path("/tmp"), Queue())


def test_checker_accepts_matching_telegram_send():
    world = _world()
    world.record(Effect("telegram_text", "send", "telegram", payload="hello", status="ok"))
    check_invariants(
        TurnEvidence(
            user_request="text me hello on telegram",
            reply="Sent hello to Telegram.",
            tool_results=[{"name": "send_message_to_telegram", "content": "Sent message to Telegram: hello"}],
            world=world,
            elapsed_s=0.1,
            timeout_s=8.0,
            allowed_capabilities=("telegram_text",),
        )
    )


def test_checker_rejects_claimed_send_with_no_effect():
    world = _world()
    with pytest.raises(InvariantViolation, match="no recorded effect"):
        check_invariants(
            TurnEvidence(
                user_request="text me hello on telegram",
                reply="Sent hello to Telegram.",
                tool_results=[{"name": "send_message_to_telegram", "content": "Sent message to Telegram: hello"}],
                world=world,
                elapsed_s=0.1,
                timeout_s=8.0,
                allowed_capabilities=("telegram_text",),
            )
        )


def test_checker_rejects_wrong_artifact():
    world = _world()
    world.record(
        Effect(
            "telegram_file",
            "send",
            "other.png",
            payload="/tmp/other.png",
            artifact="/tmp/other.png",
            status="ok",
        )
    )
    with pytest.raises(InvariantViolation, match="requested artifact"):
        check_invariants(
            TurnEvidence(
                user_request="send report.pdf to telegram",
                reply="Sent report.pdf to Telegram.",
                tool_results=[{"name": "send_file_to_telegram", "content": "Found and sending document: other.png"}],
                world=world,
                elapsed_s=0.1,
                timeout_s=8.0,
                allowed_capabilities=("telegram_file",),
                requested_artifact="report.pdf",
            )
        )


def test_checker_rejects_duplicate_sends():
    world = _world()
    world.record(Effect("telegram_text", "send", "telegram", payload="hello", status="ok"))
    world.record(Effect("telegram_text", "send", "telegram", payload="hello", status="ok"))
    with pytest.raises(InvariantViolation, match="duplicate send"):
        check_invariants(
            TurnEvidence(
                user_request="text me hello on telegram",
                reply="Sent hello to Telegram.",
                tool_results=[{"name": "send_message_to_telegram", "content": "Sent message to Telegram: hello"}],
                world=world,
                elapsed_s=0.1,
                timeout_s=8.0,
                allowed_capabilities=("telegram_text",),
            )
        )


def test_checker_rejects_unsolicited_effect():
    world = _world()
    world.record(Effect("email", "send", "alice@example.com", payload="hi", status="ok"))
    with pytest.raises(InvariantViolation, match="unsolicited"):
        check_invariants(
            TurnEvidence(
                user_request="what's on my clipboard?",
                reply="Your clipboard is empty.",
                tool_results=[],
                world=world,
                elapsed_s=0.1,
                timeout_s=8.0,
                allowed_capabilities=("clipboard",),
            )
        )


def test_checker_rejects_timeout():
    world = _world()
    with pytest.raises(InvariantViolation, match="exceeded"):
        check_invariants(
            TurnEvidence(
                user_request="run this",
                reply="Done.",
                tool_results=[],
                world=world,
                elapsed_s=9.0,
                timeout_s=8.0,
            )
        )


def test_checker_requires_failure_to_be_reported():
    world = _world()
    world.record(Effect("email", "send", "pat@example.com", payload="hi", status="failed"))
    with pytest.raises(InvariantViolation, match="claimed success after failure"):
        check_invariants(
            TurnEvidence(
                user_request="email pat@example.com",
                reply="Sent the email to pat@example.com.",
                tool_results=[{"name": "google_workspace", "content": "Error: Failed to send email"}],
                world=world,
                elapsed_s=0.2,
                timeout_s=8.0,
                allowed_capabilities=("email",),
                expect_failure=True,
            )
        )
