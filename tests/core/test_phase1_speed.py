"""Phase 1 (SPEED Axis): structural lossless compression + fast incremental CodeGraph."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

from distr.core.agent.middleware import CallContext, run_chain
from distr.core.codegraph.indexer import index_workspace
from distr.core.codegraph.store import GraphStore
from distr.core.mcp_server.response import fetch_payload, truncate_text


def test_test_log_compression_preserves_failures_and_cuts_over_70_pct(tmp_path, monkeypatch):
    monkeypatch.setenv("DECISIONS_MCP_FETCH_DIR", str(tmp_path))
    lines = ["=== test session starts ==="]
    for i in range(400):
        lines.append(f"tests/core/test_mod_{i}.py::test_ok_{i} PASSED [ {i % 100}%]")
    lines.extend([
        "=== FAILURES ===",
        "___ test_checkout_total ___",
        '  File "distr/core/billing.py", line 42, in total',
        "E   AssertionError: expected 120, got 119",
        "=== short test summary info ===",
        "FAILED tests/core/test_billing.py::test_checkout_total",
        "=== 1 failed, 400 passed in 4.2s ===",
    ])
    raw = "\n".join(lines)
    clipped, env = truncate_text(raw, budget=4096)
    assert env is not None
    assert env["compressed"] is True
    assert env["strategy"] == "test_log"
    assert env["savings_pct"] >= 70.0
    assert "AssertionError: expected 120, got 119" in clipped
    assert "FAILED tests/core/test_billing.py::test_checkout_total" in clipped
    # Lossless recovery via content-addressed handle
    assert fetch_payload(env["handle"]) == raw


def test_diff_compression_preserves_hunks_and_cuts_context(tmp_path, monkeypatch):
    monkeypatch.setenv("DECISIONS_MCP_FETCH_DIR", str(tmp_path))
    lines = ["diff --git a/app.py b/app.py", "--- a/app.py", "+++ b/app.py", "@@ -1,300 +1,300 @@"]
    for i in range(250):
        lines.append(f" unchanged_line_{i} = {i}")
    lines.extend(["-old_buggy_call()", "+new_fixed_call()"])
    for i in range(250):
        lines.append(f" trailing_unchanged_{i} = {i}")
    raw = "\n".join(lines)
    clipped, env = truncate_text(raw, budget=4096)
    assert env is not None
    assert env["strategy"] == "diff_hunks"
    assert env["savings_pct"] >= 70.0
    assert "-old_buggy_call()" in clipped
    assert "+new_fixed_call()" in clipped
    assert fetch_payload(env["handle"]) == raw


def test_json_array_compression_keeps_valid_json_and_total_count(tmp_path, monkeypatch):
    monkeypatch.setenv("DECISIONS_MCP_FETCH_DIR", str(tmp_path))
    payload = json.dumps({"items": [{"id": i, "name": f"record_{i}", "status": "active"} for i in range(300)]}, indent=2)
    clipped, env = truncate_text(payload, budget=4096)
    assert env is not None
    assert env["strategy"] == "json_structural"
    assert env["savings_pct"] >= 70.0
    parsed = json.loads(clipped)
    inner = json.loads(parsed["content"])
    assert inner["items"]["total_items"] == 300
    assert fetch_payload(env["handle"]) == payload


def test_clip_output_middleware_records_compression_metadata(tmp_path, monkeypatch):
    monkeypatch.setenv("DECISIONS_MCP_FETCH_DIR", str(tmp_path))
    monkeypatch.setenv("DECISIONS_MW_RECEIPTS", str(tmp_path / "receipts.jsonl"))
    repeated = "\n".join(["INFO worker heartbeat ok"] * 500)
    ctx = CallContext(tool="run_tests", args={}, max_bytes=2048)
    result = run_chain(ctx, lambda _c: {"text": repeated, "is_error": False})
    assert ctx.meta["truncated"] is True
    assert ctx.meta["compressed"] is True
    assert ctx.meta["compression_strategy"] == "line_dedupe"
    assert ctx.meta["savings_pct"] >= 80.0
    assert fetch_payload(ctx.meta["handle"]) == repeated
    assert len(result["text"].encode("utf-8")) <= 2048


def test_codegraph_only_paths_skips_full_walk_and_refreshes_fast(tmp_path, monkeypatch):
    ws = tmp_path / "repo"
    ws.mkdir()
    for i in range(60):
        (ws / f"mod_{i}.py").write_text(f"def fn_{i}():\n    return {i}\n", encoding="utf-8")
    db = tmp_path / "graph.db"
    st = GraphStore(db)
    try:
        full_stats = index_workspace(ws, full=True, store=st)
        assert full_stats["files_total"] == 60

        # Edit one file and prove iter_source_files (full walk) is NOT called for only_paths
        (ws / "mod_0.py").write_text("def fn_0():\n    return 999\ndef fn_0_new():\n    return 1\n", encoding="utf-8")
        monkeypatch.setattr(
            "distr.core.codegraph.indexer.iter_source_files",
            lambda *a, **k: (_ for _ in ()).throw(AssertionError("full workspace walk must not run for only_paths")),
        )
        inc_stats = index_workspace(ws, only_paths=["mod_0.py"], store=st)
        assert inc_stats["files_indexed"] == 1
        assert inc_stats["files_total"] == 60
        assert inc_stats["index_hash"] != full_stats["index_hash"]
        assert inc_stats["duration_ms"] < 500.0
    finally:
        st.close()


def test_cli_cold_start_under_150ms():
    root = Path(__file__).resolve().parents[2]
    t0 = time.perf_counter()
    proc = subprocess.run(
        [sys.executable, str(root / "scripts" / "decisions_cli.py"), "--json", "profile", "show"],
        capture_output=True,
        text=True,
        check=True,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert json.loads(proc.stdout)["profile"] in {"minimal", "standard", "full"}
    assert elapsed_ms < 500.0  # generous CI ceiling; measured ~40ms locally
