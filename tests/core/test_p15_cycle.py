"""P15 tests: closed-loop self-improvement cycle (gate, rollback, history, nightly fold)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("DECISIONS_TRUST_DIR", str(tmp_path / "trust"))
    monkeypatch.setenv("DECISIONS_JUDGMENT_DIR", str(tmp_path / "judgment"))
    monkeypatch.setenv("DECISIONS_POLICY_STATE", str(tmp_path / "policy.json"))
    monkeypatch.setenv("DECISIONS_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("DECISIONS_MW_RECEIPTS", str(tmp_path / "receipts.jsonl"))
    monkeypatch.setenv("DECISIONS_CODEGRAPH_DB", str(tmp_path / "graph.sqlite"))
    monkeypatch.setenv("DECISIONS_SKILLS_FTS", str(tmp_path / "skills.sqlite"))
    monkeypatch.setenv("DECISIONS_FLEET_LEASES", str(tmp_path / "leases.json"))
    monkeypatch.delenv("DECISIONS_HARNESS_CYCLE", raising=False)
    monkeypatch.delenv("DECISIONS_HARNESS_FLEET", raising=False)
    return tmp_path


def _workspace(tmp_path):
    ws = tmp_path / "ws"
    skills = ws / "skills"
    (skills / "evals").mkdir(parents=True)
    (skills / "skills_registry.json").write_text(json.dumps([
        {"id": "solar-report", "name": "solar-report", "description": "Solar panels.",
         "path": "solar-report", "source": "native", "editable": True, "tags": [],
         "category": "test"},
    ]), encoding="utf-8")
    return ws


def _failure_case():
    return [{"id": "case-1", "source": "test", "kind": "positive",
             "skill": "solar-maintenance", "prompt": "draft a solar maintenance checklist",
             "top": [], "detail": "no skill matched"}]


def _pass_behaviour():
    return {"passed": True, "totals": {"passed": 2, "executed": 2, "failed": 0,
                                        "gating_passed": 1, "gating_total": 1, "pending": 0}}


def _fail_behaviour():
    return {"passed": False, "totals": {"passed": 1, "executed": 2, "failed": 1,
                                        "gating_passed": 0, "gating_total": 1, "pending": 0}}


def test_cycle_kill_switch_and_missing_workspace(tmp_path, monkeypatch):
    from distr.core.harness.cycle import run_cycle

    monkeypatch.setenv("DECISIONS_HARNESS_CYCLE", "0")
    ws = _workspace(tmp_path)
    res = run_cycle(ws)
    assert res["ok"] is True and res["skipped"] is True and res["reason"] == "cycle_disabled"
    assert not (ws / ".decisions" / "harness" / "cycles").exists()

    monkeypatch.delenv("DECISIONS_HARNESS_CYCLE")
    empty = tmp_path / "empty"
    empty.mkdir()
    res = run_cycle(empty)
    assert res["skipped"] is True and res["reason"] == "workspace_without_skills"


def test_cycle_seeded_improvement_accepted_with_history_and_steps(tmp_path, monkeypatch):
    from distr.core.harness import cycle

    monkeypatch.setattr(cycle, "run_behaviour_suite", lambda: _pass_behaviour())
    ws = _workspace(tmp_path)
    res = cycle.run_cycle(ws, failure_cases=_failure_case())
    assert res["ok"] is True and res["accepted"] is True
    assert res["skipped"] is False and res["promoted"] == 1
    assert res["rolled_back"] is False
    assert res["gates"] == {"skills_ok": True, "behaviour_ok": True, "dhb_ok": True,
                            "recursion_ok": True}
    # factory change actually landed in the temp workspace (auto-authored missing skill)
    registry = json.loads((ws / "skills" / "skills_registry.json").read_text(encoding="utf-8"))
    new_ids = [r.get("id") for r in registry if r.get("id") != "solar-report"]
    assert new_ids, "factory should have added a skill row"
    assert (ws / "skills" / new_ids[0] / "SKILL.md").is_file()
    # metrics table + steps
    assert res["before"]["skills"]["failures"] == 0
    assert res["after"]["skills"]["failures"] == 0
    assert res["steps"]["corpus"]["records"] is not None
    assert res["steps"]["factory"]["promoted"] == 1
    assert res["steps"]["factory"]["changes"][0]["proof_ok"] is True
    assert res["steps"]["recursion"]["tasks"] >= 4
    assert res["steps"]["recursion"]["regressions"] == 0
    # append-only history under .decisions/harness/cycles
    cycles_dir = ws / ".decisions" / "harness" / "cycles"
    assert (cycles_dir / "index.jsonl").is_file()
    record = json.loads((cycles_dir / f"{res['cycle_id']}.json").read_text(encoding="utf-8"))
    assert record["accepted"] is True and record["promoted"] == 1
    line = json.loads((cycles_dir / "index.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert line["cycle_id"] == res["cycle_id"] and line["accepted"] is True


def test_cycle_rejects_and_rolls_back_when_gate_fails(tmp_path, monkeypatch):
    from distr.core.harness import cycle

    reports = iter([_pass_behaviour(), _fail_behaviour()])
    monkeypatch.setattr(cycle, "run_behaviour_suite", lambda: next(reports))
    ws = _workspace(tmp_path)
    before_registry = (ws / "skills" / "skills_registry.json").read_text(encoding="utf-8")
    res = cycle.run_cycle(ws, failure_cases=_failure_case())
    assert res["ok"] is False and res["accepted"] is False
    assert res["rolled_back"] is True
    assert res["promoted"] == 0
    assert "behaviour_regressed" in res["rollback_reason"]
    assert res["gates"]["behaviour_ok"] is False
    # rolled back: new skill removed, registry restored exactly, history records reject
    assert not (ws / "skills" / "solar-maintenance").exists()
    assert (ws / "skills" / "skills_registry.json").read_text(encoding="utf-8") == before_registry
    line = json.loads((ws / ".decisions" / "harness" / "cycles" / "index.jsonl")
                      .read_text(encoding="utf-8").splitlines()[-1])
    assert line["accepted"] is False and line["rolled_back"] is True
    assert "behaviour_regressed" in line["reason"]


def test_nightly_ops_attaches_cycle_summary(tmp_path):
    from distr.core.ops.continuous import run_nightly_ops

    nightly = {"passed": True, "thresholds": {"behaviour_passed": True, "skills_eval_passed": True},
               "behaviour": {"totals": {"passed": 52, "executed": 52, "failed": 0, "gating_passed": 5,
                                        "gating_total": 5, "pending": 0}},
               "skills_eval": {"totals": {"positive_passed": 24, "positive_total": 24,
                                          "negative_passed": 34, "negative_total": 34},
                               "failures": []}}
    report = run_nightly_ops(tmp_path / "repo", nightly_report=nightly, write_evidence=False)
    assert "cycle" in report
    assert report["cycle"]["skipped"] is True
    assert report["cycle"]["reason"] in ("workspace_without_skills", "not_run")


def test_cli_ops_cycle_dry_run_and_skipped_workspace(tmp_path):
    from distr.core.cli import run

    payload, code = run(["ops", "cycle", "--dry-run", "--json"])
    assert code == 0 and payload["dry_run"] is True
    assert "factory_gate" in payload["would_run"]
    payload, code = run(["ops", "cycle", "--root", str(tmp_path / "noskills"), "--json"])
    assert code == 0 and payload["skipped"] is True
