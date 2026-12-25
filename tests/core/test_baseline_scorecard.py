"""Phase 0 baseline scorecard smoke tests (read-only script)."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "baseline_scorecard.py"


def _load():
    spec = importlib.util.spec_from_file_location("baseline_scorecard", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_collect_has_required_sections():
    mod = _load()
    payload = mod.collect()
    for key in ("generated_at", "git", "skills", "mcp_surface", "tool_registry"):
        assert key in payload, key
    # Skill counts are cheap and must always resolve on this checkout.
    skills = payload["skills"]
    assert skills is not None
    assert skills["native_skills"] >= 100
    assert skills["ecc_skills"] >= 200
    assert skills["federated_union"] >= skills["native_skills"]


def test_render_summary_sections():
    mod = _load()
    payload = {
        "generated_at": "2026-01-01T00:00:00+00:00",
        "git": {"branch": "main", "commit": "abc1234", "dirty_files": 0},
        "battlefield": {"passed": 55, "total": 56, "pass_rate": 98.2, "failed": 1},
        "tool_registry": {"passed": True, "total_tools": 140},
        "telemetry": {},
        "skills": {
            "native_skills": 151,
            "ecc_skills": 251,
            "reference_skill_ids": 536,
            "federated_union": 916,
            "registry_rows": 124,
            "registry_bytes": 47095,
            "lock_entries": 0,
            "projected_shared_root_entries": 94,
            "ontology_field_coverage": {"tier": 0},
        },
        "mcp_surface": {"native_tools": 3, "exposed_tools": 3, "schema_bytes_total": 487},
        "errors": {},
    }
    text = mod.render_summary(payload)
    assert "Phase 0 Baseline Scorecard" in text
    assert "98.2%" in text
    assert "union: 916" in text
    assert "collector errors" not in text


def test_pct_helper_handles_fraction_and_percent():
    mod = _load()
    assert mod._pct(0.5) == "50.0%"
    assert mod._pct(98.2) == "98.2%"
    assert mod._pct(None) == "n/a"


def test_cli_json_is_parseable(tmp_path):
    mod = _load()
    out = tmp_path / "scorecard.json"
    rc = mod.main(["--json", "--out", str(out)])
    assert rc in (0, 1)
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["phase"] == "phase-0-baseline"
    assert "skills" in data
