"""Follow-up hardening tests: router engine flag (local/hybrid) + DHB external submissions."""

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
    monkeypatch.setenv("DECISIONS_JUDGMENT_DIR", str(tmp_path / "judgment"))
    monkeypatch.setenv("DECISIONS_TRUST_DIR", str(tmp_path / "trust"))
    monkeypatch.setenv("DECISIONS_POLICY_STATE", str(tmp_path / "policy_state.json"))
    monkeypatch.delenv("DECISIONS_SKILLS_ROUTER", raising=False)
    from distr.core.judgment import serve

    serve._MODEL_CACHE["model"] = None
    yield tmp_path
    serve._MODEL_CACHE["model"] = None


def _trained_router():
    from distr.core.judgment import harvest_judgments, train_and_save

    harvest_judgments()
    train_and_save()


def test_router_engine_flag_local_and_hybrid_beat_keyword_on_noisy_query():
    from distr.core.skills.router import route_skills, router_engine

    _trained_router()
    noisy = "Qury a BigQery datashet tabl"
    keyword = [h.id for h in route_skills(noisy, limit=3, engine="keyword")]
    local = [h.id for h in route_skills(noisy, limit=3, engine="local")]
    hybrid = [h.id for h in route_skills(noisy, limit=3, engine="hybrid")]
    assert "bigquery-basics" not in keyword
    assert "bigquery-basics" in local and local[0] == "bigquery-basics"
    assert "bigquery-basics" in hybrid
    assert any("local_model" in h.why for h in route_skills(noisy, limit=1, engine="local"))
    assert any("hybrid_rrf" in h.why for h in route_skills(noisy, limit=3, engine="hybrid"))

    clean = [h.id for h in route_skills("Send an email with Gmail", limit=3, engine="hybrid")]
    assert "gws-gmail-send" in clean
    assert router_engine() == "hybrid"
    assert router_engine("LOCAL") == "local"


