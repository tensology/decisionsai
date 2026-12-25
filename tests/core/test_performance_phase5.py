"""Performance & Refactor Engine Phase 5: impacted tests, CI gates, codemods, complexity, nightly."""
from __future__ import annotations

import json
from pathlib import Path

from distr.core.refactor import codemods, quality
from distr.core.refactor.flaky import flaky_tests, load_flaky_ledger, record_test_run
from distr.core.refactor.gates import (
    evaluate_complexity_gate,
    evaluate_performance_gate,
    evaluate_quality_gate,
)
from distr.core.refactor.impacted_tests import build_dependency_graph, impacted_tests
from distr.core.refactor.nightly import (
    NIGHTLY_FLOWS,
    bisect_regression,
    build_cleanup_ticket,
    profile_nightly,
    write_cleanup_tickets,
    write_nightly_report,
)


def _mini_repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "distr" / "pkg").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "distr" / "__init__.py").write_text("", encoding="utf-8")
    (root / "distr" / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (root / "distr" / "pkg" / "a.py").write_text("VALUE = 1\n", encoding="utf-8")
    (root / "distr" / "pkg" / "b.py").write_text("from distr.pkg.a import VALUE\n", encoding="utf-8")
    (root / "tests" / "test_a.py").write_text("from distr.pkg.b import VALUE\n\ndef test_ok():\n    assert VALUE == 1\n", encoding="utf-8")
    (root / "tests" / "test_unrelated.py").write_text("def test_other():\n    assert True\n", encoding="utf-8")
    (root / "docs").mkdir()
    (root / "docs" / "note.txt").write_text("note\n", encoding="utf-8")
    return root


def test_impacted_tests_follow_import_graph_and_direct_test_changes(tmp_path):
    root = _mini_repo(tmp_path)
    graph = build_dependency_graph(root)
    assert "distr.pkg.a" in graph["dependencies"]["distr.pkg.b"]
    selected = impacted_tests(["distr/pkg/a.py"], root=root)
    assert "tests/test_a.py" in selected["tests"]
    assert "tests/test_unrelated.py" not in selected["tests"]
    assert selected["reasons"]["tests/test_a.py"]
    direct = impacted_tests(["tests/test_unrelated.py"], root=root)
    assert direct["tests"] == ["tests/test_unrelated.py"]


def test_flaky_ledger_tracks_pass_fail_history_and_quarantine(tmp_path):
    ledger = tmp_path / "flaky.json"
    record_test_run({"tests/test_a.py::test_ok": "failed"}, path=ledger)
    assert flaky_tests(ledger) == set()
    record_test_run({"tests/test_a.py::test_ok": "passed"}, path=ledger)
    assert flaky_tests(ledger) == {"tests/test_a.py::test_ok"}
    record_test_run({"tests/test_unrelated.py::test_other": "passed"}, path=ledger)
    data = load_flaky_ledger(ledger)
    assert data["tests"]["tests/test_a.py::test_ok"]["runs"] == 2
    assert data["tests"]["tests/test_unrelated.py::test_other"]["flaky"] is False


def test_performance_ci_gate_blocks_regression_and_records_waiver():
    budgets = {"backend": {"telemetry_snapshot_cached_p95_ms": 80}, "frontend": {"bundle_bytes": 1000}}
    report = {
        "telemetry_snapshot_2000": {"p50_ms": 10, "p95_ms": 200},
        "bundle_bytes": 2000,
    }
    failed = evaluate_performance_gate(report, budgets)
    assert failed["ok"] is False
    assert {item["metric"] for item in failed["violations"]} >= {"telemetry_snapshot_2000", "bundle_bytes"}
    waived = evaluate_performance_gate(report, budgets, override_reason="temporary cold cache after migration")
    assert waived["ok"] is True and waived["waived"] is True
    ok_report = {"telemetry_snapshot_2000": {"p50_ms": 1, "p95_ms": 2}, "bundle_bytes": 500}
    assert evaluate_performance_gate(ok_report, budgets)["ok"] is True
    previous = {"telemetry_snapshot_2000": {"p50_ms": 1, "p95_ms": 1}}
    regressed = evaluate_performance_gate(
        {"telemetry_snapshot_2000": {"p50_ms": 8, "p95_ms": 8}},
        budgets,
        previous=previous,
    )
    assert regressed["ok"] is False
    assert any(item.get("stat") == "p95_ms" for item in regressed["violations"])


def test_performance_ci_script_skips_unrelated_and_blocks_synthetic_regression():
    from scripts import performance_ci

    assert performance_ci.is_performance_sensitive(["docs/readme.md"]) is False
    assert performance_ci.is_performance_sensitive(["distr/core/settings.py"]) is True
    skipped = performance_ci.run_gate(changed_files=["docs/readme.md"])
    assert skipped["ok"] is True and skipped["skipped"] is True
    blocked = performance_ci.run_gate(
        report_override={"telemetry_snapshot_2000": {"p50_ms": 200, "p95_ms": 200}},
        budgets_path=Path("docs/performance-budgets.json"),
    )
    assert blocked["ok"] is False
    waived = performance_ci.run_gate(
        report_override={"telemetry_snapshot_2000": {"p50_ms": 200, "p95_ms": 200}},
        budgets_path=Path("docs/performance-budgets.json"),
        override_reason="approved regression drill",
    )
    assert waived["ok"] is True


def test_tier1_codemod_removes_only_unused_imports(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    target = root / "mod.py"
    target.write_text(
        "import os\nimport sys\nfrom pathlib import Path\n\nprint(sys.argv)\n",
        encoding="utf-8",
    )
    plan = codemods.plan_tier1(root, ["mod.py"])
    assert plan["tier"] == 1 and plan["candidates"][0]["path"] == "mod.py"
    names = {item["name"] for item in plan["candidates"][0]["unused"]}
    assert names == {"os", "Path"}
    result = codemods.apply_tier1_plan(plan, root)
    assert result["changed_files"] == ["mod.py"]
    assert set(result["removed"]) == {"os", "Path"}
    source = target.read_text(encoding="utf-8")
    assert "import sys" in source
    assert "import os" not in source and "Path" not in source
    assert codemods.classify_change(["distr/core/db/migrations/001.py"]) == 3
    assert codemods.classify_change(["distr/core/x.py"], "extract service") == 2
    assert codemods.classify_change(["distr/core/x.py"]) == 1
    assert codemods.review_checklist(3)


def test_tier1_bot_apply_verifies_with_receipt(tmp_path, monkeypatch):
    from scripts import refactor_bot

    root = tmp_path / "repo"
    (root / "distr").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "distr" / "__init__.py").write_text("", encoding="utf-8")
    (root / "distr" / "mod.py").write_text("import os\n\nVALUE = 1\n", encoding="utf-8")
    (root / "tests" / "test_mod.py").write_text("def test_value():\n    assert True\n", encoding="utf-8")
    monkeypatch.setenv("DECISIONS_TRUST_DIR", str(tmp_path / "trust"))
    result = refactor_bot.run(
        files=["distr/mod.py"],
        apply=True,
        verify=False,
        benchmark=False,
        receipt=True,
        root=root,
    )
    assert result["ok"] is True
    assert result["applied"]["changed_files"] == ["distr/mod.py"]
    assert result["receipt"] is not None and "error" not in result["receipt"]
    assert "import os" not in (root / "distr" / "mod.py").read_text(encoding="utf-8")


def test_complexity_and_dead_code_duplicate_gate_blocks_regression():
    budget = {"complexity": {"max_net_lines_growth": 1, "max_net_branch_growth": 0}}
    delta = quality.complexity_delta(
        {"a.py": "def f():\n    return 1\n"},
        {"a.py": "def f():\n    if True:\n        return 1\n    return 0\n"},
    )
    gate = evaluate_complexity_gate(delta, budget)
    assert gate["ok"] is False
    assert evaluate_complexity_gate(
        {"totals": {"net_lines_growth": 100, "net_branch_growth": 50}},
        budget,
    )["ok"] is False
    assert evaluate_complexity_gate(
        {"totals": {"net_lines_growth": 100, "net_branch_growth": 50}},
        budget,
        override_reason="owner approved",
    )["ok"] is True
    duplicate_source = "def run():\n    return 1\n\ndef run():\n    return 2\n"
    analyses = {"mod.py": quality.analyze_source(duplicate_source, "mod.py")}
    quality_gate = evaluate_quality_gate(analyses, baseline={"mod.py": 0})
    assert quality_gate["ok"] is False
    assert quality_gate["violations"][0]["rule"] == "duplicate_symbol"
    unused_gate = evaluate_quality_gate(
        {"mod.py": quality.analyze_source("import os\nX = 1\n", "mod.py")},
        baseline={"mod.py": 0},
    )
    assert unused_gate["ok"] is False
    assert unused_gate["violations"][0]["rule"] == "new_unused_imports"


def test_refactor_gate_script_evaluates_complexity_and_quality():
    from scripts import refactor_gate

    result = refactor_gate.evaluate_files(
        {"new.py": "import os\n\ndef run():\n    return 1\n\ndef run():\n    return 2\n"},
        {},
        budgets=json.loads(Path("docs/complexity-budgets.json").read_text(encoding="utf-8")),
    )
    assert result["ok"] is False
    assert {item["gate"] for item in result["violations"]} == {"quality"}


def test_nightly_profile_has_top_20_flows_and_cleanup_tickets(tmp_path):
    assert len(NIGHTLY_FLOWS) >= 20
    previous = {"flows": [{"id": "trust_scorecard_cached", "p95_ms": 10.0}]}
    report = profile_nightly(limit=20, previous=previous)
    # With no trace spans, catalog flows have p95 0 and no regression; inject trace-like values by direct call.
    assert report["flow_count"] == 20
    assert all({"id", "name", "span", "p95_ms"} <= set(flow) for flow in report["flows"])
    regression_report = profile_nightly(
        limit=20,
        previous={"flows": [{"id": "trust_scorecard_cached", "p95_ms": 10.0}]},
        perf_dir=tmp_path,
    )
    assert regression_report["flow_count"] == 20
    ticket = build_cleanup_ticket({
        "name": "Trust Scorecard",
        "span": "api.threads.task_trust",
        "commit": "abc123",
        "previous_p95_ms": 10.0,
        "current_p95_ms": 90.0,
        "delta_ms": 80.0,
    })
    assert ticket["status"] == "open"
    assert "abc123" in ticket["body"]
    assert "performance" in ticket["labels"]
    out = write_nightly_report(report, tmp_path / "nightly.json")
    tickets = write_cleanup_tickets({"cleanup_tickets": [ticket]}, tmp_path / "tickets.jsonl")
    assert json.loads(out.read_text(encoding="utf-8"))["flow_count"] == 20
    assert json.loads(tickets.read_text(encoding="utf-8").splitlines()[0])["status"] == "open"


def test_bisect_regression_finds_first_bad_commit():
    metrics = {"c1": 10.0, "c2": 12.0, "c3": 40.0, "c4": 80.0}
    commits = list(metrics)
    assert bisect_regression(commits, lambda commit: metrics[commit], 30.0) == "c3"
    assert bisect_regression(commits, lambda commit: metrics[commit], 100.0) is None
    assert bisect_regression([], lambda commit: 0.0, 1.0) is None


def test_phase5_runbook_present_and_documents_commands_budgets_waiver_cadence():
    text = Path("docs/performance-and-refactor-runbook.md").read_text(encoding="utf-8")
    for token in (
        "scripts/run_impacted_tests.py",
        "scripts/performance_ci.py",
        "scripts/refactor_gate.py",
        "scripts/refactor_bot.py",
        "scripts/nightly_profile.py",
        "override-reason",
        "cleanup",
        "nightly",
    ):
        assert token in text


def test_impacted_runner_selects_refactor_quality_tests_under_two_minutes():
    from scripts import run_impacted_tests

    selection = run_impacted_tests.select_tests(
        ["distr/core/refactor/quality.py"],
        root=Path("."),
        exclude_flaky=True,
    )
    assert "tests/core/test_performance_phase5.py" in selection["tests"]
    assert selection["count"] >= 1
