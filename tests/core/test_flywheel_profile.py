"""Tests for the single-switch harness profile, zero-config substrate install, and flywheel loop."""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

FIXTURE_PY = ROOT / "tests" / "fixtures" / "codegraph" / "py-repo"


def test_profile_single_switch_and_router_defaults(monkeypatch):
    from distr.core.harness.profile import harness_profile, profile_settings
    from distr.core.skills.router import router_engine

    monkeypatch.delenv("DECISIONS_HARNESS_PROFILE", raising=False)
    monkeypatch.delenv("DECISIONS_SKILLS_ROUTER", raising=False)
    assert harness_profile() == "standard"
    assert router_engine() == "hybrid"
    settings = profile_settings()
    assert settings["enabled"] == ["codegraph", "judgment", "ops", "policy_check", "proofs", "skills",
                                   "substrate"]
    assert "factory" in settings["disabled"] and "fleet" in settings["disabled"]

    monkeypatch.setenv("DECISIONS_HARNESS_PROFILE", "minimal")
    assert harness_profile() == "minimal"
    assert router_engine() == "keyword"
    assert profile_settings()["disabled"].count("proofs") == 1

    monkeypatch.setenv("DECISIONS_HARNESS_PROFILE", "full")
    assert "factory" in profile_settings()["enabled"]
    # explicit env override still wins over the profile
    monkeypatch.setenv("DECISIONS_SKILLS_ROUTER", "keyword")
    assert profile_settings()["router"] == "keyword"
    assert router_engine() == "keyword"
    # unknown profile falls back to standard
    monkeypatch.setenv("DECISIONS_HARNESS_PROFILE", "wat")
    assert harness_profile() == "standard"


def test_profile_cli_show_and_flywheel_dry(tmp_path, monkeypatch, capsys):
    from distr.core.cli import run

    monkeypatch.setenv("DECISIONS_HARNESS_PROFILE", "minimal")
    payload, code = run(["profile", "show", "--json"])
    assert code == 0 and payload["profile"] == "minimal" and payload["router"] == "keyword"

    payload, code = run(["profile", "flywheel", "--dry-run", "--json"])
    assert code == 0 and payload["dry_run"] is True
    assert "harvest_judgments" in payload["would_run"]
    assert "dry_run" in json.dumps(payload)


def test_zero_config_substrate_auto_detects_or_defaults(tmp_path):
    from distr.core.substrate import install_substrate
    from distr.core.substrate.install import detect_harnesses

    repo = tmp_path / "repo"
    shutil.copytree(FIXTURE_PY, repo)
    home = tmp_path / "home"
    # no markers → project-scoped default pair
    assert detect_harnesses(repo, home=home) == ["cursor", "claude-code"]
    (repo / ".gemini").mkdir()
    (repo / ".cursor").mkdir()
    assert detect_harnesses(repo, home=home) == ["cursor", "gemini"]

    dry = install_substrate(repo, ["auto"], home=home, dry_run=True)
    assert dry["dry_run"] is True and {p["harness"] for p in dry["plan"]} == {"cursor", "gemini"}
    assert not (repo / ".cursor" / "mcp.json").exists()

    result = install_substrate(repo, ["auto"], home=home)
    assert set(result["harnesses"]) == {"cursor", "gemini"}
    assert result["harness_count"] == 2
    assert (repo / ".decisions" / "substrate.json").is_file()


def _hermetic_judgment_env(tmp_path, monkeypatch):
    from distr.core.judgment import corpus

    judgments = tmp_path / "judgments"
    judgments.mkdir()
    # minimal harvested seed records from real catalog decisions shape
    rows = []
    for idx in range(6):
        rows.append({
            "kind": "decision", "prompt": f"Send an email with Gmail variant {idx}",
            "agent": "pi", "decision": "selected", "skills": ["gws-gmail-send"],
            "created_at": "2026-12-24T00:00:00+00:00",
        })
    corpus_file = judgments / "corpus.jsonl"
    corpus_file.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    monkeypatch.setenv("DECISIONS_JUDGMENT_DIR", str(judgments))
    monkeypatch.setenv("DECISIONS_SKILLS_FTS", str(tmp_path / "skills.sqlite"))
    monkeypatch.setenv("DECISIONS_TRUST_DIR", str(tmp_path / "trust"))
    monkeypatch.setenv("DECISIONS_POLICY_STATE", str(tmp_path / "policy.json"))
    monkeypatch.setenv("DECISIONS_STATE_DIR", str(tmp_path / "state"))


def test_flywheel_closed_loop_hermetic(tmp_path, monkeypatch):
    from distr.core.harness.flywheel import run_flywheel

    _hermetic_judgment_env(tmp_path, monkeypatch)
    out = tmp_path / "flywheel.json"
    payload = run_flywheel(root=ROOT, json_out=out)
    assert payload["ok"] is True
    assert payload["steps"]["local_model"]["ok"] is True
    assert payload["steps"]["factory"]["dry_run"] is True and "error" not in payload["steps"]["factory"]
    assert payload["steps"]["dhb"]["available"] is True
    assert payload["steps"]["dhb"]["reproducible"] is True
    assert payload["steps"]["dhb"]["full_overall"] == 1.0
    assert out.is_file()
    assert payload["loop"] == ["harvest_judgments", "train_local_model", "factory_dry_run_census",
                              "dhb_benchmark", "ops_status"]
    # rerun to prove deterministic/repeatable
    again = run_flywheel(root=ROOT)
    assert again["ok"] is True and again["steps"]["dhb"]["full_overall"] == 1.0
