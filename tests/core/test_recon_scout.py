"""Bounded reconnaissance scout and Context Packet integration (Phase 4)."""

from __future__ import annotations

import subprocess
from pathlib import Path

from distr.core.workflow.recon_scout import (
    attach_recon_to_work_item,
    build_context_packet,
    summarize_context_packet,
)
from distr.core.workflow.work_item import compile_work_item


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "AGENTS.md").write_text("# agent guidance\n", encoding="utf-8")
    (root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (root / "src" / "report.py").write_text(
        "def build_report(rows):\n    return sum(rows)\n", encoding="utf-8",
    )
    (root / "src" / "api.py").write_text(
        "from report import build_report\n\ndef route(rows):\n    return build_report(rows)\n",
        encoding="utf-8",
    )
    (root / "tests" / "test_report.py").write_text(
        "from report import build_report\n\ndef test_total():\n    assert build_report([1, 2]) == 3\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(root), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "init"], check=True)
    return root


def test_scout_finds_files_symbols_callers_tests_and_commands(tmp_path):
    root = _repo(tmp_path)
    packet = build_context_packet(
        root,
        "Fix build_report total calculation",
        acceptance=["report total matches rows"],
        max_seconds=5.0,
    )
    assert packet["git_head"]
    assert packet["dirty_files"] == []
    assert "src/report.py" in packet["affected_files"]
    assert "build_report" in packet["symbols"]
    assert "src/api.py" in packet["callers"] or "src/api.py" in packet["affected_files"]
    assert "tests/test_report.py" in packet["tests"]
    assert "pytest -q" in packet["test_commands"]
    assert "AGENTS.md" in packet["conventions"]
    summary = summarize_context_packet(packet)
    assert "Context packet:" in summary and "src/report.py" in summary


def test_scout_is_read_only_and_reports_dirty_tree(tmp_path):
    root = _repo(tmp_path)
    (root / "src" / "report.py").write_text(
        "def build_report(rows):\n    return sum(rows) + 1\n", encoding="utf-8",
    )
    before = (root / "src" / "report.py").read_text(encoding="utf-8")
    packet = build_context_packet(root, "Fix build_report", max_seconds=5.0)
    assert "src/report.py" in packet["dirty_files"]
    assert (root / "src" / "report.py").read_text(encoding="utf-8") == before


def test_scout_handles_missing_root_git_and_budget(tmp_path):
    missing = build_context_packet(tmp_path / "nope", "Fix build_report")
    assert "project root not found" in missing["uncertainty"]

    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "app.py").write_text("def hello():\n    return 'hi'\n", encoding="utf-8")
    packet = build_context_packet(plain, "Change hello")
    assert "not a git repository or HEAD unavailable" in packet["uncertainty"]
    assert "app.py" in packet["affected_files"]

    root = _repo(tmp_path)
    truncated = build_context_packet(root, "Fix build_report", max_bytes=1, max_seconds=5.0)
    assert truncated["budget_usage"]["truncated"] is True
    assert "budget" in " ".join(truncated["uncertainty"]).lower()


def test_attach_recon_feeds_chunk_prompt_and_unblocks_surfaces_readiness(tmp_path, monkeypatch):
    from distr.core.workflow.readiness import evaluate_readiness

    monkeypatch.setenv("DECISIONS_TELEMETRY_DIR", str(tmp_path / "telemetry"))
    root = _repo(tmp_path)
    item = compile_work_item(
        goal="Fix build_report total",
        altitude="plan",
        depth="deep",
        acceptance=["report total matches rows"],
        non_goals=["redesign the report UI"],
        test_commands=["pytest -q tests/test_report.py"],
        open_questions=[],
        project_id=9,
    )
    assert item["affected_surfaces"] == []
    before = evaluate_readiness(item)
    assert before["action"] == "clarify" and "surfaces" in before["missing"]

    packet = build_context_packet(root, item["goal"], acceptance=item["acceptance"], max_seconds=5.0)
    attach_recon_to_work_item(item, packet)
    assert item["recon"]["digest"]
    assert item["chunks"][0]["context_packet_ref"] == packet["digest"]
    assert "Context packet:" in item["chunks"][0]["context_summary"]

    from distr.core.workflow.chunk_scheduler import chunk_prompt
    prompt = chunk_prompt(item, item["chunks"][0])
    assert "Non-goals:" in prompt and "Context packet:" in prompt

    after = evaluate_readiness(item, recon_available=True)
    assert after["action"] == "dispatch", after
    assert "surfaces" not in after["missing"]


def test_oracle_handoff_auto_enriches_missing_surfaces_with_recon(tmp_path, monkeypatch):
    from distr.core.workflow import oracle_thread_handoff as handoff
    from distr.core.workflow.development_threads import ensure_development_thread

    root = _repo(tmp_path)
    monkeypatch.setattr("distr.core.workflow.recon_scout.project_root_for_id", lambda _pid: root)
    monkeypatch.setattr("distr.core.chat_approvals.current_approval_surface", lambda: "desktop")
    monkeypatch.setattr("distr.core.workflow.development_control.is_duplicate_instruction", lambda *a, **k: False)
    enqueued = []
    monkeypatch.setattr(
        "distr.core.workflow.development_control.enqueue_command",
        lambda chat_id, message, **kwargs: enqueued.append((chat_id, message, kwargs)) or {
            "id": 31, "chat_id": chat_id, "modified_at": "rev-31", "status": "queued",
        },
    )
    monkeypatch.setattr("distr.core.workflow.queued_submissions.start_next_followup", lambda *a, **k: {"started": True, "turn_id": 9})
    monkeypatch.setattr(
        "distr.core.workflow.development_control.list_commands_for_id",
        lambda command_id: {"id": 31, "status": "delivered"},
    )
    tid = int(ensure_development_thread(title="Recon enrich", project_id=None, source_type="orchestrator"))
    result = handoff.send_instruction_to_thread(
        tid,
        "Rotate production API secrets and deploy credentials update\n"
        "- [ ] new secret active\n"
        "Do not change customer billing.\n"
        "Run `pytest -q`.",
    )
    assert result["started"] is True, result
    assert enqueued
    work_item = enqueued[0][2]["metadata"]["work_item"]
    assert work_item["recon"]["affected_files"]
    assert work_item["readiness"]["action"] == "dispatch"
