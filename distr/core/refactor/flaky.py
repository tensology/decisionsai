"""Separate flaky-test ledger for impactful routing (PF-5.1)."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any


def default_ledger_path() -> Path:
    explicit = os.environ.get("DECISIONS_FLAKY_TESTS_FILE", "").strip()
    if explicit:
        return Path(explicit)
    return Path.home() / ".decisions" / "perf" / "flaky-tests.json"


def load_flaky_ledger(path: str | Path | None = None) -> dict[str, Any]:
    target = Path(path) if path else default_ledger_path()
    if not target.is_file():
        return {"schema": 1, "tests": {}}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"schema": 1, "tests": {}}
    if not isinstance(data, dict):
        return {"schema": 1, "tests": {}}
    tests = data.get("tests") if isinstance(data.get("tests"), dict) else {}
    return {"schema": 1, "tests": tests}


def record_test_run(
    results: dict[str, str],
    *,
    path: str | Path | None = None,
    commit: str = "",
    run_id: str = "",
) -> dict[str, Any]:
    """Record nodeid->status outcomes; tests with both pass and fail are tracked as flaky."""
    target = Path(path) if path else default_ledger_path()
    ledger = load_flaky_ledger(target)
    tests = ledger.setdefault("tests", {})
    for nodeid, status in (results or {}).items():
        normalized = str(status or "").strip().lower()
        entry = tests.setdefault(str(nodeid), {"runs": 0, "passes": 0, "failures": 0, "flaky": False})
        entry["runs"] = int(entry.get("runs") or 0) + 1
        if normalized in {"passed", "pass", "ok", "success"}:
            entry["passes"] = int(entry.get("passes") or 0) + 1
        elif normalized in {"failed", "fail", "error", "errored"}:
            entry["failures"] = int(entry.get("failures") or 0) + 1
        entry["last_status"] = normalized
        if commit:
            entry["last_commit"] = str(commit)
        if run_id:
            entry["last_run"] = str(run_id)
        entry["flaky"] = bool(int(entry.get("passes") or 0) > 0 and int(entry.get("failures") or 0) > 0)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(ledger, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return ledger


def flaky_tests(path: str | Path | None = None) -> set[str]:
    ledger = load_flaky_ledger(path)
    return {
        str(nodeid)
        for nodeid, entry in (ledger.get("tests") or {}).items()
        if isinstance(entry, dict) and entry.get("flaky")
    }
