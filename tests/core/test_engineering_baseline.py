"""Offline Phase 0 acceptance checks."""
import json

import pytest

from distr.core.evals import engineering_baseline as baseline


def attempts():
    return [
        dict(settlement=f"s{i}", attempt=f"a{i}", outcome=outcome, status=status,
             receipt=f"r{i}" if status == "verified" else None, contract_digest=outcome,
             cost_microusd=cost * 1_000_000, human_seconds=600, local_ms=80, wait_ms=20,
             elapsed_ms=100)
        for i, (outcome, status, cost) in enumerate([
            ("A", "failed", 3), ("A", "verified", 4), ("B", "verified", 5),
        ])
    ]


def test_frozen_manifest_and_worker_boundary():
    data = json.loads(baseline.MANIFEST.read_text())
    assert baseline.digest(data) == "a41ece525d0a3d586d7c9a1fca85f926dbb80237a822fe07e08c1b6075cd58db"
    selected = baseline.development_cases(data)
    assert len(selected) == 20
    assert len(baseline.development_cases(data, pilot=True)) == 3
    assert not {case["family"] for case in selected}.intersection(data["held_out"])
    for case in data["cases"]:
        assert all(case[k] for k in ("request", "scope", "check", "diff", "expected"))
        assert set(baseline.worker_input(case)) == {"id", "scope", "request", "read_only", "check"}
    data["cases"][0]["id"] = data["cases"][1]["id"]
    with pytest.raises(ValueError):
        baseline.development_cases(data)


def test_development_replay_is_isolated_and_repeatable(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    first, second = baseline.replay(), baseline.replay()
    assert first["matched"] == second["matched"] == 20
    assert {r["decision"] for r in first["reviews"]} == {"allow", "block"}
    assert [r["receipt"] for r in first["reviews"]] == [r["receipt"] for r in second["reviews"]]
    assert not list(tmp_path.rglob("*.db"))


def test_duplicate_settlement_failed_cost_and_ticket_split():
    rows = attempts()
    report = baseline.scorecard(rows)
    assert report == baseline.scorecard(rows + [rows[-1]])
    assert report["usd_per_verified"] == 6
    assert report["verified_per_human_hour"] == 4
    assert report["first_pass_rate"] == 0.5
    assert report["receipts"] == ["r1", "r2"]
    assert report["local_ms"] == 240 and report["wait_ms"] == 60
    assert report["retries"] == 1
    rows[1]["ticket_id"] = "split"
    assert baseline.scorecard(rows) == report


@pytest.mark.parametrize("change", [
    {"cost_microusd": -1}, {"human_seconds": True}, {"status": "unknown"},
    {"receipt": ""}, {"receipt": "r1"}, {"defects_14d": -2}, {"attempt": "a0"},
    {"settlement": "s1"}, {"outcome": " "},
    {"cost_basis": "estimate"}, {"outcome": "A"},
])
def test_conflicting_or_invalid_events_are_rejected(change):
    rows = attempts()
    rows[-1].update(change)
    with pytest.raises(ValueError):
        baseline.scorecard(rows)


def test_unknown_measurements_and_partial_observation():
    rows = attempts()
    rows[0].pop("cost_microusd")
    rows[1]["defects_14d"] = 0
    for row in rows:
        row["human_seconds"] = 0
    result = baseline.scorecard(rows)
    assert result["missing_measurements"]["cost_microusd"] == 1
    assert result["usd_per_verified"] is None
    assert result["verified_per_human_hour"] is None
    assert result["escaped_defects_14d"] is None
    rows[2]["defects_14d"] = 2
    assert baseline.scorecard(rows)["escaped_defects_14d"] == 2
    assert baseline.scorecard(rows[:1])["usd_per_verified"] is None
    assert baseline.scorecard([])["first_pass_rate"] is None


def test_comparison_requires_matching_frozen_work():
    rows = attempts()
    faster = [dict(row, human_seconds=300) for row in rows]
    assert baseline.compare(rows, faster)["observed_rate_ratio"] == 2
    with pytest.raises(ValueError):
        baseline.compare(rows, faster[:-1])
    faster[0]["contract_digest"] = "changed"
    with pytest.raises(ValueError):
        baseline.compare(rows, faster)


def test_cli_compares_event_files(tmp_path, monkeypatch, capsys):
    path = tmp_path / "attempts.json"
    path.write_text(json.dumps(attempts()))
    monkeypatch.setattr("sys.argv", ["benchmark", "--compare", str(path), str(path)])
    assert baseline.main() == 0
    assert json.loads(capsys.readouterr().out)["observed_rate_ratio"] == 1