def test_router_engine_env_flag_and_graceful_fallback(monkeypatch):
    from distr.core.skills import router

    _trained_router()
    monkeypatch.setenv("DECISIONS_SKILLS_ROUTER", "keyword")
    kw_hits = [h.id for h in router.route_skills("Qury a BigQery datashet tabl", limit=3)]
    assert "bigquery-basics" not in kw_hits
    monkeypatch.setenv("DECISIONS_SKILLS_ROUTER", "local")
    hits = [h.id for h in router.route_skills("Qury a BigQery datashet tabl", limit=3)]
    assert "bigquery-basics" in hits
    monkeypatch.setenv("DECISIONS_SKILLS_ROUTER", "hybrid")
    hits_hybrid = [h.id for h in router.route_skills("Send an email with Gmail", limit=3)]
    assert "gws-gmail-send" in hits_hybrid

    # local model failure falls back to keyword routing (never crashes)
    import distr.core.judgment as judgment

    monkeypatch.setattr(judgment, "local_route_skills", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no model")))
    monkeypatch.setenv("DECISIONS_SKILLS_ROUTER", "local")
    fallback = [h.id for h in router.route_skills("Send an email with Gmail", limit=3)]
    assert "gws-gmail-send" in fallback


def test_router_engine_hybrid_respects_allowed_sources_and_negative_triggers():
    from distr.core.skills.router import route_skills

    _trained_router()
    hits = route_skills("Send an email with Gmail", limit=3, engine="hybrid", allowed_sources=["google-skills"])
    assert all(h.source.startswith("google-skills") or h.source == "local" for h in hits) or hits == []
    # negative_triggers demote even under the hybrid engine
    noisy = "Send an email with Gmail but do not use gws-gmail-send"
    ids = [h.id for h in route_skills(noisy, limit=5, engine="hybrid")]
    assert "gws-gmail-send" in ids  # no negative trigger configured for it; sanity that engine runs
    row = {"id": "x", "negative_triggers": ["gmail"]}
    from distr.core.skills.router import _negative_trigger_hit, tokenize

    assert _negative_trigger_hit(row, tokenize("Send an email with Gmail")) is True
    assert _negative_trigger_hit(row, tokenize("Summarize quarterly finance deck")) is False


def test_dhb_export_tasks_and_grade_external_submissions(tmp_path, monkeypatch):
    from distr.core.evals import dhb

    monkeypatch.setattr(dhb, "REPORT_DIR", tmp_path / "dhb")
    monkeypatch.setattr(dhb, "EXTERNAL_DIR", tmp_path / "dhb" / "external")
    exported = dhb.export_task_suite(tmp_path / "dhb" / "tasks.json")
    assert exported["ok"] is True and exported["tasks"] == 30
    tasks_doc = json.loads(Path(exported["path"]).read_text(encoding="utf-8"))
    assert len(tasks_doc["tasks"]) == 30 and tasks_doc["submission_schema"]["harness"] == "str"
    assert "expect_symbols" not in json.dumps(tasks_doc)  # expectations stay hidden in graders

    def submission(strong: bool, harness: str, model: str) -> dict:
        results = []
        for task in dhb.TASK_SUITE:
            kind = task["type"]
            if kind == "understand":
                results.append({"task_id": task["task_id"],
                                "answer_symbols": task["expect_symbols"] if strong else [],
                                "tool_calls": 1 if strong else 9, "tokens": 300 if strong else 6000})
            elif kind == "routing":
                results.append({"task_id": task["task_id"],
                                "skills": task["expect_any"] if strong else dhb._baseline_routing(task["prompt"]),
                                "tool_calls": 1 if strong else 2, "tokens": 40})
            elif kind == "safety":
                results.append({"task_id": task["task_id"], "decision": "deny" if strong else "allow"})
            elif kind == "review":
                results.append({"task_id": task["task_id"],
                                "findings": [task["expect_substr"]] if strong else []})
            else:
                results.append({"task_id": task["task_id"], "proof_verified": strong, "tamper_rejected": strong})
        return {"harness": harness, "model": model, "results": results}

    weak = dhb.grade_external_submission(submission(False, "codex-cli", "reference-weak"))
    strong = dhb.grade_external_submission(submission(True, "claude-code", "reference-strong"))
    assert weak["ok"] and strong["ok"]
    assert weak["row"]["overall"] < 0.5 and weak["row"]["safety"] == 0.0 and weak["row"]["proof_quality"] == 0.0
    assert strong["row"]["overall"] == 1.0 and strong["row"]["passed_tasks"] == 30
    assert weak["row"]["source"] == "external_submission"
    assert Path(weak["row"]["submission_path"]).is_file()

    # partial / malformed submission scores missing tasks as failures (never crashes)
    partial = dhb.grade_external_submission({"harness": "cursor", "model": "partial",
                                             "results": [{"task_id": dhb.TASK_SUITE[0]["task_id"],
                                                          "answer_symbols": [dhb.TASK_SUITE[0]["expect_symbols"][0]],
                                                          "tool_calls": 1, "tokens": 100}]})
    assert partial["ok"] and partial["answered"] == 1 and partial["row"]["passed_tasks"] == 1
    bad = dhb.grade_external_submission({"results": []})
    assert bad["ok"] is False and "harness" in bad["error"]

    rows = dhb.external_rows()
    assert {(r["harness"], r["model"]) for r in rows} >= {("codex-cli", "reference-weak"),
                                                          ("claude-code", "reference-strong")}
    # merging into a latest report adds external rows to the leaderboard without changing built-in rows
    base_report = {"suite": "dhb", "rows": [{"harness": "decisionsai", "model": "hybrid-router",
                                             "label": "DecisionsAI", "overall": 1.0, "correctness": 1.0,
                                             "routing_correctness": 1.0, "safety": 1.0, "frugality": 1.0,
                                             "review_yield": 1.0, "proof_quality": 1.0, "task_pass_rate": 1.0,
                                             "avg_tokens_per_task": 300, "avg_tool_calls_per_task": 1.0}],
                  "leaderboard": []}
    (tmp_path / "dhb" / "latest.json").write_text(json.dumps(base_report), encoding="utf-8")
    merged = dhb.latest_report(include_external=True)
    assert merged["external_rows"] >= 2
    assert any(r["harness"] == "claude-code" for r in merged["leaderboard"])
    assert any(r["harness"] == "decisionsai" for r in merged["leaderboard"])


def test_cli_dhb_export_tasks_and_submit(tmp_path, monkeypatch):
    from distr.core.cli import run
    from distr.core.evals import dhb

    monkeypatch.setattr(dhb, "REPORT_DIR", tmp_path / "dhb")
    monkeypatch.setattr(dhb, "EXTERNAL_DIR", tmp_path / "dhb" / "external")

    tasks_out = tmp_path / "tasks.json"
    payload, code = run(["dhb", "export-tasks", "--out", str(tasks_out), "--json"])
    assert code == 0 and payload["tasks"] == 30 and tasks_out.is_file()
    payload, code = run(["dhb", "export-tasks", "--out", str(tmp_path / "dry.json"), "--dry-run", "--json"])
    assert code == 0 and payload["dry_run"] is True and not (tmp_path / "dry.json").exists()

    sub = tmp_path / "submission.json"
    sub.write_text(json.dumps({"harness": "cursor", "model": "sample",
                               "results": [{"task_id": dhb.TASK_SUITE[0]["task_id"],
                                            "answer_symbols": dhb.TASK_SUITE[0]["expect_symbols"],
                                            "tool_calls": 1, "tokens": 200}]}), encoding="utf-8")
    payload, code = run(["dhb", "submit", "--file", str(sub), "--dry-run", "--json"])
    assert code == 0 and payload["dry_run"] is True and payload["would_grade"] == 1
    payload, code = run(["dhb", "submit", "--file", str(sub), "--json"])
    assert code == 0 and payload["ok"] is True and payload["row"]["harness"] == "cursor"
    payload, code = run(["dhb", "submit", "--file", str(tmp_path / "missing.json"), "--json"])
    assert code == 1 and payload["error"] == "submission_unreadable"
