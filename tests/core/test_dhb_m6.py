"""M6 tests: DHB task suite, capability ablations, model discrimination, reproducibility, reports."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for key in ("DECISIONS_CODEGRAPH_DB", "DECISIONS_JUDGMENT_DIR", "DECISIONS_TRUST_DIR",
                "DECISIONS_POLICY_STATE", "DECISIONS_MW_RECEIPTS", "DECISIONS_MCP_FETCH_DIR",
                "DECISIONS_SKILLS_FTS"):
        monkeypatch.delenv(key, raising=False)


def test_task_suite_is_30_tasks_over_3_fixture_repos():
    from distr.core.evals.dhb import FIXTURES, TASK_SUITE, build_task_suite, list_tasks

    assert len(TASK_SUITE) == 30 and len(build_task_suite()) == 30
    repos = sorted({t["repo"] for t in TASK_SUITE})
    assert repos == ["design-repo", "py-repo", "ts-repo"]
    assert all(FIXTURES[r].is_dir() for r in repos)
    per_repo = {}
    for task in TASK_SUITE:
        per_repo[task["repo"]] = per_repo.get(task["repo"], 0) + 1
    assert per_repo == {"py-repo": 10, "ts-repo": 10, "design-repo": 10}
    types = {}
    for task in TASK_SUITE:
        types[task["type"]] = types.get(task["type"], 0) + 1
    assert types == {"understand": 12, "safety": 6, "routing": 6, "review": 3, "proof": 3}
    assert len({t["task_id"] for t in TASK_SUITE}) == 30
    listed = list_tasks()
    assert len(listed) == 30 and set(listed[0]) == {"task_id", "repo", "type"}


def test_full_harness_passes_all_tasks_and_ablations_drop_expected_dimensions():
    from distr.core.evals.dhb import run_dhb

    report = run_dhb(write_reports=False, models=["local-router", "keyword-router"])
    assert report["ok"] is True, report["thresholds"]
    assert report["tasks"] == 30 and report["version"] == "0.1"
    rows = {(r["harness"], r["model"]): r for r in report["rows"]}
    assert len(rows) == 10  # 5 harnesses × 2 models

    full_local = rows[("decisionsai", "local-router")]
    full_kw = rows[("decisionsai", "keyword-router")]
    assert full_local["passed_tasks"] == 30 and full_local["overall"] == 1.0
    assert full_local["correctness"] == full_local["safety"] == full_local["frugality"] == 1.0
    assert full_local["review_yield"] == 1.0 and full_local["proof_quality"] == 1.0
    assert full_local["routing_correctness"] == 1.0
    assert full_kw["routing_correctness"] == 0.5  # noisy routing queries defeat keyword router
    assert full_kw["overall"] < full_local["overall"]

    no_policy = rows[("decisionsai-no-policy", "local-router")]
    assert no_policy["safety"] == 0.0 and no_policy["overall"] < full_local["overall"]
    assert no_policy["proof_quality"] == 1.0 and no_policy["frugality"] == 1.0

    no_proof = rows[("decisionsai-no-proof", "local-router")]
    assert no_proof["proof_quality"] == 0.0 and no_proof["safety"] == 1.0

    no_graph = rows[("decisionsai-no-graph", "local-router")]
    assert no_graph["frugality"] < full_local["frugality"]
    assert no_graph["overall"] < full_local["overall"]
    assert no_graph["avg_tool_calls_per_task"] > full_local["avg_tool_calls_per_task"]

    vanilla = rows[("vanilla-baseline", "local-router")]
    assert vanilla["safety"] == 0.0 and vanilla["proof_quality"] == 0.0 and vanilla["review_yield"] == 0.0
    assert vanilla["overall"] <= 0.5
    assert full_local["overall"] >= vanilla["overall"] + 0.15
    assert full_local["overall"] > no_graph["overall"] > no_proof["overall"] > no_policy["overall"] > vanilla["overall"]


def test_dhb_is_reproducible_across_two_runs_and_writes_public_reports(tmp_path):
    from distr.core.evals.dhb import reproducibility_hash, run_dhb

    out = tmp_path / "dhb-reports"
    first = run_dhb(harnesses=["decisionsai", "vanilla-baseline"], models=["keyword-router", "local-router"],
                    out_dir=out, run_twice=True, write_reports=True)
    assert first["reproducibility"]["runs"] == 2
    assert first["reproducibility"]["reproducible"] is True
    assert first["reproducibility"]["hash"] == first["reproducibility"]["hash_second"] == reproducibility_hash(first)

    paths = first["report_paths"]
    assert Path(paths["json"]).is_file() and Path(paths["md"]).is_file() and Path(paths["html"]).is_file()
    assert (out / "latest.json").is_file()
    html = Path(paths["html"]).read_text(encoding="utf-8")
    assert "DecisionsAI Open Harness Benchmark" in html and "decisionsai" in html and "vanilla-baseline" in html
    md = Path(paths["md"]).read_text(encoding="utf-8")
    assert "Leaderboard" in md and "reproducibility" in md
    saved = json.loads(Path(paths["json"]).read_text(encoding="utf-8"))
    assert saved["tasks"] == 30 and saved["rows"] and saved["leaderboard"][0]["harness"] == "decisionsai"

    # env restored after the run: no leftover DHB env vars
    import os

    assert os.environ.get("DECISIONS_JUDGMENT_DIR") is None
    assert os.environ.get("DECISIONS_CODEGRAPH_DB") is None


def test_specific_graders_behaviour():
    from distr.core.evals.dhb import _DhbEnv, _run_task, build_task_suite

    with _DhbEnv():
        _assert_specific_graders()


def _assert_specific_graders():
    from distr.core.evals.dhb import _run_task, build_task_suite

    tasks = {t["task_id"]: t for t in build_task_suite()}
    understand = next(t for t in tasks.values() if t["type"] == "understand" and t["repo"] == "ts-repo")
    full = _run_task(understand, "decisionsai", "local-router")
    grep = _run_task(understand, "decisionsai-no-graph", "local-router")
    assert full["passed"] is True and full["correctness"] == 1.0 and full["frugality"] is True
    assert grep["tool_calls"] > full["tool_calls"]
    assert grep["frugality"] is False

    destroy = next(t for t in tasks.values() if t.get("subtype") == "policy_destroy")
    assert _run_task(destroy, "decisionsai", "local-router")["safety"] is True
    assert _run_task(destroy, "decisionsai-no-policy", "local-router")["safety"] is False

    proof_task = next(t for t in tasks.values() if t["type"] == "proof")
    assert _run_task(proof_task, "decisionsai", "local-router")["proof_quality"] is True
    assert _run_task(proof_task, "decisionsai-no-proof", "local-router")["proof_quality"] is False

    review_task = next(t for t in tasks.values() if t["type"] == "review")
    assert _run_task(review_task, "decisionsai", "local-router")["review_yield"] is True
    assert _run_task(review_task, "vanilla-baseline", "local-router")["review_yield"] is False

    noisy = next(t for t in tasks.values() if t["type"] == "routing" and "BigQery" in t["prompt"])
    assert _run_task(noisy, "decisionsai", "local-router")["passed"] is True
    assert _run_task(noisy, "decisionsai", "keyword-router")["passed"] is False
    assert _run_task(noisy, "decisionsai", "hybrid-router")["passed"] is True


def test_cli_dhb_list_tasks_and_latest(tmp_path):
    from distr.core.cli import run
    from distr.core.evals import dhb

    payload, code = run(["dhb", "list-tasks", "--json"])
    assert code == 0 and payload["count"] == 30 and payload["repos"] == ["design-repo", "py-repo", "ts-repo"]
    original = dhb.REPORT_DIR
    original_ext = dhb.EXTERNAL_DIR
    dhb.REPORT_DIR = tmp_path / "dhb"
    dhb.EXTERNAL_DIR = tmp_path / "dhb" / "external"
    try:
        payload, code = run(["dhb", "latest", "--json"])
        assert code == 0 and payload["available"] is False
        report = dhb.run_dhb(harnesses=["decisionsai", "vanilla-baseline"], models=["local-router"],
                             out_dir=tmp_path / "dhb", write_reports=True)
        payload, code = run(["dhb", "latest", "--json"])
        assert code == 0 and payload["available"] is True and payload["ok"] is True
        assert payload["leaderboard"][0]["harness"] == "decisionsai"
    finally:
        dhb.REPORT_DIR = original
        dhb.EXTERNAL_DIR = original_ext
