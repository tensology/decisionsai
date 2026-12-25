"""P14 tests: fleet-budgeted recursion scheduling (leases, probe cap, merge, auto-revert, cache)."""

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
    monkeypatch.setenv("DECISIONS_FLEET_LEASES", str(tmp_path / "leases.json"))
    monkeypatch.delenv("DECISIONS_HARNESS_FLEET", raising=False)
    monkeypatch.delenv("DECISIONS_HARNESS_PROBE_CONCURRENCY", raising=False)
    monkeypatch.delenv("DECISIONS_HARNESS_LIBRARY", raising=False)
    return tmp_path


def test_fleet_is_default_scheduler_when_workers_gt_one_and_kill_switch(tmp_path, monkeypatch):
    from distr.core.harness.schedule import run_sweep

    fleet = run_sweep(mode="parallel", k=2, workers=4, seed=42, root=tmp_path / "fleet")
    assert fleet["ok"] and fleet["scheduler"] == "fleet"
    assert fleet["fleet"]["leases_acquired"] >= 4
    assert fleet["fleet"]["conflicts"] == 0 and fleet["fleet"]["auto_reverted"] == 0
    assert fleet["ledger_totals"]["R"] == fleet["ledger_totals"]["expected_R"] == 64
    assert fleet["ledger_totals"]["P"] == fleet["ledger_totals"]["expected_P"] == 48
    assert fleet["run_marks"] == 64

    serial = run_sweep(mode="parallel", k=2, workers=1, seed=42, root=tmp_path / "serial")
    assert serial["scheduler"] == "threadpool" and serial["fleet"]["leases_acquired"] == 0
    assert serial["score_matrix"] == fleet["score_matrix"]

    # rerun same root: task-level run mark cache reused, all ledger rollouts cached
    cached = run_sweep(mode="parallel", k=2, workers=4, seed=42, root=tmp_path / "fleet")
    assert cached["scheduler"] == "fleet"
    assert cached["score_matrix"] == fleet["score_matrix"]
    for row in cached["rows"]:
        assert row["cached_rollouts"] == row["ledger"]["R"] == 8

    # kill switch falls back to threadpool scheduler
    monkeypatch.setenv("DECISIONS_HARNESS_FLEET", "0")
    fallback = run_sweep(mode="parallel", k=2, workers=4, seed=42, root=tmp_path / "fallback")
    assert fallback["scheduler"] == "threadpool"
    assert fallback["fleet"]["leases_acquired"] == 0
    assert fallback["score_matrix"] == fleet["score_matrix"]


def test_merge_dedupes_conflicts_and_auto_reverts_regressions():
    from distr.core.harness.fleet_sweep import merge_sweep_rows

    def row(adapter, task, before, after, r=4, p=3, domain="d1"):
        return {"adapter": adapter, "task_id": task, "domain": domain, "ok": True,
                "score_before": before, "score_after": after,
                "ledger": {"R": r, "P": p, "expected_R": r, "expected_P": p},
                "runmarks": r}

    rows = {
        "d1": [row("a", "t1", 0.0, 1.0), row("a", "t2", 1.0, 0.0)],  # t2 regressed
        "d2": [row("a", "t1", 0.0, 0.5, domain="d2"), row("b", "t3", 0.0, 1.0)],
        "d3": [row("b", "t4", 0.0, 1.0), row("b", "t5", 0.0, 1.0)],
        "d4": [row("b", "t4", 0.0, 1.0)],  # identical duplicate (no conflict)
    }
    merged = merge_sweep_rows(["d1", "d2", "d3", "d4"], rows)
    assert len(merged["reverted"]) == 1 and merged["reverted"][0]["task_id"] == "t2"
    assert merged["conflicts"] and merged["conflicts"][0]["key"] == ["a", "t1"]
    # identical duplicate t4 kept once without conflict
    t4 = [r for r in merged["rows"] if r["task_id"] == "t4"]
    assert len(t4) == 1
    assert all(r["task_id"] != "t2" for r in merged["rows"])
    assert merged["ledger_totals"]["R"] == 4 * len(merged["rows"])


