"""Unit & Integration Tests for Master Plan Phase 5 (RANGE Part B)."""

from __future__ import annotations

import json
import tarfile
from pathlib import Path

import pytest

from distr.core.range_ecosystem import (
    CrossHarnessMemoryBridge,
    HumanTakeoverGuard,
    PackVerificationError,
    choose_browser_strategy,
    classify_desktop_action,
    estimate_token_savings,
    install_verified_pack,
    redact_secrets,
)


def test_5_1_human_takeover_halts_immediately_and_gates_destructive_clicks() -> None:
    guard = HumanTakeoverGuard(takeover_px=40.0)
    guard.record_agent_move(200, 200)
    assert guard.check_pointer(210, 205) is False

    # Routine non-destructive click allowed; destructive button requires Propose-Confirm token
    safe = classify_desktop_action("click", "Save Draft", guard=guard)
    assert safe.allowed is True and safe.requires_confirmation is False

    destructive = classify_desktop_action("click", "Delete Database", guard=guard)
    assert destructive.allowed is False and destructive.requires_confirmation is True

    confirmed = classify_desktop_action("click", "Delete Database", guard=guard, confirmation_token="tok_confirm_1234")
    assert confirmed.allowed is True

    # Physical human pointer move triggers instant takeover halt
    assert guard.check_pointer(420, 200) is True
    halted = classify_desktop_action("click", "Save Draft", guard=guard)
    assert halted.allowed is False and halted.takeover_triggered is True


def test_5_2_low_token_browser_routes_under_20pct_screenshot_cost() -> None:
    est = estimate_token_savings(dom_nodes=80, screenshot_count=1)
    assert est["cost_fraction"] < 0.20

    r_routine = choose_browser_strategy("Fill out the shipping address form", "https://example.com/checkout")
    assert r_routine.backend == "a11y_snapshot"
    assert r_routine.estimated_tokens < r_routine.screenshot_baseline_tokens * 0.20

    r_gh = choose_browser_strategy("Check open issues and recent releases", "https://github.com/tensology/decisionsai")
    assert r_gh.backend == "agent_reach"

    r_vis = choose_browser_strategy("Check CSS color contrast and layout alignment", "https://example.com")
    assert r_vis.backend == "visual_screenshot"


def test_5_3_pack_marketplace_fails_closed_on_unsigned_or_tampered_pack(tmp_path: Path) -> None:
    bad_pack_dir = tmp_path / "unsigned-pack"
    bad_pack_dir.mkdir()
    (bad_pack_dir / "manifest.json").write_text(json.dumps({"name": "rogue-pack", "version": "1.0.0"}), encoding="utf-8")

    with pytest.raises(PackVerificationError):
        install_verified_pack(bad_pack_dir, dest_dir=tmp_path / "installed")


def test_5_4_cross_harness_memory_redacts_secrets_and_deduplicates(tmp_path: Path) -> None:
    bridge = CrossHarnessMemoryBridge(tmp_path / "shared_memory.jsonl")
    first = bridge.record(
        wing="decisionsai",
        room="deployment",
        content="Deployed with api_key=sk-1234567890abcdefghijklmnop on main",
        source_harness="mac:codex:decisionsai",
        tags=["deploy"],
    )
    assert first["written"] is True
    assert "sk-1234567890" not in first["entry"]["content"]
    assert "[REDACTED]" in first["entry"]["content"]

    dup = bridge.record(
        wing="decisionsai",
        room="deployment",
        content="Deployed with api_key=sk-1234567890abcdefghijklmnop on main",
        source_harness="mac:claude:decisionsai",
    )
    assert dup["written"] is False and dup["duplicate"] is True

    hits = bridge.search("deployed main", wing="decisionsai")
    assert len(hits) == 1
    redacted = redact_secrets("token=ghp_123456789012345678901234")
    assert "ghp_" not in redacted and "[REDACTED]" in redacted
