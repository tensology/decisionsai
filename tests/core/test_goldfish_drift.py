"""Phase 6 tests: Goldfish staged review gate + drift engine + personas + skill."""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

FIXTURE_PY = ROOT / "tests" / "fixtures" / "codegraph" / "py-repo"


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("DECISIONS_TRUST_DIR", str(tmp_path / "trust"))
    monkeypatch.setenv("DECISIONS_CODEGRAPH_DB", str(tmp_path / "graph.sqlite"))
    return tmp_path


def _indexed_repo(tmp_path: Path) -> Path:
    from distr.core.codegraph.indexer import index_workspace

    repo = tmp_path / "repo"
    shutil.copytree(FIXTURE_PY, repo)
    (repo / ".decisions").mkdir(exist_ok=True)
    (repo / ".decisions" / "graph.json").write_text(json.dumps({"enabled": True}), encoding="utf-8")
    index_workspace(repo, full=True)
    return repo


def _seed_drift_docs(repo: Path) -> list[dict]:
    docs = repo / "docs"
    docs.mkdir(exist_ok=True)
    (docs / "spec.md").write_text(
        "# Order flow spec\n\n## Overview\nOrder placement goes through `app/service.py` at "
        "`app/service.py:20`, calling `place_order`.\n\nIt also depends on `app/ghost.py` and "
        "`calculate_tax` and old line `app/service.py:9999`.\n\n## Acceptance\n- `place_order` "
        "returns a receipt\n\n## Risks\nMinor.\n", encoding="utf-8")
    (repo / "DESIGN.md").write_text(
        '---\nname: Heritage\ncolors:\n  primary: "#1a1c1e"\ntypography:\n  h1:\n'
        '    fontFamily: Public Sans\n---\n## Overview\nUses {colors.primary} for ink.\n\n'
        '## Components\nButton uses {colors.missing_token}.\n', encoding="utf-8")
    (repo / "design-system.html").write_text("<style>:root{--studio-ink:#1a1c1e}</style>", encoding="utf-8")
    tickets = repo / ".tickets"
    tickets.mkdir(exist_ok=True)
    (tickets / "ticket_1.md").write_text(
        "# Ticket 1\nstatus: done\nTouches `app/service.py` and `place_order`.\n", encoding="utf-8")
    return [{"id": "c1", "title": "Fix legacy flow", "description": "`legacy_handler` should handle it"}]


# ------------------------------------------------------------------ personas


def test_persona_library_has_nine_contracts():
    from distr.core.workflow.goldfish import persona_slugs, persona_path

    slugs = persona_slugs()
    assert slugs == ["codebase-details", "comprehension", "design-critic", "implementation-readiness",
                     "inventive-catalyst", "structural", "style", "synthesizer", "zoom-out"]
    for slug in slugs:
        text = persona_path(slug).read_text(encoding="utf-8")
        assert "Universal Goldfish rules" in text and "Read-only" in text and "Stateless" in text
        assert "severity" in text.lower()


# ------------------------------------------------------------------ goldfish review gate


def test_goldfish_review_refuses_without_subagents_and_writes_nothing(tmp_path):
    from distr.core.workflow.goldfish import REFUSAL_MESSAGE, ReviewRefused, run_goldfish_review

    artifact = tmp_path / "spec.md"
    artifact.write_text("# Spec\n\n## Overview\nDo a thing.\n\n## Acceptance criteria\n- ok\n", encoding="utf-8")
    out = tmp_path / "reports"
    reviewers = [
        {"reviewer_id": "r1", "session_id": "fresh-1", "reading_list": ["a.py"]},
        {"reviewer_id": "r2", "session_id": "fresh-2", "reading_list": ["b.md"]},
    ]
    with pytest.raises(ReviewRefused) as excinfo:
        run_goldfish_review(artifact, draft_session="draft", reviewers=reviewers, out_dir=out,
                            subagent_available=False)
    assert str(excinfo.value) == REFUSAL_MESSAGE
    assert "not a Goldfish review" in str(excinfo.value)
    assert not out.exists(), "a refused review must not write reports (no same-context fallback)"


