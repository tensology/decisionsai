"""P12 tests: built-in component adapters + domain-major seeded sweep scheduling."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("DECISIONS_TRUST_DIR", str(tmp_path / "trust"))
    monkeypatch.setenv("DECISIONS_POLICY_STATE", str(tmp_path / "policy.json"))
    monkeypatch.setenv("DECISIONS_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("DECISIONS_CODEGRAPH_DB", str(tmp_path / "graph.sqlite"))
    monkeypatch.setenv("DECISIONS_SKILLS_FTS", str(tmp_path / "skills.sqlite"))
    monkeypatch.setenv("DECISIONS_MW_RECEIPTS", str(tmp_path / "receipts.jsonl"))
    monkeypatch.delenv("DECISIONS_HARNESS_ADAPTERS", raising=False)
    monkeypatch.delenv("DECISIONS_HARNESS_LIBRARY", raising=False)
    return tmp_path


@pytest.mark.parametrize("adapter_name", ["codegraph", "proof", "design"])
def test_each_component_adapter_improves_on_real_subsystem(tmp_path, adapter_name):
    from distr.core.harness.adapters import adapter_registry
    from distr.core.harness.recursion import run_recursion

    adapter = adapter_registry()[adapter_name]
    task = adapter.tasks()[0]
    runs = tmp_path / adapter_name
    result = run_recursion(adapter, task=task, mode="parallel", k=1, workers=1, drop_root=runs)
    assert result["ok"] is True
    assert result["score_before"] == 0.0 and result["score_after"] == 1.0
    assert result["ledger"]["R"] == 4 and result["ledger"]["P"] == 3
    assert result["chosen_edits"], "expected an adopted harness edit"
    assert len(list(runs.rglob(".harness_complete"))) == 4
    # a second run in the same root reuses cached rollouts (run marks)
    again = run_recursion(adapter, task=task, mode="parallel", k=1, workers=1, drop_root=runs)
    assert again["ledger"]["cached_rollouts"] == 4 and again["score_after"] == 1.0


def test_component_adapter_keeps_base_when_subsystem_already_enabled(tmp_path):
    from distr.core.harness.adapters import adapter_registry
    from distr.core.harness.recursion import run_recursion
    from distr.core.harness.tree import DEFAULT_TREE, apply_edits

    adapter = adapter_registry()["codegraph"]
    tree = apply_edits(DEFAULT_TREE, {"tool_guidance.graph_first": True})
    result = run_recursion(adapter, task=adapter.tasks()[0], mode="parallel", k=1, workers=1,
                           drop_root=tmp_path / "runs", base_tree=tree)
    assert result["score_before"] == 1.0 and result["score_after"] == 1.0
    assert result["chosen_edits"] == []
    assert result["ledger"]["R"] == 4 and result["ledger"]["P"] == 3


def test_adapter_kill_switch_restricts_registry(tmp_path, monkeypatch):
    from distr.core.harness.adapters import adapter_registry

    assert set(adapter_registry()) == {"routing", "codegraph", "proof", "design"}
    monkeypatch.setenv("DECISIONS_HARNESS_ADAPTERS", "routing")
    assert set(adapter_registry()) == {"routing"}
    monkeypatch.setenv("DECISIONS_HARNESS_ADAPTERS", "codegraph,design")
    assert set(adapter_registry()) == {"codegraph", "design"}


def test_sweep_domain_order_reproducible_ledger_and_library_lessons(tmp_path):
    from distr.core.harness.schedule import run_sweep

    a = run_sweep(mode="parallel", k=2, workers=4, seed=42, root=tmp_path / "a")
    b = run_sweep(mode="parallel", k=2, workers=4, seed=42, root=tmp_path / "b")
    assert a["ok"] and b["ok"]
    assert a["domain_order"] == b["domain_order"]
    assert a["score_matrix"] == b["score_matrix"]
    assert set(a["domain_order"]) >= {"code-graph", "proof", "design", "code-review"}
    # 8 tasks at k=2: each task R=8, P=6
    assert len(a["rows"]) == 8
    assert a["ledger_totals"]["R"] == 64 and a["ledger_totals"]["expected_R"] == 64
    assert a["ledger_totals"]["P"] == 48 and a["ledger_totals"]["expected_P"] == 48
    for row in a["rows"]:
        assert row["ledger"]["R"] == row["ledger"]["expected_R"] == 8
        assert row["ledger"]["P"] == row["ledger"]["expected_P"] == 6
        assert row["runmarks"] == 8
        assert row["ok"]
    # base fails on codegraph/proof/design, final adopts
    for row in a["rows"]:
        if row["adapter"] in ("codegraph", "proof", "design"):
            assert row["score_before"] == 0.0 and row["score_after"] == 1.0
            assert row["library"]["recorded"] is True
    # second task in the same domain sees the earlier lesson
    codegraph_rows = [r for r in a["rows"] if r["domain"] == "code-graph"]
    assert len(codegraph_rows) == 2
    assert codegraph_rows[0]["prior_lessons"] == []
    assert codegraph_rows[1]["prior_lessons"] == [codegraph_rows[0]["task_id"]]
    proof_rows = [r for r in a["rows"] if r["domain"] == "proof"]
    assert len(proof_rows) == 2 and proof_rows[1]["prior_lessons"] == [proof_rows[0]["task_id"]]
    assert set(a["library_domains"]) >= {"code-graph", "proof", "design"}
    assert len(a["library_domains"]["code-graph"]) == 2


def test_sweep_domains_run_concurrently_when_workers_gt_1(tmp_path):
    from distr.core.harness.recursion import RunView, Task
    from distr.core.harness.schedule import run_sweep
    from distr.core.harness.tree import DEFAULT_TREE

    class SlowAdapter:
        name = "slow"

        def __init__(self):
            self._tasks = [Task(task_id=f"slow-{i}", domain=f"domain-{i}",
                                prompt=f"slow task {i}") for i in range(4)]

        def tasks(self):
            return list(self._tasks)

        def execute(self, task, harness, run_dir):
            time.sleep(0.05)
            trace = {"done": True, "flag": bool(
                (harness.get("tool_guidance") or {}).get("normalize_queries"))}
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / "trace.json").write_text(json.dumps(trace), encoding="utf-8")
            return RunView(label=run_dir.name, run_dir=run_dir, ok=True, delivered=True, trace=trace)

        def grade(self, task, view):
            return bool((view.trace or {}).get("flag"))

        def propose(self, role, task, base, traces):
            if role == "invariant":
                return {"accept": True, "edits": {"tool_guidance.normalize_queries": True},
                        "why": "slow trace shows flag off"}
            return {"accept": False, "edits": {}, "why": "none"}

    adapter = SlowAdapter()
    t0 = time.perf_counter()
    serial = run_sweep(adapters={"slow": adapter}, mode="parallel", k=1, workers=1, seed=7,
                       root=tmp_path / "serial")
    serial_s = time.perf_counter() - t0
    t0 = time.perf_counter()
    parallel = run_sweep(adapters={"slow": adapter}, mode="parallel", k=1, workers=4, seed=7,
                         root=tmp_path / "parallel")
    parallel_s = time.perf_counter() - t0
    assert serial["ok"] and parallel["ok"]
    assert serial["score_matrix"] == parallel["score_matrix"]
    assert serial["domain_order"] == parallel["domain_order"]
    assert parallel_s < serial_s * 0.75, (parallel_s, serial_s)


def test_cli_harness_adapter_and_sweep_dry_run(tmp_path, monkeypatch):
    from distr.core.cli import run

    payload, code = run(["harness", "sweep", "--adapter", "all", "--mode", "parallel", "--k", "2",
                         "--workers", "4", "--seed", "42", "--dry-run", "--json"])
    assert code == 0 and payload["dry_run"] is True
    assert set(payload["adapters"]) == {"routing", "codegraph", "proof", "design"}
    assert payload["budget"]["R"] == 4 * 2 * 8

    payload, code = run(["harness", "run", "--adapter", "codegraph", "--k", "1", "--workers", "1",
                         "--root", str(tmp_path), "--out", str(tmp_path / "cg.json"), "--json"])
    assert code == 0 and payload["ok"] is True
    assert payload["score_before"] == 0.0 and payload["score_after"] == 1.0
    assert payload["ledger"]["R"] == 4 and payload["ledger"]["P"] == 3
    assert payload["library"]["recorded"] is True
    assert (tmp_path / "cg.json").is_file()

    monkeypatch.setenv("DECISIONS_HARNESS_ADAPTERS", "routing")
    payload, code = run(["harness", "run", "--adapter", "codegraph", "--root", str(tmp_path),
                         "--json"])
    assert code == 1 and payload["error"] == "adapter_unavailable"
