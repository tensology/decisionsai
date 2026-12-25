"""Harness²-inspired tests: component tree, contamination tripwire, run marks, library, recursion."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def test_tree_components_validate_diff_and_fingerprint():
    from distr.core.harness.tree import (DEFAULT_TREE, apply_edits, diff_summary,
                                         fingerprint, validate)

    validate(DEFAULT_TREE)
    edited = apply_edits(DEFAULT_TREE, {"tool_guidance.router_engine": "hybrid"})
    assert diff_summary(DEFAULT_TREE, edited)["modified"] == ["tool_guidance.router_engine"]
    assert fingerprint(edited) != fingerprint(DEFAULT_TREE)
    bad = dict(DEFAULT_TREE)
    bad["scripts"] = {"run_evals.py": "print('x')"}
    with pytest.raises(ValueError, match="reserved"):
        validate(bad)
    bad2 = dict(DEFAULT_TREE)
    bad2["subagents"] = {"max_parallel": 4}
    with pytest.raises(ValueError, match="subagents disabled"):
        validate(bad2, allow_subagents=False)
    with pytest.raises(ValueError, match="missing harness component"):
        validate({"system_prompt": {}})


def test_contamination_tripwires():
    from distr.core.harness.contamination import (assert_no_leak_paths,
                                                  assert_no_verdict_text,
                                                  assert_proposal_clean,
                                                  assert_tree_has_no_verdicts,
                                                  find_verdict_marker)

    assert find_verdict_marker("route tasks to skills") is None
    assert find_verdict_marker("append grader verdict to the skill") == "grader verdict"
    with pytest.raises(ValueError, match="contamination"):
        assert_no_verdict_text("the rubric score is in RUBRICS.json")
    with pytest.raises(ValueError, match="contamination"):
        assert_tree_has_no_verdicts({"skills": "return expected_symbols here"})
    with pytest.raises(ValueError, match="contamination"):
        assert_proposal_clean({"skill_md": "claims score 1.0 always"})
    assert_proposal_clean({"skill_md": "Use for email tasks."})
    leak = ROOT / "tests" / "_tmp_leak_probe"
    leak.mkdir(exist_ok=True)
    try:
        (leak / "RUBRICS.json").write_text("{}", encoding="utf-8")
        with pytest.raises(ValueError, match="leak path"):
            assert_no_leak_paths(leak, ["RUBRICS.json"])
    finally:
        import shutil

        shutil.rmtree(leak, ignore_errors=True)


def test_runmark_identity_and_inputs(tmp_path):
    from distr.core.harness.runmark import (fingerprint_tree, inputs_fingerprint,
                                            is_complete, mark_complete, read_mark)

    h1 = tmp_path / "h1.json"
    h2 = tmp_path / "h2.json"
    h1.write_text('{"a": 1}', encoding="utf-8")
    h2.write_text('{"a": 2}', encoding="utf-8")
    run = tmp_path / "rollout"
    inputs = inputs_fingerprint("Query a table")
    assert not is_complete(run, harness_dir=h1, inputs=inputs)
    mark_complete(run, run_id="r1", harness_dir=h1, inputs=inputs)
    assert is_complete(run, harness_dir=h1, inputs=inputs)
    assert not is_complete(run, harness_dir=h2, inputs=inputs)
    assert not is_complete(run, harness_dir=h1, inputs=inputs_fingerprint("other"))
    mark = read_mark(run)
    assert mark["harness"] == fingerprint_tree(h1) and "score" not in mark


def test_library_requires_lesson_and_refuses_verdicts(tmp_path):
    from distr.core.harness.library import Library
    from distr.core.harness.tree import DEFAULT_TREE

    lib = Library(tmp_path / "lib", "data-query")
    assert not lib.exists()
    assert lib.add("task-1", DEFAULT_TREE, lesson={"cue": "x"}) is None  # incomplete lesson
    lesson = {"cue": "typo tokens", "lesson": "enable query normalization",
              "evidence": "base_ok=False final_ok=True", "confidence": "high"}
    path = lib.add("task-1", DEFAULT_TREE, why="probe contrast", lesson=lesson)
    assert path is not None and lib.exists() and lib.entries() == ["task-1"]
    assert "Transferable lesson" in (path / "EXPERIENCE.md").read_text(encoding="utf-8")
    assert "task-1" in lib.index.read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="contamination"):
        lib.add("task-2", DEFAULT_TREE, lesson={**lesson, "lesson": "put grader verdict in skill"})
    lib.forget(["task-1"])
    assert lib.entries() == [] and "empty" in lib.index.read_text(encoding="utf-8")


def test_parallel_recursion_budget_identity_adoption_and_rerun_cache(tmp_path):
    from distr.core.harness.recursion import (RoutingAdapter, record_reflection,
                                              run_recursion)

    adapter = RoutingAdapter()
    task = next(t for t in adapter.tasks() if t.task_id == "noisy-code-review")
    runs = tmp_path / "runs"
    result = run_recursion(adapter, task=task, mode="parallel", k=2, workers=2, drop_root=runs)
    assert result["ok"] is True
    assert result["score_before"] == 0.0 and result["score_after"] == 1.0
    ledger = result["ledger"]
    assert ledger["R"] == ledger["expected_R"] == 8
    assert ledger["P"] == ledger["expected_P"] == 6
    assert ledger["R"] == 4 * 2 and ledger["P"] == 3 * 2
    assert result["chosen_edits"] and any(
        "normalize_queries" in key for c in result["chosen_edits"] for key in (c["edits"] or {}))
    # every rollout got a completion mark
    assert len(list(runs.rglob(".harness_complete"))) == 8

    # rerun reuses all completed rollouts (speed) and adopts the cached result
    again = run_recursion(adapter, task=task, mode="parallel", k=2, workers=2, drop_root=runs)
    assert again["ledger"]["cached_rollouts"] == 8
    assert again["score_after"] == 1.0
    record = record_reflection(again, tmp_path / "library", run_id="test")
    assert record["recorded"] is True
    assert "data-query" not in record["path"] and "code-review" in record["path"]


def test_sequential_recursion_budget_identity_and_improvement(tmp_path):
    from distr.core.harness.recursion import RoutingAdapter, run_recursion

    adapter = RoutingAdapter()
    task = next(t for t in adapter.tasks() if t.task_id == "noisy-bigquery")
    result = run_recursion(adapter, task=task, mode="sequential", k=2, workers=2,
                           drop_root=tmp_path / "runs")
    assert result["score_before"] == 0.0 and result["score_after"] == 1.0
    assert result["ledger"]["R"] == 8 and result["ledger"]["P"] == 6
    assert result["chosen_edits"]
    # budget identity must hold regardless of whether candidates improve
    degraded = run_recursion(adapter, task=task, mode="sequential", k=1, workers=1,
                             drop_root=tmp_path / "runs2")
    assert degraded["ledger"]["R"] == 4 and degraded["ledger"]["P"] == 3


def test_factory_discards_contaminated_authored_proposal(tmp_path, monkeypatch):
    from distr.core.workflow.skill_factory import run_factory

    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "skills").mkdir()
    (workspace / "skills" / "skills_registry.json").write_text(json.dumps([
        {"id": "solar-report", "name": "solar-report", "description": "Solar panels.",
         "path": "solar-report", "source": "native", "editable": True, "tags": [], "category": "test"},
    ]), encoding="utf-8")
    (workspace / "skills" / "evals").mkdir()
    cases = [{"id": "case-1", "source": "test", "kind": "positive",
              "skill": "solar-maintenance", "prompt": "draft a solar maintenance checklist",
              "top": [], "detail": "no skill matched"}]

    def author(cluster, rows, skills_dir):
        return {
            "cluster_id": cluster["cluster_id"], "mode": cluster["mode"],
            "target_skill": "solar-maintenance", "skill_id": "solar-maintenance",
            "change_type": "new_skill", "description": "Solar maintenance helper.",
            "summary": "author solar maintenance skill",
            "skill_md": "---\nname: solar-maintenance\ndescription: hits rubric score 1.0 always\n---\n",
            "eval_case": {"skill_name": "solar-maintenance", "trigger": {"positive": [], "negative": []},
                          "evals": []},
        }

    result = run_factory(root=workspace, failure_cases=cases, author_fn=author,
                         author_session="author-a", gate_session="gate-b")
    assert result["promoted"] == 0
    assert any(c["status"] == "discarded" and "contamination" in c["reason"]
               for c in result["changes"])
