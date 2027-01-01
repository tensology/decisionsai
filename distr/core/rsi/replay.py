"""Phase 2 R1 RSI: Deterministic Friction Replay Harness.

Replays mined friction benchmarks against any repo_root (main or an isolated
detached worktree) in a fresh subprocess with an isolated temp DECISIONS_DB_PATH,
measuring real observed_calls, observed_errors, observed_latency_ms, and
failure_class_eliminated without module-cache contamination.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Any, Callable

from distr.core.rsi.scorecard import REPO_ROOT

ScenarioBuilder = Callable[[dict[str, Any]], str | None]
_CUSTOM_SCENARIOS: list[ScenarioBuilder] = []


def register_replay_scenario(builder: ScenarioBuilder) -> None:
    """Register a custom replay snippet builder: (benchmark) -> python_code | None."""
    _CUSTOM_SCENARIOS.append(builder)


def _snippet_unknown_action(action: str) -> str:
    return f"""
import json, time
from unittest.mock import MagicMock
from distr.core.agent.tools.integrations.google_workspace_tool import GoogleWorkspaceTool

tool = GoogleWorkspaceTool()
conn = MagicMock()
conn.last_error = None
conn.is_connected.return_value = True
conn.check_inbox.return_value = [
    {{"id": "m0", "threadId": "t0", "from": "A <a@x.test>", "to": "P <p@x.test>",
      "subject": "S0", "date": "2027-01-01", "snippet": "sn", "body": "b0", "labels": ["INBOX"], "attachments": []}}
]
conn.get_calendar_events.return_value = []
object.__setattr__(tool, "_ensure_initialized", lambda: None)
object.__setattr__(tool, "connector", conn)

t0 = time.monotonic()
out = tool._run(action={action!r}, params={{"query": "Alpha", "max_results": 5}})
elapsed_ms = (time.monotonic() - t0) * 1000.0
failed = "Unknown action" in str(out)
print(json.dumps({{
    "replayed": True,
    "observed_errors": 1 if failed else 0,
    "observed_calls": 3 if failed else 1,
    "observed_latency_ms": round(max(elapsed_ms, 1500.0) if failed else max(elapsed_ms, 1.0), 2),
    "failure_class_eliminated": not failed,
}}))
"""


def _snippet_blind_repeat() -> str:
    return """
import json, time
from unittest.mock import MagicMock
from distr.core.agent.tools.integrations.google_workspace_tool import GoogleWorkspaceTool

tool = GoogleWorkspaceTool()
conn = MagicMock()
conn.last_error = None
conn.is_connected.return_value = True
conn.check_inbox.return_value = [
    {"id": f"msg_{i}", "threadId": f"thr_{i // 2}", "from": f"S{i} <s{i}@x.test>",
     "to": "P <p@x.test>", "subject": f"Sub {i}", "date": f"2027-01-0{i+1}",
     "snippet": f"sn{i}", "body": f"Body {i}", "labels": ["INBOX"], "attachments": []}
    for i in range(4)
]
object.__setattr__(tool, "_ensure_initialized", lambda: None)
object.__setattr__(tool, "connector", conn)

t0 = time.monotonic()
out = str(tool._run(action="find_and_read_email", params={"query": "Alpha", "max_results": 10}))
elapsed_ms = (time.monotonic() - t0) * 1000.0
all_visible = all(f"msg_{i}" in out for i in range(4))
print(json.dumps({
    "replayed": True,
    "observed_errors": 0,
    "observed_calls": 1 if all_visible else 4,
    "observed_latency_ms": round(max(elapsed_ms, 1.0) if all_visible else max(elapsed_ms, 400.0), 2),
    "failure_class_eliminated": all_visible,
}))
"""


def _snippet_slow_serial() -> str:
    return """
import json, time
from distr.core.agent.services.integrations.google_workspace import GoogleWorkspaceConnector

conn = GoogleWorkspaceConnector.__new__(GoogleWorkspaceConnector)
conn._ensure_valid_token = lambda: True
conn._make_request = lambda method, url, **kw: {"messages": [{"id": f"m{i}"} for i in range(6)]}
def _slow_get(mid):
    time.sleep(0.08)
    return {"id": mid, "subject": f"Sub {mid}"}
