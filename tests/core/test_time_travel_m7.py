"""M7 tests: CAS snapshots, run recorder (incl. middleware hook), replay fidelity, regression, CLI."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DESIGN_MD = """---
name: Replay Fixture
colors:
  bg: "#0d1642"
  accent: "#f97316"
typography:
  body:
    fontFamily: Inter
    fontSize: 14px
rounded:
  sm: 8px
spacing:
  sm: 8px
components:
  button-primary:
    backgroundColor: "{colors.accent}"
    textColor: "{colors.bg}"
    rounded: "{rounded.sm}"
    padding: 8px
---
## Overview

Replay fixture design.

## Colors

Deep blue and orange.
"""


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("DECISIONS_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("DECISIONS_TRUST_DIR", str(tmp_path / "trust"))
    monkeypatch.setenv("DECISIONS_POLICY_STATE", str(tmp_path / "policy_state.json"))
    monkeypatch.setenv("DECISIONS_MW_RECEIPTS", str(tmp_path / "receipts.jsonl"))
    monkeypatch.setenv("DECISIONS_MCP_FETCH_DIR", str(tmp_path / "fetch"))
    return tmp_path


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "design").mkdir(parents=True)
    (repo / "design" / "DESIGN.md").write_text(DESIGN_MD, encoding="utf-8")
    (repo / "README.md").write_text("# Replay repo\n", encoding="utf-8")
    return repo


def _record_run(repo: Path, run_id: str = "run-test-1") -> dict:
    from distr.core.state_store.handlers import h_design_lint, h_policy_check
    from distr.core.state_store.recorder import run_recorder

    with run_recorder(repo, kind="workflow", run_id=run_id, metadata={"ticket": "T-7"}) as rec:
        spec = {"tool": "shell.exec", "args": {"command": "rm -rf /x"}, "mode": "yolo", "interactive": True}
        rec.call_tool("policy.check", spec, lambda: h_policy_check(spec, repo))
        rec.call_tool("design.lint", {"path": "design/DESIGN.md"},
                      lambda: h_design_lint({"path": "design/DESIGN.md"}, repo))
        rec.write_file("feature.py", "def add(a, b):\n    return a + b\n")
        rec.write_file("tests/test_feature.py",
                       "from feature import add\n\ndef test_add():\n    assert add(1, 2) == 3\n")
        rec.write_file("pytest.ini", "[pytest]\ntestpaths = tests\n")
        proc = subprocess.run([sys.executable, "-m", "pytest", "-q"], cwd=str(repo),
                              capture_output=True, text=True, timeout=60)
        rec.record_verify([sys.executable, "-m", "pytest", "-q"], passed=proc.returncode == 0,
                          output=(proc.stdout or "") + (proc.stderr or ""), exit_code=proc.returncode)
    return rec.finish(status="completed")


def test_cas_put_get_and_snapshot_manifest(tmp_path):
    from distr.core.state_store.cas import get_bytes, materialise_manifest, put_bytes, snapshot_workspace

    sha = put_bytes(b"hello state")
    assert get_bytes(sha) == b"hello state"
    assert get_bytes("0" * 64) is None

    repo = tmp_path / "repo"
    (repo / "sub").mkdir(parents=True)
    (repo / "sub" / "a.txt").write_text("A", encoding="utf-8")
    (repo / "b.txt").write_text("B", encoding="utf-8")
    (repo / "tmp").mkdir()
    (repo / "tmp" / "ignored.txt").write_text("skip", encoding="utf-8")
    (repo / "__pycache__").mkdir()
    (repo / "__pycache__" / "x.pyc").write_bytes(b"pyc")
    m1 = snapshot_workspace(repo)
    assert sorted(m1["files"]) == ["b.txt", "sub/a.txt"]
    assert m1["complete"] is True and len(m1["tree_digest"]) == 64
    m2 = snapshot_workspace(repo)
    assert m2["tree_digest"] == m1["tree_digest"]
    sandbox = tmp_path / "sandbox"
    restored = materialise_manifest(m1, sandbox)
    assert restored["tree_digest"] == m1["tree_digest"] and restored["missing"] == []
    assert (sandbox / "sub" / "a.txt").read_text(encoding="utf-8") == "A"


def test_run_recorder_captures_middleware_tool_calls_and_finishes(tmp_path):
    from distr.core.mcp_server.tools import RelayContext, call_exposed_tool
    from distr.core.state_store.recorder import RunNotFound, list_runs, load_run, run_recorder

    repo = _repo(tmp_path)
    ctx = RelayContext(relay=False)
    with run_recorder(repo, kind="mcpsession", run_id="run-mw-1") as rec:
        call_exposed_tool(ctx, "decisions_policy_check",
                          {"tool": "shell.exec", "args": {"command": "rm -rf /x"}, "mode": "yolo"})
        call_exposed_tool(ctx, "decisions_status", {})
    record = rec.finish()
    assert record["tool_calls"] == 2
    events = rec.events()
    names = [e["name"] for e in events if e["type"] == "tool_call"]
    assert names == ["decisions_policy_check", "decisions_status"]
    assert all(e.get("args_ref") and e.get("result_ref") for e in events if e["type"] == "tool_call")

    loaded = load_run("run-mw-1")
    assert loaded["kind"] == "mcpsession" and loaded["status"] == "completed"
    assert len(loaded["events_list"]) == 2
    assert [r["run_id"] for r in list_runs()] == ["run-mw-1"]
    with pytest.raises(RunNotFound):
        load_run("missing-run")


def test_replay_run_full_fidelity_and_regression_detection(tmp_path):
    from distr.core.state_store.replay import replay_run

    repo = _repo(tmp_path)
    run = _record_run(repo)
    assert run["tool_calls"] == 2 and run["file_changes"] == 3 and run["verifies"] == 1
    assert run["start_tree_digest"] != run["end_tree_digest"]

    result = replay_run("run-test-1")
    assert result["fidelity"] == 1.0, result
    assert result["fidelity"] >= 0.99
    assert result["tool_sequence_match"] is True and result["sequence_fidelity"] == 1.0
    assert result["start_snapshot_match"] is True
    assert result["artifact_hash_equal"] is True and result["artifact_fidelity"] == 1.0
    assert result["final_tree_digest"] == result["recorded_end_tree_digest"]
    assert result["live_tools"]["replayed"] == 2
    assert result["live_tools"]["matched"] == 2 and result["live_tools"]["fidelity"] == 1.0
    assert result["verify"]["ran"] is True
    assert all(v["passed"] and v["matches_recorded"] for v in result["verify"]["results"])
    assert result["regression_detected"] is False

    # seeded regression: replay final artifact mutated → verify fails and regression is detected
    regressed = replay_run("run-test-1", mutate_files={"feature.py": "def add(a, b):\n    return a - b\n"})
    assert regressed["artifact_hash_equal"] is False
    assert regressed["regression_detected"] is True
    assert regressed["verify"]["results"][0]["passed"] is False
    assert regressed["fidelity"] < 0.99 and regressed["mutations"] == ["feature.py"]

    # scripted tools replay (no live execution) + no verify still deterministic on artifacts
    scripted = replay_run("run-test-1", execute_tools=False, execute_verify=False,
                          sandbox_dir=tmp_path / "sandbox-keep", keep_sandbox=True)
    assert scripted["live_tools"]["replayed"] == 0 and scripted["live_tools"]["scripted"] == 2
    assert scripted["artifact_hash_equal"] is True and scripted["verify"]["ran"] is False
    assert (tmp_path / "sandbox-keep" / "feature.py").is_file()


def test_timeline_and_diff_and_corrupt_blob_detection(tmp_path):
    from distr.core.state_store.cas import blob_path
    from distr.core.state_store.replay import replay_run, run_diff, run_timeline
    from distr.core.state_store.recorder import load_run, run_recorder

    repo = _repo(tmp_path)
    _record_run(repo, run_id="run-tt-1")
    timeline = run_timeline("run-tt-1")
    types = [e["type"] for e in timeline["entries"]]
    assert types == ["tool_call", "tool_call", "file_change", "file_change", "file_change", "verify"]
    assert [e["seq"] for e in timeline["entries"]] == [1, 2, 3, 4, 5, 6]
    assert timeline["snapshots"]["end_files"] > timeline["snapshots"]["start_files"]

    diff = run_diff("run-tt-1")
    assert {"feature.py", "tests/test_feature.py", "pytest.ini"} <= set(diff["added"])
    assert "README.md" in [r for r in load_run("run-tt-1")["start_manifest"]["files"]] or diff["changed"] == []

    # a second run editing an existing file shows a changed entry
    with run_recorder(repo, run_id="run-tt-2") as rec:
        rec.write_file("README.md", "# Replay repo\n\nEdited.\n")
    rec.finish()
    diff2 = run_diff("run-tt-2")
    assert diff2["changed"] == ["README.md"] and diff2["changed_detail"]["README.md"]["before"] != \
        diff2["changed_detail"]["README.md"]["after"]

    # corrupting a stored blob makes replay detect missing content / mismatch
    run = load_run("run-tt-1")
    start_manifest = run["start_manifest"]
    target_rel = "README.md"
    blob = blob_path(start_manifest["files"][target_rel]["sha"])
    blob.write_bytes(b"corrupted")
    result = replay_run("run-tt-1")
    assert result["regression_detected"] is True or result["fidelity"] < 0.99
    assert result["fidelity"] < 1.0


def test_cli_replay_list_timeline_diff_and_dry_run(tmp_path):
    from distr.core.cli import run

    repo = _repo(tmp_path)
    _record_run(repo, run_id="run-cli-1")
    payload, code = run(["replay", "list", "--json"])
    assert code == 0 and payload["count"] == 1 and payload["runs"][0]["run_id"] == "run-cli-1"
    payload, code = run(["replay", "timeline", "run-cli-1", "--json"])
    assert code == 0 and len(payload["entries"]) == 6
    payload, code = run(["replay", "diff", "run-cli-1", "--json"])
    assert code == 0 and "feature.py" in payload["added"]
    payload, code = run(["replay", "run", "run-cli-1", "--dry-run", "--json"])
    assert code == 0 and payload["dry_run"] is True and payload["tool_calls"] == 2
    assert not (tmp_path / "state" / "runs" / "run-cli-1" / "sandbox").exists()
    payload, code = run(["replay", "run", "run-cli-1", "--json"])
    assert code == 0 and payload["fidelity"] >= 0.99 and payload["regression_detected"] is False
    payload, code = run(["replay", "run", "no-such-run", "--json"])
    assert code == 1 and payload["error"] == "run_not_found"
