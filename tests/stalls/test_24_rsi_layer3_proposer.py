"""Layer 3 RSI tests: Isolated Worktree Self-Mutation Engine + Benchmark #1 proof.

Verifies:
- Protected-path guardrail rejects voice/TTS, /api/speech/inject, initiative,
  #539, and P1/live-money paths.
- Detached worktree isolation never creates a git branch, never mutates main,
  captures unified diff, evaluates Layer 2 scorecard, and cleans up the worktree.
- RSI Benchmark #1 live proof:
  1) google_workspace search_emails & list_calendar_events aliases eliminate Unknown action loops.
  2) find_and_read_email returns the full top match PLUS an index of remaining matches/threads.
  3) check_inbox fetches message details concurrently while preserving Gmail order.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "scripts" / "rsi_propose.py"


def _init_mini_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "distr").mkdir()
    (repo / "distr" / "demo.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "policies").mkdir()
    (repo / "policies" / "code_ratchet_baseline.json").write_text(
        json.dumps({"max_new_file_lines": 50, "total_python_lines": 1, "ceilings": {}}),
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "rsi@example.com"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "RSI Test"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)


def test_protected_path_guardrail_blocks_forbidden_surfaces() -> None:
    from distr.core.rsi.proposer import is_protected_path

    assert is_protected_path("distr/core/agent/services/tts/engine.py") is True
    assert is_protected_path("distr/gui/oracle/voice_state_mixin.py") is True
    assert is_protected_path("distr/gui/web/routes/speech_inject.py") is True
    assert is_protected_path("distr/core/initiative/runner.py") is True
    assert is_protected_path("distr/core/payments/stripe_client.py") is True
    assert is_protected_path("db/settings.db") is True
    assert is_protected_path("distr/core/agent/tools/integrations/google_workspace_tool.py") is False


def test_isolated_worktree_proposal_never_mutates_main_or_creates_branch(tmp_path: Path) -> None:
    from distr.core.rsi.proposer import run_rsi_proposal

    repo = tmp_path / "mini_repo"
    _init_mini_git_repo(repo)
    out_dir = tmp_path / "proposals"

    benchmark = {
        "id": "rsi_unknown_action_loop_google_workspace_search_emails",
        "family": "tool_contract",
        "failure_class": "unknown_action_loop",
        "tool_or_module": "google_workspace.search_emails",
        "observed_calls": 3,
        "observed_seconds": 30.0,
        "target_calls": 1,
        "target_seconds": 2.0,
        "impact_score": 360.0,
    }

    def _mutate(wt: Path) -> None:
        (wt / "distr" / "demo.py").write_text("VALUE = 2\n", encoding="utf-8")

    proposal = run_rsi_proposal(
        benchmark=benchmark,
        mutate_fn=_mutate,
        repo_root=repo,
        out_dir=out_dir,
        skip_tests=True,
        dry_run=True,
    )

    assert proposal["status"] == "evaluated"
    assert "distr/demo.py" in proposal["changed_files"]
    assert "+VALUE = 2" in proposal["diff"]
    assert proposal["candidate_scorecard"]["ratchet_ok"] is True

    # Main repo untouched, no extra branches created, worktree cleaned up
    assert (repo / "distr" / "demo.py").read_text(encoding="utf-8") == "VALUE = 1\n"
    branches = subprocess.run(
        ["git", "branch", "--list"], cwd=str(repo), capture_output=True, text=True, check=True
    ).stdout.strip().splitlines()
    assert len(branches) == 1
    wt_list = subprocess.run(
        ["git", "worktree", "list", "--porcelain"], cwd=str(repo), capture_output=True, text=True, check=True
    ).stdout
    assert wt_list.count("worktree ") == 1
    assert not out_dir.exists()


def test_proposer_rejects_mutation_touching_protected_path(tmp_path: Path) -> None:
    from distr.core.rsi.proposer import run_rsi_proposal

    repo = tmp_path / "mini_repo"
    _init_mini_git_repo(repo)

    def _bad_mutate(wt: Path) -> None:
        tts_dir = wt / "distr" / "tts"
        tts_dir.mkdir(parents=True, exist_ok=True)
        (tts_dir / "voice.py").write_text("BROKEN = True\n", encoding="utf-8")

    proposal = run_rsi_proposal(
        benchmark={"id": "rsi_test", "observed_calls": 3, "observed_seconds": 10.0},
        mutate_fn=_bad_mutate,
        repo_root=repo,
        skip_tests=True,
        dry_run=True,
    )
    assert proposal["status"] == "rejected_protected_path"
    assert proposal["diff"] == ""
    assert any("tts/voice.py" in p for p in proposal["blocked_paths"])


def test_benchmark_1_google_workspace_aliases_and_match_index() -> None:
    from distr.core.agent.tools.integrations.google_workspace_tool import GoogleWorkspaceTool

    tool = GoogleWorkspaceTool()
    mock_conn = MagicMock()
    mock_conn.last_error = None
    sample_msgs = [
        {
            "id": f"msg_{i}",
            "threadId": f"thr_{i // 2}",
            "from": f"Sender {i} <sender{i}@example.com>",
            "to": "Paul <paul@example.com>",
            "subject": f"Subject {i}",
            "date": f"2027-01-0{i + 1}",
            "snippet": f"Snippet {i}",
            "body": f"Body of message {i}",
            "labels": ["INBOX"],
            "attachments": [],
        }
        for i in range(4)
    ]
    mock_conn.is_connected.return_value = True
    mock_conn.check_inbox.return_value = sample_msgs
    mock_conn.get_calendar_events.return_value = []
    object.__setattr__(tool, "_ensure_initialized", lambda: None)
    object.__setattr__(tool, "connector", mock_conn)

    # 1. search_emails alias must NOT fail with Unknown action
    res_search = tool._run(action="search_emails", params={"query": "Jevon", "max_results": 10})
    assert "Unknown action" not in res_search
    assert "Found 4 email(s):" in res_search

    # 2. list_calendar_events alias must NOT fail with Unknown action
    res_cal = tool._run(action="list_calendar_events", params={})
    assert "Unknown action" not in res_cal

    # 3. find_and_read_email must return top match body AND index remaining matches/threads
    res_find = tool._run(action="find_and_read_email", params={"query": "Jevon", "max_results": 10})
    assert "Body of message 0" in res_find
    assert "msg_1" in res_find
    assert "msg_2" in res_find
    assert "msg_3" in res_find
    assert "thr_1" in res_find


def test_benchmark_1_check_inbox_fetches_messages_concurrently_in_order() -> None:
    from distr.core.agent.services.integrations.google_workspace import GoogleWorkspaceConnector

    conn = GoogleWorkspaceConnector.__new__(GoogleWorkspaceConnector)
    conn._ensure_valid_token = lambda: True
    conn._make_request = lambda method, url, **kw: {
        "messages": [{"id": f"m{i}"} for i in range(6)]
    }

    def _slow_get(mid: str) -> dict:
        time.sleep(0.08)
        return {"id": mid, "subject": f"Sub {mid}"}

    conn.get_email = _slow_get

    t0 = time.monotonic()
    msgs = conn.check_inbox(max_results=6, query="Jevon")
    elapsed = time.monotonic() - t0

    # Serial would take >= 0.48s; concurrent should finish well under 0.30s and preserve order
    assert [m["id"] for m in msgs] == [f"m{i}" for i in range(6)]
    assert elapsed < 0.30, f"check_inbox appeared serial: {elapsed:.3f}s for 6x 80ms fetches"


def test_cli_propose_dry_run_json_contract(tmp_path: Path) -> None:
    repo = tmp_path / "mini_repo"
    _init_mini_git_repo(repo)
    bench_file = tmp_path / "bench.json"
    bench_file.write_text(
        json.dumps({"id": "rsi_demo", "observed_calls": 5, "observed_seconds": 50.0}),
        encoding="utf-8",
    )
    patch_file = tmp_path / "fix.patch"
    patch_file.write_text(
        "diff --git a/distr/demo.py b/distr/demo.py\n"
        "--- a/distr/demo.py\n"
        "+++ b/distr/demo.py\n"
        "@@ -1 +1 @@\n"
        "-VALUE = 1\n"
        "+VALUE = 42\n",
        encoding="utf-8",
    )

    res = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--repo-root",
            str(repo),
            "--benchmark",
            str(bench_file),
            "--patch",
            str(patch_file),
            "--skip-tests",
            "--dry-run",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    payload = json.loads(res.stdout)
    assert payload["ok"] is True
    assert payload["dry_run"] is True
    assert payload["proposal"]["status"] == "evaluated"
    assert "+VALUE = 42" in payload["proposal"]["diff"]
