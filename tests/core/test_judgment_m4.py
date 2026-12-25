"""M4 tests: judgment corpus privacy/consent, harvest, local router training + benchmark, CLI."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture(autouse=True)
def _judgment_env(tmp_path, monkeypatch):
    monkeypatch.setenv("DECISIONS_JUDGMENT_DIR", str(tmp_path / "judgment"))
    monkeypatch.setenv("DECISIONS_TRUST_DIR", str(tmp_path / "trust"))
    from distr.core.judgment import serve

    serve._MODEL_CACHE["model"] = None
    yield tmp_path
    serve._MODEL_CACHE["model"] = None


def test_record_stores_no_raw_text_or_pii_and_strips_raw_evidence_keys():
    from distr.core.judgment.corpus import corpus_path, load_corpus, record_judgment

    prompt = "Email bob@example.com with key sk-abcdefghijklmnopqrstuvwxyz and phone 0825551234"
    record = record_judgment(kind="skill_route", text_context=prompt, decision="gws-gmail-send",
                             evidence={"source": "test", "text": "RAW PROMPT LEAK", "raw_prompt": prompt,
                                       "detail": "ok"},
                             outcome="correct", model="local_nb", cost_usd=0.0)
    allowed_keys = {"schema", "record_id", "created_at", "kind", "context_digest", "features",
                    "decision", "evidence", "outcome", "model", "cost_usd", "consent"}
    assert set(record) <= allowed_keys
    assert record["consent"] == "local_only"
    assert record["context_digest"] and record["features"]
    assert all(k.startswith(("w:", "c:")) for k in record["features"])
    assert record["evidence"] == {"source": "test", "detail": "ok"}
    raw = corpus_path().read_text(encoding="utf-8")
    assert "Send an email" not in raw and "bob@example.com" not in raw
    assert "0825551234" not in raw and "RAW PROMPT LEAK" not in raw
    assert not re.search(r"sk-[A-Za-z0-9_\-]{16,}", raw)
    assert '"kind":"skill_route"' in raw
    assert len(load_corpus(kind="skill_route")) == 1

    with pytest.raises(ValueError):
        record_judgment(kind="", decision="x")
    with pytest.raises(ValueError):
        record_judgment(kind="k", decision="x", consent="public")


def test_export_consent_gate_and_stats():
    from distr.core.judgment.corpus import corpus_stats, export_corpus, record_judgment

    record_judgment(kind="triage_lane", text_context="Tell me a story", decision="conversation",
                    outcome="correct", model="rules")
    record_judgment(kind="accept_reject", text_context="accepted change", decision="accepted",
                    outcome="accepted", consent="export_allowed")
    stats = corpus_stats()
    assert stats["records"] == 2
    assert stats["consent"] == {"export_allowed": 1, "local_only": 1}
    assert stats["by_kind"] == {"accept_reject": 1, "triage_lane": 1}
    assert stats["total_model_cost_usd"] == 0.0

    default = export_corpus(ROOT / ".." / "never-used-export-default.jsonl") if False else None
    import tempfile

    tmp = Path(tempfile.mkdtemp())
    default = export_corpus(tmp / "default.jsonl")
    assert default["exported"] == 1
    opted = export_corpus(tmp / "all.jsonl", include_local_only=True)
    assert opted["exported"] == 2
    lines = (tmp / "all.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2 and not any("Tell me a story" in ln for ln in lines)


def test_harvest_dedupes_and_covers_skill_route_and_triage():
    from distr.core.judgment.corpus import corpus_stats, harvest_judgments, load_corpus

    first = harvest_judgments()
    assert first["recorded"] == first["candidates"] or first["recorded"] >= 100
    stats = corpus_stats()
    assert stats["by_kind"].get("skill_route", 0) >= 100
    assert stats["by_kind"].get("triage_lane", 0) >= 5
    assert stats["by_outcome"].get("gold_label", 0) >= 10
    assert stats["consent"] == {"local_only": stats["records"]}

    second = harvest_judgments()
    assert second["recorded"] == 0 and second["skipped"] == second["candidates"]
    assert corpus_stats()["records"] == stats["records"]
    # raw eval prompt text never stored
    raw = (Path(stats["path"])).read_text(encoding="utf-8")
    assert "Send an email with Gmail" not in raw
    assert any(row["kind"] == "triage_lane" for row in load_corpus())


def test_local_router_meets_noisy_benchmark_target_and_feeds_corpus():
    from distr.core.judgment import (
        corpus_stats,
        evaluate_local_router,
        harvest_judgments,
        local_route_skills,
        train_and_save,
    )
    from distr.core.judgment.serve import LocalRouter

    harvest_judgments()
    trained = train_and_save()
    assert trained["labels"] >= 100 and trained["docs"] >= 100
    model_file = Path(trained["model_path"])
    assert model_file.is_file()
    model = json.loads(model_file.read_text(encoding="utf-8"))
    assert model["schema"] == 2 and "idf" in model and "labels" in model

    before = corpus_stats()["records"]
    report = evaluate_local_router(record_feedback=True, refresh=True)
    assert report["clean"]["local"]["accuracy"] >= 0.9
    assert report["noisy"]["local"]["accuracy"] >= 0.9, report["noisy"]["misses"]
    assert report["noisy"]["delta"] >= 0.10
    assert report["noisy"]["keyword"]["accuracy"] < 0.9, "benchmark should expose keyword-router weakness"
    assert report["meets_target"] is True and report["zero_cloud_tokens"] is True
    after = corpus_stats()["records"]
    assert after >= before + len(report["noisy"]["keyword"]["misses"])  # feedback judgments appended

    router = LocalRouter()
    typo_hits = [h["id"] for h in router.route("Send an emal with Gmal", limit=3)]
    assert "gws-gmail-send" in typo_hits
    clean_hits = [h["id"] for h in local_route_skills("Review this pull request before I merge it", limit=3)]
    assert "code-review-and-quality" in clean_hits


def test_cli_judgment_stats_route_and_dry_run_no_mutation(tmp_path):
    from distr.core.cli import run
    from distr.core.judgment.corpus import corpus_stats

    payload, code = run(["judgment", "harvest", "--json"])
    assert code == 0 and payload["recorded"] >= 100
    payload, code = run(["judgment", "train", "--json"])
    assert code == 0 and payload["labels"] >= 100
    payload, code = run(["judgment", "stats", "--json"])
    assert code == 0 and payload["records"] >= 100

    payload, code = run(["judgment", "route", "Send an emal with Gmal", "--json"])
    assert code == 0 and payload["hits"] and payload["hits"][0]["id"] == "gws-gmail-send"

    payload, code = run(["judgment", "eval", "--dry-run", "--json"])
    assert code == 0 and payload["dry_run"] is True and payload["meets_target"] is True
    before = corpus_stats()["records"]
    payload, code = run(["judgment", "harvest", "--dry-run", "--json"])
    assert code == 0 and payload["dry_run"] is True
    payload, code = run(["judgment", "train", "--dry-run", "--json"])
    assert code == 0 and payload["dry_run"] is True
    dest = tmp_path / "export-dry.jsonl"
    payload, code = run(["judgment", "export", "--dest", str(dest), "--dry-run", "--json"])
    assert code == 0 and payload["dry_run"] is True and not dest.exists()
    assert corpus_stats()["records"] == before
