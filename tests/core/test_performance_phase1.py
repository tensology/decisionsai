"""Performance & Refactor Engine Phase 0/1: caches, incremental reads, event-driven UI."""

from __future__ import annotations

import importlib.util
from pathlib import Path


def test_settings_wrapper_cache_hits_invalidates_and_returns_copies(monkeypatch):
    spec = importlib.util.spec_from_file_location("perf_settings_real", Path("distr/core/settings.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    calls = []
    monkeypatch.setenv("DECISIONS_SETTINGS_CACHE", "1")
    monkeypatch.setenv("DECISIONS_SETTINGS_CACHE_TTL", "60")
    monkeypatch.setattr(
        "distr.core.utils.load_settings_from_db",
        lambda: calls.append(1) or {"work_contract_v2_enabled": True, "trust_kernel_mode": "off"},
    )
    monkeypatch.setattr("distr.core.utils.save_settings_to_db", lambda settings: None)
    module.invalidate_settings_wrapper_cache()
    first = module.load_settings_from_db()
    second = module.load_settings_from_db()
    assert len(calls) == 1
    assert first == second
    first["trust_kernel_mode"] = "enforce"
    third = module.load_settings_from_db()
    assert third["trust_kernel_mode"] == "off" and len(calls) == 1
    module.save_settings_to_db({"trust_kernel_mode": "shadow"})
    module.load_settings_from_db()
    assert len(calls) == 2
    stats = module.get_settings_wrapper_cache_stats()
    assert stats["hits"] >= 2 and stats["db_loads"] == 2


def test_policy_pack_cache_hits_and_save_invalidates(tmp_path, monkeypatch):
    from distr.core.trust import policy_packs

    monkeypatch.setenv("DECISIONS_TRUST_DIR", str(tmp_path / "trust"))
    policy_packs.invalidate_project_policy_cache()
    started = policy_packs.cache_stats()
    policy_packs.save_project_policy(9, {"allowed_write_paths": ["src"]})
    first = policy_packs.load_project_policy(9)
    second = policy_packs.load_project_policy(9)
    assert first["allowed_write_paths"] == second["allowed_write_paths"] == ["src"]
    after = policy_packs.cache_stats()
    assert after["loads"] - started["loads"] == 1
    assert after["hits"] - started["hits"] >= 1
    first["allowed_write_paths"].append("other")
    assert policy_packs.load_project_policy(9)["allowed_write_paths"] == ["src"]
    policy_packs.save_project_policy(9, {"allowed_write_paths": ["src/new.py"]})
    assert policy_packs.load_project_policy(9)["allowed_write_paths"] == ["src/new.py"]
    after_save = policy_packs.cache_stats()
    assert after_save["loads"] - started["loads"] == 2


def test_queue_metrics_incremental_load_and_snapshot_cache(tmp_path, monkeypatch):
    from distr.core.workflow import queue_metrics

    monkeypatch.setenv("DECISIONS_TELEMETRY_DIR", str(tmp_path / "telemetry"))
    for index in range(3):
        queue_metrics.record_event("chunk_completed", passed=True, chunk_id=f"c{index}", duration_seconds=1.0, tier="medium")
    first = queue_metrics.load_events()
    assert len(first) == 3
    stats_before = queue_metrics.cache_stats()
    again = queue_metrics.load_events()
    assert len(again) == 3
    stats_after = queue_metrics.cache_stats()
    assert stats_after["event_hits"] >= stats_before["event_hits"] + 1
    queue_metrics.record_event("chunk_completed", passed=False, chunk_id="c4", duration_seconds=2.0, tier="high")
    assert len(queue_metrics.load_events()) == 4

    snap = queue_metrics.snapshot()
    assert snap["chunks"]["total"] == 4
    snap_again = queue_metrics.snapshot()
    assert snap_again["chunks"]["total"] == 4
    stats = queue_metrics.cache_stats()
    assert stats["snapshot_builds"] >= 1 and stats["snapshot_hits"] >= 1
    builds = stats["snapshot_builds"]
    queue_metrics.record_event("chunk_completed", passed=True, chunk_id="c5", duration_seconds=1.0, tier="low")
    assert queue_metrics.snapshot()["chunks"]["total"] == 5
    assert queue_metrics.cache_stats()["snapshot_builds"] == builds + 1


def test_receipts_cache_and_chain_verify_cache_invalidate_on_append_and_tamper(tmp_path, monkeypatch):
    from distr.core.trust import receipts

    monkeypatch.setenv("DECISIONS_TRUST_DIR", str(tmp_path / "trust"))
    receipts.invalidate_receipt_caches()
    receipts.append_receipt("chunk_completed", {"ok": True}, work_item_id="wi-1")
    rows = receipts.load_receipts()
    rows_again = receipts.load_receipts()
    assert len(rows) == len(rows_again) == 1
    stats = receipts.cache_stats()
    assert stats["receipt_reads"] == 1 and stats["receipt_hits"] >= 1
    chain = receipts.verify_receipt_chain()
    chain_again = receipts.verify_receipt_chain()
    assert chain["ok"] is True and chain_again["ok"] is True
    stats = receipts.cache_stats()
    assert stats["verify_builds"] == 1 and stats["verify_hits"] >= 1

    receipts.append_receipt("work_item_completed", {"ok": True}, work_item_id="wi-1")
    assert len(receipts.load_receipts()) == 2
    assert receipts.cache_stats()["receipt_reads"] == 2
    assert receipts.verify_receipt_chain()["count"] == 2
    assert receipts.cache_stats()["verify_builds"] == 2

    path = receipts.ledger_path()
    lines = path.read_text(encoding="utf-8").splitlines()
    import json

    tampered = json.loads(lines[0])
    tampered["payload"]["ok"] = False
    lines[0] = json.dumps(tampered, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert receipts.verify_receipt_chain()["ok"] is False


def test_perf_span_records_only_when_enabled(tmp_path, monkeypatch):
    from distr.core import perf

    monkeypatch.setenv("DECISIONS_PERF_TRACE", "1")
    monkeypatch.setenv("DECISIONS_PERF_DIR", str(tmp_path / "perf"))
    with perf.span("unit.span", route="/x", count=2):
        pass
    spans = perf.load_spans()
    assert len(spans) == 1
    assert spans[0]["name"] == "unit.span" and spans[0]["route"] == "/x"
    assert spans[0]["duration_ms"] >= 0
    summary = perf.summarize_spans(spans)
    assert summary["spans"]["unit.span"]["count"] == 1


def test_frontend_uses_events_request_dedupe_and_no_fast_polling():
    sticky = Path("distr/gui/web/static/development/threads/sticky-info.js").read_text(encoding="utf-8")
    live = Path("distr/gui/web/static/development/threads/live.js").read_text(encoding="utf-8")
    http = Path("distr/gui/web/static/development/shell/http.js").read_text(encoding="utf-8")
    assert "decisionsai-thread-event" in sticky
    assert "visibilitychange" in sticky and "focus" in sticky
    assert "}, 2500);" not in sticky
    assert "scheduleLiveRefresh" in sticky
    assert "decisionsai-thread-event" in live and "CustomEvent" in live
    assert "inFlightGet" in http and "dedupe" in http
    budgets = Path("docs/performance-budgets.json")
    flows = Path("docs/performance-flow-inventory.md")
    assert budgets.is_file() and "telemetry_snapshot_cached_p95_ms" in budgets.read_text(encoding="utf-8")
    assert flows.is_file() and "Development chat message" in flows.read_text(encoding="utf-8")