def test_goldfish_review_runs_stages_records_receipt_and_isolated_reviewers(tmp_path):
    from distr.core.trust.receipts import load_receipts, verify_receipt_chain
    from distr.core.workflow.goldfish import run_goldfish_review

    artifact = tmp_path / "spec.md"
    artifact.write_text(
        "# Spec\n\n## Overview\nAdd order export.\n\nIt depends on `app/ghost.py`.\n\n"
        "TODO: define risks.\n\n## Acceptance criteria\n- exports CSV\n", encoding="utf-8")
    reviewers = [
        {"reviewer_id": "r1", "session_id": "fresh-1", "reading_list": ["app/service.py"]},
        {"reviewer_id": "r2", "session_id": "fresh-2", "reading_list": ["docs/spec.md"]},
    ]
    out = tmp_path / "reports"
    result = run_goldfish_review(artifact, draft_session="draft", reviewers=reviewers, out_dir=out,
                                 subagent_available=True, work_item_id="wi-6")
    assert result["refused"] is False and result["isolated"] is True
    assert result["reviewer_count"] == 2
    assert result["stages"] == ["zoom_out", "comprehension", "design_critique", "implementation_readiness"]
    assert len(result["stage_reports"]) == 8
    for report in result["stage_reports"]:
        path = Path(report)
        assert path.is_file()
        text = path.read_text(encoding="utf-8")
        assert "## Findings" in text and "## Checked" in text
    consolidated = Path(result["consolidated_path"]).read_text(encoding="utf-8")
    assert "reviewers: 2 isolated fresh-context reviewers" in consolidated
    # independent reviewers with different reading lists were recorded
    sessions = [r["session_id"] for r in result["reviewers"]]
    assert sessions == ["fresh-1", "fresh-2"]
    reading_lists = [tuple(r["reading_list"]) for r in result["reviewers"]]
    assert len(set(reading_lists)) == len(reading_lists)
    # deterministic reviewer found the referenced-but-missing file and the TODO risk
    findings_text = " ".join(str(f["message"]) for f in result["findings"])
    assert "app/ghost.py" in findings_text and "TBD/TODO" in findings_text

    assert result["receipt_id"]
    rows = [r for r in load_receipts(work_item_id="wi-6") if r.get("event") == "goldfish_review"]
    assert rows, "goldfish_review receipt missing"
    payload = rows[-1]["payload"]
    assert payload["reviewer_count"] == 2 and payload["isolated"] is True
    assert payload["stages"] == result["stages"]
    assert payload["report_path"] == result["consolidated_path"]
    assert payload["isolation_record"]["isolated"] is True
    assert verify_receipt_chain()["ok"] is True


def test_goldfish_review_rejects_non_isolated_reviewers_before_writing(tmp_path):
    from distr.core.workflow.goldfish import IsolationError, run_goldfish_review

    artifact = tmp_path / "spec.md"
    artifact.write_text("# Spec\n\n## Overview\nx\n", encoding="utf-8")
    out = tmp_path / "reports"
    for reviewers, label in (
        ([{"reviewer_id": "r1", "session_id": "draft"}, {"reviewer_id": "r2", "session_id": "fresh-2"}],
         "same-as-draft"),
        ([{"reviewer_id": "r1", "session_id": "fresh-1"}, {"reviewer_id": "r2", "session_id": "fresh-1"}],
         "duplicate-session"),
        ([{"reviewer_id": "r1", "session_id": "fresh-1", "reading_list": ["a"]},
          {"reviewer_id": "r2", "session_id": "fresh-2", "reading_list": ["a"]}], "identical-reading-lists"),
        ([{"reviewer_id": "r1", "session_id": "fresh-1"}], "single-reviewer"),
    ):
        with pytest.raises(IsolationError, match="."):
            run_goldfish_review(artifact, draft_session="draft", reviewers=reviewers, out_dir=out)
        assert not out.exists(), label


def test_goldfish_review_budget_cap_stops_and_reports(tmp_path):
    from distr.core.workflow.goldfish import BudgetExceeded, run_goldfish_review

    artifact = tmp_path / "spec.md"
    artifact.write_text("# Spec\n\n## Overview\nx\n\n## Acceptance criteria\n- ok\n", encoding="utf-8")
    reviewers = [
        {"reviewer_id": "r1", "session_id": "fresh-1"},
        {"reviewer_id": "r2", "session_id": "fresh-2"},
    ]
    out = tmp_path / "reports-cap"
    with pytest.raises(BudgetExceeded) as excinfo:
        run_goldfish_review(artifact, draft_session="draft", reviewers=reviewers, out_dir=out,
                            budget={"max_cost_usd": 0.05, "reviewer_cost_usd": 0.02})
    exc = excinfo.value
    assert exc.limit_usd == 0.05 and exc.spent_usd > exc.limit_usd
    stop_report = Path(exc.report_path)
    assert stop_report.is_file() and "budget cap exceeded" in stop_report.read_text(encoding="utf-8").lower()
    assert not Path(exc.report_path).name.startswith("spec_REVIEW")

    # mid-run stop: cap allows exactly one unit but not the whole run
    out_mid = tmp_path / "reports-mid"
    with pytest.raises(BudgetExceeded) as mid:
        run_goldfish_review(artifact, draft_session="draft", reviewers=reviewers, out_dir=out_mid,
                            budget={"max_cost_usd": 0.03, "reviewer_cost_usd": 0.02})
    assert mid.value.spent_usd > 0.03
    assert Path(mid.value.report_path).is_file()


