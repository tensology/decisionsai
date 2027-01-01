"""Operational Activation tests: 06:00 selfimprove RSI hook + S1 target file mapping."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_resolve_target_files_maps_s1_conversational_benchmarks() -> None:
    from distr.core.rsi.loop import resolve_target_files_for_benchmark

    for tool, expected in [
        ("tool_routing.detect_request_type", "distr/core/agent/services/llm/tool_routing.py"),
        ("openai_compat.tool_loop", "distr/core/agent/services/llm/openai_compat.py"),
        ("agent.conversation_continuity", "distr/core/agent/anaphora.py"),
    ]:
        files = resolve_target_files_for_benchmark({"tool_or_module": tool}, REPO_ROOT)
        assert expected in files


def test_selfimprove_cli_rsi_scheduled_subcommand_contract() -> None:
    res = subprocess.run(
        [
            sys.executable,
            "-m",
            "distr.core.mempalace.selfimprove",
            "rsi",
            "--scheduled",
            "--dry-run",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    if res.stdout.strip():
        data = json.loads(res.stdout)
        assert data.get("schema") == "decisionsai-rsi-scheduled-v1"
