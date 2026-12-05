"""Tests for Phase 5 Proactive Value & Hygiene Monitor (site health, disk hygiene, policy & dedup)."""

from __future__ import annotations

import os
from pathlib import Path
import time
from types import SimpleNamespace
from unittest.mock import patch

from distr.core.agent.tools.system.machine_control import MachineControlTool
from distr.core.evals.readability import grade_response
from distr.core.initiative.value_monitor import (
    run_proactive_value_cycle,
    scan_disk_hygiene,
    scan_site_health,
)


def test_scan_site_health_ignores_healthy_and_flags_real_outages():
    responses = {
        "https://decisions.tensology.com": (200, ""),
        "https://protected.example.org": (403, "Forbidden"),
        "https://brightside.example.com": (503, "Service Unavailable"),
        "https://broken.internal.test": (None, "Connection timed out"),
    }
    findings = scan_site_health(list(responses), probe=lambda url: responses[url])
    assert len(findings) == 2
    hosts = {f.payload["host"] for f in findings}
    assert hosts == {"brightside.example.com", "broken.internal.test"}
    for f in findings:
        grade = grade_response(f.summary, surface="tts")
        assert grade.passed, f"Unreadable site alert: {grade.violations}"


def test_scan_disk_hygiene_is_readonly_and_detects_stale_installers(tmp_path: Path):
    downloads = tmp_path / "Downloads"
    downloads.mkdir()

    old_dmg = downloads / "Xcode_old.dmg"
    old_zip = downloads / "Docker_backup.zip"
    fresh_dmg = downloads / "NewApp.dmg"
    small_dmg = downloads / "Tiny.dmg"

    # Use small thresholds in the unit test so we don't write gigabytes to tmp_path
    old_dmg.write_bytes(b"x" * (6 * 1024 * 1024))
    old_zip.write_bytes(b"y" * (6 * 1024 * 1024))
    fresh_dmg.write_bytes(b"z" * (6 * 1024 * 1024))
    small_dmg.write_bytes(b"a" * 1024)

    now = time.time()
    old_mtime = now - 45 * 86400
    os.utime(old_dmg, (old_mtime, old_mtime))
    os.utime(old_zip, (old_mtime, old_mtime))
    os.utime(small_dmg, (old_mtime, old_mtime))

    healthy_disk = lambda _p: SimpleNamespace(total=500 * 1024**3, used=200 * 1024**3, free=300 * 1024**3)
    findings = scan_disk_hygiene(
        downloads_dir=downloads,
        min_file_mb=5.0,
        min_total_reclaim_mb=10.0,
        now=now,
        disk_usage_fn=healthy_disk,
    )
    assert len(findings) == 1
    f = findings[0]
    assert f.kind == "disk_hygiene"
    assert f.action_type == "file_change"
    assert f.requires_confirmation is True
    assert f.payload["item_count"] == 2
    # Confirm strictly read-only: nothing deleted
    assert old_dmg.exists() and old_zip.exists() and fresh_dmg.exists()
    grade = grade_response(f.summary, surface="tts")
    assert grade.passed, f"Unreadable disk alert: {grade.violations}"


def test_proactive_value_cycle_respects_observe_quiet_hours_dedup_and_interrupt_cap(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("DECISIONS_NOTICE_DEDUP_FILE", str(tmp_path / "dedup.json"))

    # 1. observe level stays completely quiet
    res_obs = run_proactive_value_cycle(
        {"initiative_level": "observe"},
        urls=["https://brightside.example.com"],
        probe=lambda _u: (503, "Service Unavailable"),
        downloads_dir=tmp_path,
        include_automation_scan=False,
        now_hour=14,
    )
    assert res_obs["skipped"] == "observe_level"
    assert res_obs["recorded"] == []

    # 2. quiet hours stays completely quiet
    res_quiet = run_proactive_value_cycle(
        {"initiative_level": "operate", "initiative_quiet_hours_start": 22, "initiative_quiet_hours_end": 7},
        urls=["https://brightside.example.com"],
        probe=lambda _u: (503, "Service Unavailable"),
        downloads_dir=tmp_path,
        include_automation_scan=False,
        now_hour=23,
    )
    assert res_quiet["skipped"] == "quiet_hours"
    assert res_quiet["recorded"] == []

    # 3. Active daytime cycle records suggestions, caps interrupts at 1, and dedups repeats
    recorded_rows: list[dict] = []
    low_disk = lambda _p: SimpleNamespace(total=500 * 1024**3, used=492 * 1024**3, free=8 * 1024**3)
    with (
        patch("distr.core.initiative.suggestion_store.muted_kinds", return_value=set()),
        patch(
            "distr.core.initiative.suggestion_store.add",
            side_effect=lambda **kw: (recorded_rows.append(kw), len(recorded_rows))[1],
        ),
    ):
        first = run_proactive_value_cycle(
            {
                "initiative_level": "operate",
                "initiative_ask_file_changes": True,
                "initiative_interrupt_threshold": 0.80,
            },
            urls=["https://brightside.example.com", "https://second-down.co.za"],
            probe=lambda _u: (503, "Service Unavailable"),
            downloads_dir=tmp_path,
            disk_usage_fn=low_disk,
            include_automation_scan=False,
            now_hour=14,
        )
        assert first["skipped"] == ""
        assert len(first["recorded"]) == 3
        assert len(first["interrupts"]) == 1  # Hard cap: never interrupt twice in one pass!

        # File change must be gated behind user approval / suggestion, never auto-executed
        disk_items = [r for r in first["recorded"] if r["kind"] == "disk_space"]
        assert disk_items and disk_items[0]["policy_decision"] in {"draft_and_ask", "suggest_only"}

        # Immediate second pass must be 100% deduplicated (zero spam!)
        second = run_proactive_value_cycle(
            {
                "initiative_level": "operate",
                "initiative_ask_file_changes": True,
                "initiative_interrupt_threshold": 0.80,
            },
            urls=["https://brightside.example.com", "https://second-down.co.za"],
            probe=lambda _u: (503, "Service Unavailable"),
            downloads_dir=tmp_path,
            disk_usage_fn=low_disk,
            include_automation_scan=False,
            now_hour=14,
        )
        assert second["recorded"] == []
        assert second["interrupts"] == []


def test_machine_control_disk_hygiene_action_is_readable():
    tool = MachineControlTool()
    with patch("distr.core.initiative.value_monitor.scan_disk_hygiene", return_value=[]):
        out = tool._run(action="disk_hygiene")
    assert "GB free" in out
    assert grade_response(out, surface="tts").passed
