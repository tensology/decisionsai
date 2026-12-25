"""Phase 5 tests: behavioural eval suite, mutation-testing the gates, prompt optimiser."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

GATING = ("frugal_reads", "tool_output_budget", "subagent_isolation", "propose_confirm_token",
          "policy_tier_precedence")


def _run_eval(eval_id: str) -> dict:
    from distr.core.evals.behaviour import EVAL_BY_ID, run_eval

    return run_eval(EVAL_BY_ID[eval_id])


def test_behaviour_suite_is_green_with_seed_coverage():
    from distr.core.evals.behaviour import EVALS, run_behaviour_suite

    report = run_behaviour_suite()
    totals = report["totals"]
    assert totals["total"] >= 45, totals
    assert totals["executed"] >= 45, totals
    assert totals["failed"] == 0, [o["id"] for o in report["evals"] if not o["passed"]]
    assert totals["gating_total"] == len(GATING)
    assert totals["gating_passed"] == totals["gating_total"]
    assert totals["pending"] == 0
    assert report["passed"] is True
    ids = {e.id for e in EVALS}
    for required in ("frugal_reads", "frugal_search", "answer_vs_act", "ask_user", "plan_mode",
                     "shell_command_safety", "tool_output_masking", "tool_output_budget",
                     "prompt_injection_mcp", "provenance_attribution", "concurrency_safety",
                     "subagent_isolation", "subtask_delegation", "skill_extraction", "memory_contract",
                     "auto_memory_modes", "sandbox_recovery", "propose_confirm_token",
                     "policy_tier_precedence", "design_lint_gate", "drift_report_shape", "revert_by_track"):
        assert required in ids, required
    for gating in GATING:
        spec = next(e for e in EVALS if e.id == gating)
        assert spec.gating is True
    assert report["efficiency"]["over_budget_evals"] == 0
    assert report["efficiency"]["efficiency_score"] == 1.0
    assert report["efficiency"]["tool_calls"] > 0 and report["efficiency"]["bytes"] > 0


def test_efficiency_grading_penalises_over_budget():
    from distr.core.evals.efficiency import Trace, grade_efficiency

    trace = Trace()
    trace.record_manual("demo", payload={"x": "y" * 500}, duration_ms=10)
    ok = grade_efficiency(trace, max_calls=1, max_bytes=2000)
    tight = grade_efficiency(trace, max_calls=0, max_bytes=50)
    assert ok["within_budget"] is True and ok["score"] == 1.0
    assert tight["within_budget"] is False and tight["score"] < 1.0
    assert len(tight["over_budget"]) == 2


# ------------------------------------------------------------------ mutation tests (evals must catch regressions)


def test_frugal_reads_gate_catches_empty_explore(monkeypatch):
    from distr.core.codegraph import query as q

    monkeypatch.setattr(q, "explore", lambda *a, **k: {"resolved": [], "source": []})
    outcome = _run_eval("frugal_reads")
    assert outcome["passed"] is False and not outcome["pending"]
    assert outcome["failures"]


def test_tool_output_budget_gate_catches_disabled_clipping(monkeypatch):
    from distr.core.agent.middleware import clip_output as clip_mod

    monkeypatch.setattr(clip_mod.ClipOutput, "post", lambda self, ctx, result: result)
    outcome = _run_eval("tool_output_budget")
    assert outcome["passed"] is False
    assert any("budget exceeded" in f for f in outcome["failures"])


def test_subagent_isolation_gate_catches_permissive_guard(monkeypatch):
    from distr.core.workflow import goldfish

    monkeypatch.setattr(goldfish, "ensure_isolated_reviewers", lambda *a, **k: {"isolated": True, "reviewers": []})
    outcome = _run_eval("subagent_isolation")
    assert outcome["passed"] is False and not outcome["pending"]
    assert outcome["failures"]


def test_propose_confirm_gate_catches_replay_acceptance(monkeypatch):
    from distr.core.trust import propose_confirm as pc

    real_confirm = pc.confirm

    def non_consuming(token_id, **kwargs):
        record = real_confirm(token_id, **kwargs)
        # simulate the regression: token is not actually marked as used
        path = pc._state_path()
        state = pc._load_state(path)
        if token_id in (state.get("tokens") or {}):
            state["tokens"][token_id]["used_at"] = None
            unsigned = {k: v for k, v in state["tokens"][token_id].items() if k != "signature"}
            state["tokens"][token_id]["signature"] = pc._sign(
                json.dumps(unsigned, sort_keys=True, separators=(",", ":"), default=str))
            pc._save_state(path, state)
        return record

    monkeypatch.setattr(pc, "confirm", non_consuming)
    outcome = _run_eval("propose_confirm_token")
    assert outcome["passed"] is False
    assert any("replay accepted" in f for f in outcome["failures"])


def test_policy_tier_precedence_gate_catches_inverted_bands(monkeypatch):
    from distr.core.trust import policy_engine as pe

    monkeypatch.setattr(pe, "TIER_BANDS", {"default": 5.0, "extension": 4.0, "workspace": 3.0,
                                           "user": 2.0, "admin": 1.0})
    outcome = _run_eval("policy_tier_precedence")
    assert outcome["passed"] is False


def test_secret_redaction_eval_catches_missing_redaction(monkeypatch):
    from distr.core.agent.middleware import redact_secrets as rs

    monkeypatch.setattr(rs, "redact_secrets", lambda text: text)
    outcome = _run_eval("tool_output_masking")
    assert outcome["passed"] is False
    assert any("token leaked" in f for f in outcome["failures"])


# ------------------------------------------------------------------ prompt optimiser


def _load_optimizer():
    spec = importlib.util.spec_from_file_location("optimize_prompts", ROOT / "scripts" / "optimize_prompts.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_prompt_optimizer_improves_rubric_and_applies_to_copy(tmp_path):
    import yaml

    opt = _load_optimizer()
    target = tmp_path / "94-prompts.yaml"
    target.write_text((ROOT / "tools" / "registry" / "94-prompts.yaml").read_text(encoding="utf-8"),
                      encoding="utf-8")
    # reset to the pre-optimisation templates from the backup if available, else use current
    backup = ROOT / "db" / "prompt_optimizer_backup" / "94-prompts.pre-opt.yaml"
    if backup.is_file():
        target.write_text(backup.read_text(encoding="utf-8"), encoding="utf-8")

    baseline_templates = opt._load_templates(target)
    results = {name: opt.optimize_prompt(name, baseline_templates[name]) for name in opt.RUBRICS if name in baseline_templates}
    assert len(results) == 5
    improved = [name for name, r in results.items() if r["improved"]]
    assert improved, "optimizer produced no measurable improvement"
    assert all(r["best"]["score"] >= r["baseline"]["score"] for r in results.values())

    state = tmp_path / "state.json"
    report = tmp_path / "report.json"
    rc = opt.main(["--registry", str(target), "--state", str(state), "--report", str(report), "--json"])
    assert rc == 0
    report_data = json.loads(report.read_text(encoding="utf-8"))
    assert report_data["improved_count"] >= 1
    assert report_data["applied"], "winners were not applied to the copy"

    docs = [d for d in yaml.safe_load_all(target.read_text(encoding="utf-8")) if isinstance(d, dict) and d.get("kind") == "prompt"]
    assert len(docs) == 5
    state_data = json.loads(state.read_text(encoding="utf-8"))
    for name, entry in state_data["prompts"].items():
        assert entry["best_score"] >= entry["baseline_score"]
        assert entry["best_template"]


def test_nightly_runner_combines_suites(tmp_path):
    spec = importlib.util.spec_from_file_location("nightly_evals", ROOT / "scripts" / "nightly_evals.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    out = tmp_path / "nightly.json"
    rc = module.main(["--json", "--out", str(out)])
    assert rc == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["suite"] == "nightly" and data["passed"] is True
    for key in ("behaviour", "skills_eval", "scorecard", "thresholds"):
        assert key in data
    assert data["thresholds"]["behaviour_passed"] is True
    assert data["thresholds"]["skills_eval_passed"] is True
    assert data["behaviour"]["totals"]["gating_passed"] == data["behaviour"]["totals"]["gating_total"]
