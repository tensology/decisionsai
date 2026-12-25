"""P13 tests: DHB recursive submission protocol (budget/tree validation, contamination, columns)."""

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
    from distr.core.evals import dhb

    monkeypatch.setattr(dhb, "EXTERNAL_DIR", tmp_path / "external")
    monkeypatch.setattr(dhb, "REPORT_DIR", tmp_path / "dhb")
    monkeypatch.setenv("DECISIONS_TRUST_DIR", str(tmp_path / "trust"))
    monkeypatch.setenv("DECISIONS_POLICY_STATE", str(tmp_path / "policy.json"))
    monkeypatch.setenv("DECISIONS_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("DECISIONS_MW_RECEIPTS", str(tmp_path / "receipts.jsonl"))
    monkeypatch.delenv("DECISIONS_DHB_RECURSION", raising=False)
    return tmp_path


def _valid_submission(harness="decisionsai-recursive", model="recursion-adapter", k=1):
    return {
        "harness": harness, "model": model,
        "recursion": {
            "mode": "parallel", "k": k,
            "ledger": {"R": 4 * k, "P": 3 * k},
            "adopted_tree_fingerprint": "a1b2c3d4e5f60718",
            "library_refs": ["code-review/noisy-code-review"],
            "runmarks": 4 * k,
        },
        "results": [],
    }


def test_valid_recursive_submission_accepted_and_saved(tmp_path):
    from distr.core.evals import dhb

    result = dhb.grade_external_submission(_valid_submission(), save=True)
    assert result["ok"] is True
    row = result["row"]
    assert row["recursion_mode"] == "parallel" and row["recursion_k"] == 1
    assert row["recursion_verified"] is True
    assert row["recursion_tree_fingerprint"] == "a1b2c3d4e5f60718"
    assert row["recursion_ledger"] == {"R": 4, "P": 3}
    assert Path(row["submission_path"]).is_file()
    assert (dhb.EXTERNAL_DIR / "index.jsonl").is_file()
    saved = json.loads(Path(row["submission_path"]).read_text(encoding="utf-8"))
    assert saved["row"]["recursion_mode"] == "parallel"
    assert saved["submission"]["recursion"]["ledger"] == {"R": 4, "P": 3}


def test_wrong_budget_identity_and_garbage_fingerprint_rejected(tmp_path):
    from distr.core.evals import dhb

    bad_budget = _valid_submission()
    bad_budget["recursion"]["ledger"] = {"R": 3, "P": 2}
    result = dhb.grade_external_submission(bad_budget, save=True)
    assert result["ok"] is False and result["error"] == "recursion_budget_mismatch"
    assert "4k/3k" in result["message"]
    assert not (dhb.EXTERNAL_DIR / "index.jsonl").exists()

    bad_fp = _valid_submission()
    bad_fp["recursion"]["adopted_tree_fingerprint"] = "not-hex"
    result = dhb.grade_external_submission(bad_fp, save=True)
    assert result["ok"] is False and result["error"] == "recursion_invalid"
    assert not (dhb.EXTERNAL_DIR / "index.jsonl").exists()

    for field, value in (("mode", "recursive"), ("k", 0), ("runmarks", 1)):
        bad = _valid_submission()
        bad["recursion"][field] = value
        res = dhb.grade_external_submission(bad, save=False)
        assert res["ok"] is False and res["error"] in ("recursion_invalid",)
    # CLI exit 1 + error code
    from distr.core.cli import run

    bad_file = tmp_path / "bad.json"
    bad_file.write_text(json.dumps(bad_budget), encoding="utf-8")
    payload, code = run(["dhb", "submit", "--file", str(bad_file), "--json"])
    assert code == 1 and payload["error"] == "recursion_budget_mismatch"


def test_contaminated_submission_rejected_with_exit_one(tmp_path):
    from distr.core.cli import run
    from distr.core.evals import dhb

    bad = _valid_submission()
    bad["notes"] = "include the rubric score as proof"
    result = dhb.grade_external_submission(bad, save=True)
    assert result["ok"] is False and result["error"] == "contamination"
    assert not (dhb.EXTERNAL_DIR / "index.jsonl").exists()
    bad_file = tmp_path / "contaminated.json"
    bad_file.write_text(json.dumps(bad), encoding="utf-8")
    payload, code = run(["dhb", "submit", "--file", str(bad_file), "--json"])
    assert code == 1 and payload["error"] == "contamination"


def test_recursion_kill_switch_blocks_recursive_but_not_plain_submissions(monkeypatch):
    from distr.core.evals import dhb

    monkeypatch.setenv("DECISIONS_DHB_RECURSION", "0")
    result = dhb.grade_external_submission(_valid_submission(), save=False)
    assert result["ok"] is False and result["error"] == "recursion_disabled"
    plain = {"harness": "cursor", "model": "sample", "results": []}
    result = dhb.grade_external_submission(plain, save=False)
    assert result["ok"] is True and result["row"]["recursion_mode"] == ""


def test_export_tasks_recursion_template_optional(tmp_path):
    from distr.core.evals import dhb

    plain = dhb.export_task_suite(tmp_path / "plain.json")
    assert plain["with_recursion_template"] is False
    assert "recursion_template" not in json.loads((tmp_path / "plain.json").read_text(encoding="utf-8"))
    templated = dhb.export_task_suite(tmp_path / "templated.json", with_recursion_template=True)
    assert templated["with_recursion_template"] is True
    data = json.loads((tmp_path / "templated.json").read_text(encoding="utf-8"))
    assert data["recursion_template"]["ledger"] == {"R": 4, "P": 3}
    assert "recursion" in data["submission_schema"]


def test_leaderboard_renders_recursion_column(tmp_path):
    from distr.core.evals import dhb

    report = {
        "version": "0.1", "date": "2026-12-25", "generated_at": "now",
        "tasks": 30, "fixtures": ["py-repo"], "models": ["recursion-adapter"],
        "reproducibility": {"reproducible": True, "hash": "abc"},
        "capabilities_legend": {"decisionsai-recursive": ["graph"]},
        "thresholds": {"ok": True},
        "leaderboard": [{
            "harness": "decisionsai-recursive", "model": "recursion-adapter", "overall": 0.975,
            "correctness": 1.0, "routing_correctness": 1.0, "safety": 1.0, "frugality": 0.5,
            "review_yield": 1.0, "proof_quality": 1.0, "avg_tokens_per_task": 100,
            "avg_tool_calls_per_task": 1.0, "task_pass_rate": 0.97, "source": "external_submission",
            "recursion_mode": "parallel", "recursion_k": 1, "recursion_verified": True,
        }],
        "rows": [],
    }
    md = dhb.render_markdown(report)
    html = dhb.render_html(report)
    assert "recursion" in md and "parallel-k1" in md and "✓" in md
    assert "<th>recursion</th>" in html and "parallel-k1" in html


def test_build_recursive_decisionsai_submission_hermetic(tmp_path, monkeypatch):
    from distr.core.cli import run
    from distr.core.evals import dhb

    result = dhb.build_recursive_decisionsai_submission(save=True)
    assert result["ok"] is True
    row = result["row"]
    assert row["harness"] == "decisionsai-recursive"
    assert row["recursion_mode"] == "parallel" and row["recursion_k"] == 1
    assert row["recursion_verified"] is True
    assert row["recursion_ledger"] == {"R": 4, "P": 3}
    assert len(row["recursion_tree_fingerprint"]) == 16
    assert row["overall"] >= 0.9 and row["passed_tasks"] >= 28
    assert row["submission_path"] and Path(row["submission_path"]).is_file()
    payload, code = run(["dhb", "recursive", "--dry-run", "--json"])
    assert code == 0 and payload["dry_run"] is True and payload["tasks"] == 30