def test_fleet_throughput_and_cached_rerun(tmp_path):
    from distr.core.harness.recursion import RunView, Task
    from distr.core.harness.schedule import run_sweep

    class SlowAdapter:
        name = "slow"

        def __init__(self):
            self._tasks = [Task(task_id=f"slow-{i}", domain=f"domain-{i}",
                                prompt=f"slow task {i}") for i in range(4)]

        def tasks(self):
            return list(self._tasks)

        def execute(self, task, harness, run_dir):
            time.sleep(0.02)
            trace = {"flag": bool((harness.get("tool_guidance") or {}).get("normalize_queries"))}
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / "trace.json").write_text(json.dumps(trace), encoding="utf-8")
            return RunView(label=run_dir.name, run_dir=run_dir, ok=True, delivered=True, trace=trace)

        def grade(self, task, view):
            return bool((view.trace or {}).get("flag"))

        def propose(self, role, task, base, traces):
            if role == "invariant":
                return {"accept": True, "edits": {"tool_guidance.normalize_queries": True},
                        "why": "trace flag off"}
            return {"accept": False, "edits": {}, "why": "none"}

    adapter = SlowAdapter()
    t0 = time.perf_counter()
    serial = run_sweep(adapters={"slow": adapter}, mode="parallel", k=2, workers=1, seed=7,
                       root=tmp_path / "serial")
    serial_s = time.perf_counter() - t0
    t0 = time.perf_counter()
    fleet = run_sweep(adapters={"slow": adapter}, mode="parallel", k=2, workers=4, seed=7,
                      root=tmp_path / "fleet")
    fleet_s = time.perf_counter() - t0
    assert serial["ok"] and fleet["ok"] and fleet["scheduler"] == "fleet"
    assert fleet["score_matrix"] == serial["score_matrix"]
    assert fleet["ledger_totals"]["R"] == 32 and fleet["ledger_totals"]["P"] == 24
    # >= 2x throughput versus serial workers=1
    assert serial_s / fleet_s >= 2.0, (serial_s, fleet_s)
    # rerun all cached: no probe work, all rollouts cached
    t0 = time.perf_counter()
    cached = run_sweep(adapters={"slow": adapter}, mode="parallel", k=2, workers=4, seed=7,
                       root=tmp_path / "fleet")
    cached_s = time.perf_counter() - t0
    assert cached["ok"] and cached["score_matrix"] == fleet["score_matrix"]
    total_r = sum(int(r["ledger"]["R"]) for r in cached["rows"])
    cached_r = sum(int(r.get("cached_rollouts") or 0) for r in cached["rows"])
    assert cached_r == total_r == 32
    assert cached_s < fleet_s * 0.5, (cached_s, fleet_s)


def test_probe_concurrency_cap_respected(tmp_path, monkeypatch):
    from distr.core.harness.schedule import run_sweep

    monkeypatch.setenv("DECISIONS_HARNESS_PROBE_CONCURRENCY", "2")
    result = run_sweep(mode="parallel", k=1, workers=4, seed=42, root=tmp_path / "capped")
    assert result["scheduler"] == "fleet"
    assert result["fleet"]["probe_concurrency"] == 2
    assert result["fleet"]["leases_acquired"] >= 4


def test_cli_sweep_domains_and_fleet_dry_run(tmp_path):
    from distr.core.cli import run

    payload, code = run(["harness", "sweep", "--adapter", "all",
                         "--domains", "code-review,code-graph,proof,design",
                         "--k", "8", "--workers", "4", "--seed", "42", "--dry-run", "--json"])
    assert code == 0 and payload["dry_run"] is True
    assert payload["domains"] == ["code-review", "code-graph", "proof", "design"]
    assert payload["budget"]["R"] == 4 * 8 * 6