# ------------------------------------------------------------------ drift engine


def test_drift_finds_exactly_five_planted_differences_with_zero_false_positives(tmp_path):
    from distr.core.workflow.drift import drift

    repo = _indexed_repo(tmp_path)
    cards = _seed_drift_docs(repo)
    created: list[dict] = []
    result = drift(repo, cards=cards,
                   card_creator=lambda _root, item: (created.append(item) or {"card_id": f"c-{len(created)}"}))
    assert result["count"] == 5
    assert result["counts"] == {"design_token_missing": 1, "missing_symbol_reference": 2,
                                "missing_file_reference": 1, "stale_line_reference": 1}
    found = {(i["kind"], i["location"]) for i in result["items"]}
    assert found == {
        ("missing_file_reference", "app/ghost.py"),
        ("missing_symbol_reference", "calculate_tax"),
        ("stale_line_reference", "app/service.py:9999"),
        ("design_token_missing", "{colors.missing_token}"),
        ("missing_symbol_reference", "legacy_handler"),
    }
    valid = {"{colors.primary}", "app/service.py:20", "place_order", "app/service.py"}
    assert all(i["location"] not in valid for i in result["items"])
    report = Path(result["report_path"])
    assert report.name.endswith("_DRIFT_REPORT.md") and len(report.name) == len("YYYY-MM-DD_DRIFT_REPORT.md")
    text = report.read_text(encoding="utf-8")
    assert "drift items: 5" in text
    for item in result["items"]:
        assert item["location"] in text
    assert result["cards_count"] == 5 and len(created) == 5


def test_drift_default_card_creator_dedupes_and_cli_json(tmp_path, monkeypatch):
    from distr.core.workflow.drift import drift

    repo = _indexed_repo(tmp_path)
    cards = _seed_drift_docs(repo)
    first = drift(repo, cards=cards, create_cards=True)
    assert first["cards_count"] == 5
    inbox = tmp_path / "trust" / "drift_cards.jsonl"
    assert inbox.is_file() and len(inbox.read_text(encoding="utf-8").splitlines()) == 5
    second = drift(repo, cards=cards, create_cards=True)
    assert second["count"] == 5
    assert second["cards_count"] == 0, "remediation cards must dedupe on re-run"
    assert len(inbox.read_text(encoding="utf-8").splitlines()) == 5
    assert any(c.get("deduped") for c in second["cards_created"])

    cards_path = tmp_path / "cards.json"
    cards_path.write_text(json.dumps({"cards": cards}), encoding="utf-8")
    from distr.core.workflow import drift as drift_mod

    import io
    from contextlib import redirect_stdout

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = drift_mod.main([str(repo), "--cards", str(cards_path), "--json", "--out-dir", str(tmp_path / "out")])
    assert rc == 0
    payload = json.loads(buf.getvalue())
    assert payload["count"] == 5
    assert Path(payload["report_path"]).parent == tmp_path / "out"


def test_drift_design_color_drift_and_unindexed_symbol_skip(tmp_path):
    from distr.core.workflow.drift import drift

    repo = tmp_path / "plain"
    shutil.copytree(FIXTURE_PY, repo)
    (repo / "DESIGN.md").write_text(
        '---\nname: X\ncolors:\n  primary: "#111111"\n---\n## Overview\nUses {colors.primary}.\n',
        encoding="utf-8")
    (repo / "design-system.html").write_text("<style>:root{--studio-ink:#222222}</style>", encoding="utf-8")
    (repo / "docs").mkdir()
    (repo / "docs" / "note.md").write_text("Mentions `not_in_any_graph` but the repo is unindexed.\n",
                                           encoding="utf-8")
    result = drift(repo)
    assert result["graph_indexed"] is False
    kinds = [i["kind"] for i in result["items"]]
    assert "design_color_drift" in kinds, result["items"]
    assert "missing_symbol_reference" not in kinds, "symbol checks must be skipped when unindexed"
    assert result["count"] == 1


def test_drift_skill_is_catalogued_with_contract_sections():
    from distr.core.skills.catalog import registry_entry_for

    row = registry_entry_for("decisions-drift-report")
    assert row is not None
    text = (ROOT / "skills" / "decisions-drift-report" / "SKILL.md").read_text(encoding="utf-8")
    assert "## Red Flags" in text and "## Verification" in text
    assert "_DRIFT_REPORT.md" in text
