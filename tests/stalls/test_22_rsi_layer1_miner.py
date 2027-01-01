"""Layer 1 RSI tests: Automatic Friction-to-Eval Miner.

Verifies:
- Tool friction mining from launcher.log (unknown_action_loop, blind_repeat_lookup,
  slow_serial_tool, tool_burst_bloat), including call_domain_tool unwrapping.
- Workflow stall & missing-handoff mining from SQLite (?mode=ro).
- Strict PII/secret redaction and protected-zone / EXCLUDE_PATTERNS filtering.
- CLI contract for scripts/rsi_mine.py (--json, --dry-run, exit codes 0/1/2).
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "scripts" / "rsi_mine.py"


def _write_email_burst_log(path: Path) -> None:
    lines = [
        '2027-01-01 15:12:33,857 - distr.agent.activity - INFO - [agent_tool] chat_id=2565 tool=google_workspace status=failed instruction=Executed google_workspace arguments={"action": "search_emails", "params": {"query": "Alpha"}} result=Error: Unknown action \'search_emails\'. Available actions: check_inbox, find_and_read_email',
        '2027-01-01 15:12:38,245 - distr.agent.activity - INFO - [agent_tool] chat_id=2565 tool=google_workspace status=completed instruction=Executed google_workspace arguments={"action": "find_and_read_email", "params": {"query": "Alpha"}} result=Matched 20 email(s); reading the most recent match. Message ID: msg001 Thread ID: thr001 From: Alice Secret <alice@example.com> api_key=sk-secret1234567890abcdef',
        '2027-01-01 15:12:52,269 - distr.agent.activity - INFO - [agent_tool] chat_id=2565 tool=google_workspace status=completed instruction=Executed google_workspace arguments={"action": "find_and_read_email", "params": {"query": "Beta"}} result=Matched 20 email(s); reading the most recent match. Message ID: msg001 Thread ID: thr001 From: Alice Secret <alice@example.com>',
        '2027-01-01 15:13:05,792 - distr.agent.activity - INFO - [agent_tool] chat_id=2565 tool=google_workspace status=completed instruction=Executed google_workspace arguments={"action": "find_and_read_email", "params": {"query": "Gamma"}} result=Matched 20 email(s); reading the most recent match. Message ID: msg001 Thread ID: thr001 From: Alice Secret <alice@example.com>',
        '2027-01-01 15:13:18,144 - distr.agent.activity - INFO - [agent_tool] chat_id=2565 tool=google_workspace status=completed instruction=Executed google_workspace arguments={"action": "find_and_read_email", "params": {"query": "Delta"}} result=Matched 4 email(s); reading the most recent match. Message ID: msg002 Thread ID: thr002 From: Bob <bob@example.com>',
        '2027-01-01 15:29:36,541 - distr.agent.activity - INFO - [agent_tool] chat_id=2565 tool=google_workspace status=completed instruction=Executed google_workspace arguments={"action": "check_inbox", "params": {"max_results": 20}} result=Found 4 email(s): From: Alice <alice@example.com>',
        '2027-01-01 15:29:37,162 - distr.agent.activity - INFO - [agent_tool] chat_id=2565 tool=tensology_workspace status=completed instruction=Executed tensology_workspace arguments={"action": "list_mail", "params": {"limit": 10}} result={"emails": [], "total": 0}',
        '2027-01-01 15:29:45,921 - distr.agent.activity - INFO - [agent_tool] chat_id=2565 tool=google_workspace status=failed instruction=Executed google_workspace arguments={"action": "search_emails", "params": {"query": "Beta"}} result=Error: Unknown action \'search_emails\'. Available actions: check_inbox, find_and_read_email',
        '2027-01-01 15:29:59,531 - distr.agent.activity - INFO - [agent_tool] chat_id=2565 tool=google_workspace status=completed instruction=Executed google_workspace arguments={"action": "check_inbox", "params": {"max_results": 30}} result=Found 29 email(s): From: Alice <alice@example.com>',
        '2027-01-01 15:30:21,682 - distr.agent.activity - INFO - [agent_tool] chat_id=2565 tool=google_workspace status=completed instruction=Executed google_workspace arguments={"action": "check_inbox", "params": {"max_results": 30}} result=Found 29 email(s): From: Alice <alice@example.com>',
        '2027-01-01 15:31:02,870 - distr.agent.activity - INFO - [agent_tool] chat_id=2565 tool=google_workspace status=failed instruction=Executed google_workspace arguments={"action": "search_emails", "params": {"query": "Gamma"}} result=Error: Unknown action \'search_emails\'. Available actions: check_inbox, find_and_read_email',
        '2027-01-01 15:31:03,832 - distr.agent.activity - INFO - [agent_tool] chat_id=2565 tool=tensology_workspace status=completed instruction=Executed tensology_workspace arguments={"action": "list_mail", "params": {"limit": 30}} result={"emails": [], "total": 0}',
        '2027-01-01 15:31:29,173 - distr.agent.activity - INFO - [agent_tool] chat_id=2565 tool=call_domain_tool status=completed instruction=Executed call_domain_tool arguments={"tool_name": "tensology_workspace", "arguments": {"action": "list_mail", "limit": 40}} result={"emails": [], "total": 0}',
        '2027-01-01 15:31:31,218 - distr.agent.activity - INFO - [agent_tool] chat_id=2565 tool=call_domain_tool status=completed instruction=Executed call_domain_tool arguments={"tool_name": "tensology_workspace", "arguments": {"action": "list_mail", "limit": 50}} result={"emails": [], "total": 0}',
        '2027-01-01 15:34:10,440 - distr.agent.activity - INFO - [agent_tool] chat_id=2565 tool=tensology_workspace status=completed instruction=Executed tensology_workspace arguments={"action": "list_mail", "params": {"limit": 20}} result={"emails": [], "total": 0}',
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _seed_workflow_db(db_path: Path, rows: list[tuple[int, int, str, dict]]) -> None:
    con = sqlite3.connect(str(db_path))
    try:
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS auto_workflow_runs (
                id INTEGER PRIMARY KEY,
                workflow_id INTEGER,
                started_at TEXT,
                completed_at TEXT,
                status TEXT,
                run_data TEXT,
                ticket_id INTEGER
            )
            """
        )
        for run_id, ticket_id, status, run_data in rows:
            con.execute(
                "INSERT INTO auto_workflow_runs (id, workflow_id, started_at, completed_at, status, run_data, ticket_id) VALUES (?, 1, '2027-01-01T10:00:00', '2027-01-01T10:05:00', ?, ?, ?)",
                (run_id, status, json.dumps(run_data), ticket_id),
            )
        con.commit()
    finally:
        con.close()