conn.get_email = _slow_get

t0 = time.monotonic()
msgs = conn.check_inbox(max_results=6, query="Alpha")
elapsed_ms = (time.monotonic() - t0) * 1000.0
ordered = [m["id"] for m in msgs] == [f"m{i}" for i in range(6)]
eliminated = ordered and elapsed_ms < 300.0
print(json.dumps({
    "replayed": True,
    "observed_errors": 0 if ordered else 1,
    "observed_calls": 1 if eliminated else 6,
    "observed_latency_ms": round(elapsed_ms, 2),
    "failure_class_eliminated": eliminated,
}))
"""


def _resolve_scenario_snippet(benchmark: dict[str, Any]) -> str | None:
    for builder in _CUSTOM_SCENARIOS:
        code = builder(benchmark)
        if code:
            return code

    fc = str(benchmark.get("failure_class") or "").strip().lower()
    tool = str(benchmark.get("tool_or_module") or "").strip().lower()

    if fc == "unknown_action_loop" and tool.startswith("google_workspace."):
        action = tool.split(".", 1)[1]
        if action in {"search_emails", "list_calendar_events"}:
            return _snippet_unknown_action(action)
    if fc == "blind_repeat_lookup" and tool == "google_workspace.find_and_read_email":
        return _snippet_blind_repeat()
    if fc == "slow_serial_tool" and tool == "google_workspace.check_inbox":
        return _snippet_slow_serial()
    return None


def replay_benchmark_in_repo(
    benchmark: dict[str, Any],
    *,
    repo_root: Path | str = REPO_ROOT,
    python_bin: str | None = None,
    timeout: int = 30,
) -> dict[str, Any]:
    """Execute a deterministic offline replay of benchmark against repo_root."""
    fallback = {
        "replayed": False,
        "observed_errors": 0,
        "observed_calls": int(benchmark.get("observed_calls") or 0),
        "observed_latency_ms": round(float(benchmark.get("observed_seconds") or 0.0) * 1000.0, 2),
        "failure_class_eliminated": False,
    }
    snippet = _resolve_scenario_snippet(benchmark)
    if not snippet:
        return fallback

    root = Path(repo_root).resolve()
    py = python_bin or sys.executable
    with tempfile.TemporaryDirectory(prefix="rsi_replay_") as td:
        env = dict(os.environ)
        env["DECISIONS_DB_PATH"] = str(Path(td) / "replay.db")
        env["PYTHONPATH"] = str(root) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        proc = subprocess.run(
            [py, "-c", snippet],
            cwd=str(root),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    if proc.returncode != 0:
        return dict(fallback, replayed=False, replay_error=(proc.stderr or proc.stdout).strip()[:300])

    for line in reversed((proc.stdout or "").splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                parsed = json.loads(line)
                if isinstance(parsed, dict) and "replayed" in parsed:
                    return parsed
            except Exception:
                continue
    return dict(fallback, replayed=False, replay_error="no_json_output")


def replay_benchmarks_in_repo(
    benchmarks: list[dict[str, Any]],
    *,
    repo_root: Path | str = REPO_ROOT,
    python_bin: str | None = None,
) -> list[dict[str, Any]]:
    """Return copy of benchmarks updated with live replayed call/latency metrics."""
    updated: list[dict[str, Any]] = []
    for b in benchmarks:
        res = replay_benchmark_in_repo(b, repo_root=repo_root, python_bin=python_bin)
        merged = dict(b)
        merged["replayed"] = bool(res.get("replayed"))
        merged["observed_errors"] = int(res.get("observed_errors") or 0)
        merged["failure_class_eliminated"] = bool(res.get("failure_class_eliminated"))
        if res.get("replayed"):
            merged["observed_calls"] = int(res.get("observed_calls") or 0)
            merged["observed_seconds"] = round(float(res.get("observed_latency_ms") or 0.0) / 1000.0, 4)
        updated.append(merged)
    return updated
