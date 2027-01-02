"""Behavior tests for the handover-vs-implementation checker."""

from __future__ import annotations

from pathlib import Path

from scripts.check_handover_implementation import (
    existence_only_tests,
    main,
    production_callers,
)


def test_existence_only_test_is_flagged(tmp_path):
    path = tmp_path / "tests" / "test_thin.py"
    path.parent.mkdir()
    path.write_text(
        "from pathlib import Path\n"
        "def test_settings_string():\n"
        "    assert 's3-pro-free' in Path('distr/core/settings.py').read_text()\n",
        encoding="utf-8",
    )
    findings = existence_only_tests(path)
    assert findings
    assert "existence-only" in findings[0]


def test_behavior_test_is_not_flagged(tmp_path):
    path = tmp_path / "tests" / "test_real.py"
    path.parent.mkdir()
    path.write_text(
        "def test_complete_run_fails_g1():\n"
        "    complete_run(1, 'completed')\n"
        "    assert True\n",
        encoding="utf-8",
    )
    assert existence_only_tests(path) == []


def test_checker_cli_runs_against_head():
    assert main(["--base", "HEAD"]) in {0, 1}


def test_production_callers_finds_complete_run():
    hits = production_callers("complete_run", Path("distr/core/workflow/dispatcher/continuations.py"))
    assert any(hit.endswith(".py") for hit in hits)