def test_mine_email_lookup_burst_produces_ranked_benchmark_and_redacts_pii(tmp_path: Path) -> None:
    from distr.core.rsi.miner import mine_tool_friction_from_log

    log_path = tmp_path / "launcher.log"
    _write_email_burst_log(log_path)

    clusters = mine_tool_friction_from_log(log_path)
    assert clusters, "Expected friction clusters from synthetic email burst"

    classes = {c["failure_class"] for c in clusters}
    assert "unknown_action_loop" in classes
    assert "blind_repeat_lookup" in classes
    assert "slow_serial_tool" in classes
    assert "tool_burst_bloat" in classes

    # Ranked by descending impact_score
    scores = [c["impact_score"] for c in clusters]
    assert scores == sorted(scores, reverse=True)

    required_keys = {
        "id",
        "family",
        "failure_class",
        "tool_or_module",
        "observed_calls",
        "observed_seconds",
        "target_calls",
        "target_seconds",
        "repro_trace_summary",
        "suggested_surface",
        "impact_score",
    }
    for c in clusters:
        assert required_keys.issubset(c.keys())

    # Unknown action loop should pinpoint google_workspace.search_emails with 3 calls
    unknown = next(c for c in clusters if c["failure_class"] == "unknown_action_loop")
    assert unknown["observed_calls"] == 3
    assert "google_workspace" in unknown["tool_or_module"]

    # Blind repeat lookup should catch both find_and_read_email and tensology_workspace.list_mail (including call_domain_tool)
    blind_tools = {c["tool_or_module"] for c in clusters if c["failure_class"] == "blind_repeat_lookup"}
    assert "google_workspace.find_and_read_email" in blind_tools
    assert "tensology_workspace.list_mail" in blind_tools
    list_mail_cluster = next(
        c for c in clusters if c["failure_class"] == "blind_repeat_lookup" and c["tool_or_module"] == "tensology_workspace.list_mail"
    )
    assert list_mail_cluster["observed_calls"] == 5

    # Zero PII or secret leakage anywhere in serialized clusters
    serialized = json.dumps(clusters)
    assert "alice@example.com" not in serialized
    assert "bob@example.com" not in serialized
    assert "sk-secret1234567890abcdef" not in serialized


def test_mine_workflow_friction_from_db_clusters_stalls_and_handoffs(tmp_path: Path) -> None:
    from distr.core.rsi.miner import mine_workflow_friction_from_db

    db_path = tmp_path / "settings.db"
    _seed_workflow_db(
        db_path,
        [
            (
                101,
                601,
                "failed",
                {
                    "autonomous_stall_recovery": {
                        "audit": [
                            {"stall_type": "repeated_tool_call_loop", "action": "steer", "step_name": "implement"},
                            {"stall_type": "repeated_tool_call_loop", "action": "escalate", "step_name": "implement"},
                        ]
                    },
                    "missing_field_repair_counts": {"qa_review": 2},
                },
            ),
            (
                102,
                602,
                "completed",
                {
                    "autonomous_stall_recovery": {
                        "audit": [
                            {"stall_type": "no_output_timeout", "action": "steer", "step_name": "verify"},
                        ]
                    },
                    "missing_field_repair_counts": {"qa_review": 1},
                },
            ),
        ],
    )

    clusters = mine_workflow_friction_from_db(db_path)
    assert clusters
    classes = {c["failure_class"] for c in clusters}
    assert "workflow_stall_loop" in classes
    assert "missing_handoff_field" in classes

    stall = next(c for c in clusters if c["failure_class"] == "workflow_stall_loop" and "repeated_tool_call_loop" in c["id"])
    assert stall["observed_calls"] == 2

    handoff = next(c for c in clusters if c["failure_class"] == "missing_handoff_field")
    assert handoff["observed_calls"] == 3


def test_exclusion_filter_drops_p1_live_money_and_protected_zones(tmp_path: Path) -> None:
    from distr.core.rsi.miner import mine_friction_clusters

    log_path = tmp_path / "excluded.log"
    log_path.write_text(
        "\n".join(
            [
                '2027-01-01 15:00:01,000 - distr.agent.activity - INFO - [agent_tool] chat_id=1 tool=read_aloud status=failed instruction=Executed read_aloud arguments={"action": "speak"} result=Error: Unknown action \'speak\'',
                '2027-01-01 15:00:02,000 - distr.agent.activity - INFO - [agent_tool] chat_id=1 tool=read_aloud status=failed instruction=Executed read_aloud arguments={"action": "speak"} result=Error: Unknown action \'speak\'',
                '2027-01-01 15:00:03,000 - distr.agent.activity - INFO - [agent_tool] chat_id=2 tool=stripe_payments status=failed instruction=Executed stripe_payments arguments={"action": "charge"} result=Error: Unknown action \'charge\'',
                '2027-01-01 15:00:04,000 - distr.agent.activity - INFO - [agent_tool] chat_id=2 tool=stripe_payments status=failed instruction=Executed stripe_payments arguments={"action": "charge"} result=Error: Unknown action \'charge\'',
                '2027-01-01 15:00:05,000 - distr.agent.activity - INFO - [agent_tool] chat_id=3 tool=speech_inject status=failed instruction=POST /api/speech/inject arguments={"action": "inject"} result=Error: Unknown action \'inject\'',
                '2027-01-01 15:00:06,000 - distr.agent.activity - INFO - [agent_tool] chat_id=3 tool=speech_inject status=failed instruction=POST /api/speech/inject arguments={"action": "inject"} result=Error: Unknown action \'inject\'',
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    db_path = tmp_path / "excluded.db"
    _seed_workflow_db(
        db_path,
        [
            (
                201,
                539,
                "failed",
                {"autonomous_stall_recovery": {"audit": [{"stall_type": "no_output_timeout", "step_name": "ticket_539"}]}},
            ),
            (
                202,
                700,
                "failed",
                {
                    "project_name": "biddemo live-money",
                    "autonomous_stall_recovery": {"audit": [{"stall_type": "no_output_timeout", "step_name": "initiative_tts"}]},
                },
            ),
        ],
    )

    clusters = mine_friction_clusters(log_path=log_path, db_path=db_path)
    assert clusters == []


def test_cli_dry_run_mutates_nothing_and_json_contract(tmp_path: Path) -> None:
    log_path = tmp_path / "launcher.log"
    _write_email_burst_log(log_path)
    out_dir = tmp_path / "rsi_out"

    # Dry-run: exit 0, valid JSON, does not create out_dir
    res = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--log-path",
            str(log_path),
            "--no-db",
            "--out",
            str(out_dir),
            "--dry-run",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    payload = json.loads(res.stdout)
    assert payload["dry_run"] is True
    assert payload["clusters_count"] >= 4
    assert not out_dir.exists()

    # Non-dry-run: writes benchmark JSON files into out_dir
    res_write = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--log-path",
            str(log_path),
            "--no-db",
            "--out",
            str(out_dir),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_write.returncode == 0, res_write.stderr
    payload_write = json.loads(res_write.stdout)
    assert payload_write["dry_run"] is False
    assert len(payload_write["written_files"]) == payload_write["clusters_count"]
    for fp in payload_write["written_files"]:
        assert Path(fp).is_file()

    # Empty log -> exit code 1 (no friction found), valid JSON
    empty_log = tmp_path / "empty.log"
    empty_log.write_text("", encoding="utf-8")
    res_empty = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--log-path",
            str(empty_log),
            "--no-db",
            "--dry-run",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_empty.returncode == 1
    payload_empty = json.loads(res_empty.stdout)
    assert payload_empty["clusters_count"] == 0
