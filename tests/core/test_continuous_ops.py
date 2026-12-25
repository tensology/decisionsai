"""Phase 9 tests: nightly ops loop, upstream skill drift cards, deprecated model scan, schedule."""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture(autouse=True)
def _trust(tmp_path, monkeypatch):
    monkeypatch.setenv("DECISIONS_TRUST_DIR", str(tmp_path / "trust"))
    monkeypatch.setenv("DECISIONS_JUDGMENT_DIR", str(tmp_path / "judgment"))
    monkeypatch.setenv("DECISIONS_POLICY_STATE", str(tmp_path / "policy_state.json"))
    monkeypatch.delenv("DECISIONS_PACKS_DIR", raising=False)
    return tmp_path


def _fake_refs(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "repo"
    (root / ".decisions").mkdir(parents=True)
    (root / "skills").mkdir()
    refs = root / "references"
    skill_dir = refs / "google-skills" / "skills" / "cloud" / "alpha-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("---\nname: alpha-skill\ndescription: Use when alpha.\n---\n# alpha\n",
                                        encoding="utf-8")
    from distr.core.skills.importer import dir_hash

    lock = {"version": 2, "skills": {
        "alpha-skill": {"source": "google-skills", "sourcePath": "google-skills/skills/cloud/alpha-skill",
                        "commit": "abc", "computedHash": dir_hash(skill_dir), "localHash": dir_hash(skill_dir)},
        "beta-skill": {"source": "google-skills", "sourcePath": "google-skills/skills/cloud/gone-skill",
                       "commit": "abc", "computedHash": "0" * 64, "localHash": "0" * 64},
    }}
    (root / "skills-lock.json").write_text(json.dumps(lock, indent=2), encoding="utf-8")
    return root, refs / "google-skills"


def test_upstream_skill_drift_detects_changed_and_removed(tmp_path):
    from distr.core.ops.continuous import upstream_skill_drift

    root, _google = _fake_refs(tmp_path)
    refs = root / "references"
    baseline = upstream_skill_drift(root, refs_root=refs)
    assert baseline["checked"] == 2
    assert baseline["changed"] == 0
    assert baseline["removed"] == 1  # beta-skill path does not exist
    assert baseline["items"][0]["kind"] == "upstream_removed"

    # upstream edit is detected as changed
    target = refs / "google-skills" / "skills" / "cloud" / "alpha-skill" / "SKILL.md"
    target.write_text(target.read_text(encoding="utf-8") + "\nupstream edit\n", encoding="utf-8")
    changed = upstream_skill_drift(root, refs_root=refs)
    assert changed["changed"] == 1
    item = next(i for i in changed["items"] if i["kind"] == "upstream_changed")
    assert item["skill"] == "alpha-skill" and item["recorded_hash"] != item["upstream_hash"]


def test_deprecated_model_scan_flags_usage_but_skips_guardrails(tmp_path):
    from distr.core.ops.continuous import deprecated_model_hits

    root = tmp_path / "repo"
    skills = root / "skills"
    (skills / "old-skill").mkdir(parents=True)
    (skills / "old-skill" / "SKILL.md").write_text(
        "---\nname: old-skill\n---\nUse gemini-1.5-pro as the default model for chat.\n", encoding="utf-8")
    (skills / "good-skill").mkdir(parents=True)
    (skills / "good-skill" / "SKILL.md").write_text(
        "---\nname: good-skill\n---\nModels like gemini-1.5-pro are retired and must not be used.\n"
        "Use gemini-3-flash instead.\n", encoding="utf-8")
    hits = deprecated_model_hits(root)
    assert len(hits) == 1
    assert hits[0]["skill"] == "old-skill" and hits[0]["model"] == "gemini-1.5-pro"
    assert "line" in hits[0] and "remediation" in hits[0]


def test_open_cards_dedupes_and_supports_injection(tmp_path):
    from distr.core.ops.continuous import list_ops_cards, open_cards_for

    items = [{"kind": "upstream_changed", "skill": "alpha-skill", "detail": "hash changed"},
             {"kind": "deprecated_model", "skill": "old-skill", "model": "gemini-1.5-pro",
              "detail": "skill proposes deprecated model"}]
    dry = open_cards_for(items, dry_run=True)
    assert len(dry) == 2 and list_ops_cards() == []
    assert not (tmp_path / "trust" / "ops_cards.jsonl").exists()

    first = open_cards_for(items)
    assert len(first) == 2
    assert len(list_ops_cards()) == 2
    second = open_cards_for(items)
    assert second == [], "remediation cards must dedupe by key"
    assert len(list_ops_cards()) == 2

    injected = []
    created = open_cards_for(
        [{"kind": "upstream_changed", "skill": "gamma-skill", "detail": "changed"}],
        card_creator=lambda record: (injected.append(record["skill"]) or {"card_id": "kanban-1"}))
    assert created and created[0]["card_id"] == "kanban-1"
    assert injected == ["gamma-skill"]


def test_run_nightly_ops_gates_release_and_writes_evidence(tmp_path):
    from distr.core.ops.continuous import run_nightly_ops

    root, _google = _fake_refs(tmp_path)
    (root / "docs" / "release-evidence").mkdir(parents=True)
    passing = {"passed": True, "thresholds": {"behaviour_passed": True},
               "behaviour": {"totals": {"total": 45, "passed": 45, "failed": 0}, "efficiency": {"efficiency_score": 1.0}},
               "skills_eval": {"failures": []}}
    dry = run_nightly_ops(root, dry_run=True)
    assert dry["dry_run"] is True and dry["release_blocked"] is None
    assert not (root / "docs" / "release-evidence" / f"{dry['date']}-ops-nightly.json").exists()

    report = run_nightly_ops(root, nightly_report=passing)
    assert report["nightly"]["passed"] is True
    assert report["release_blocked"] is False
    assert len(report["cards_created"]) == 1  # the removed beta-skill card
    evidence = root / "docs" / "release-evidence" / f"{report['date']}-ops-nightly.json"
    assert evidence.is_file()
    saved = json.loads(evidence.read_text(encoding="utf-8"))
    assert saved["release_blocked"] is False and saved["upstream_drift"]["removed"] == 1

    assert report["judgment_harvest"]["recorded"] >= 20
    assert report["packs"]["published"] == 3 and report["packs"]["verified"] == 3 and not report["packs"]["bad"]
    assert "dhb" in report and report["thresholds"]["packs_ok"] is True

    failing = dict(passing, passed=False)
    blocked = run_nightly_ops(root, nightly_report=failing)
    assert blocked["release_blocked"] is True
    assert blocked["cards_created"] == []  # deduped: card already opened


def test_tampered_published_pack_opens_card_and_blocks_release(tmp_path, monkeypatch):
    from distr.core.ops.continuous import list_ops_cards, run_nightly_ops

    packs_copy = tmp_path / "packs"
    shutil.copytree(ROOT / "packs", packs_copy)
    skill = packs_copy / "media-pack" / "skills" / "media-cutroom-storyboard" / "SKILL.md"
    skill.write_text(skill.read_text(encoding="utf-8") + "\ntampered\n", encoding="utf-8")
    monkeypatch.setenv("DECISIONS_PACKS_DIR", str(packs_copy))
    root, _google = _fake_refs(tmp_path)
    (root / "docs" / "release-evidence").mkdir(parents=True)
    passing = {"passed": True, "thresholds": {"behaviour_passed": True},
               "behaviour": {"totals": {"total": 52, "passed": 52, "failed": 0},
                             "efficiency": {"efficiency_score": 1.0}},
               "skills_eval": {"failures": []}}
    report = run_nightly_ops(root, nightly_report=passing)
    assert report["packs"]["bad"] and report["packs"]["bad"][0]["pack_id"] == "media-pack"
    assert report["release_blocked"] is True
    assert report["thresholds"]["packs_ok"] is False
    kinds = {c["kind"] for c in report["cards_created"]}
    assert "pack_unverified" in kinds
    assert any(c.get("kind") == "pack_unverified" for c in list_ops_cards())


def test_schedule_plist_and_explicit_install(tmp_path):
    from distr.core.ops.continuous import install_schedule, ops_status, schedule_plist

    spec = schedule_plist(ROOT, hour=3, minute=30)
    assert spec["label"] == "com.decisionsai.nightly"
    content = spec["content"]
    assert "<key>StartCalendarInterval</key>" in content
    assert "<key>Hour</key><integer>3</integer>" in content
    assert "<key>Minute</key><integer>30</integer>" in content
    assert "continuous_ops.py" in content and "--run" in content
    assert "launchctl load -w" in spec["install_command"]

    home = tmp_path / "home"
    dry = install_schedule(ROOT, home=home, write=False)
    assert dry["installed"] is False
    assert not (home / "Library" / "LaunchAgents").exists()

    written = install_schedule(ROOT, home=home, write=True)
    assert written["installed"] is True
    plist = Path(written["plist_path"])
    assert plist.is_file() and plist.read_text(encoding="utf-8").startswith("<?xml")
    status = ops_status(ROOT, home=home)
    assert status["schedule"]["installed"] is True


def test_cli_ops_status_dry_run_and_json(tmp_path):
    from distr.core.cli import run

    payload, code = run(["ops", "status", "--json"])
    assert code == 0 and payload["command"] == "ops.status"
    assert "schedule" in payload and "cards" in payload
    payload, code = run(["ops", "nightly", "--dry-run", "--json"])
    assert code == 0 and payload["dry_run"] is True and "plan" in payload
    home = tmp_path / "home"
    payload, code = run(["ops", "schedule", "--home", str(home), "--dry-run", "--json"])
    assert code == 0 and payload["dry_run"] is True and payload["installed"] is False
    assert not home.exists()
    payload, code = run(["ops", "schedule", "--home", str(home), "--write", "--json"])
    assert code == 0 and payload["installed"] is True and Path(payload["plist_path"]).is_file()


def test_ops_status_reports_judgment_packs_and_dhb(tmp_path, monkeypatch):
    from distr.core.ops.continuous import ops_status, run_nightly_ops

    monkeypatch.setenv("DECISIONS_DHB_REPORT_DIR", str(tmp_path / "no-dhb"))
    status = ops_status(ROOT)
    assert "judgment" in status and "packs" in status and "dhb" in status
    assert status["packs"]["published"] == 3 and status["packs"]["verified"] == 3
    from distr.core.judgment.corpus import corpus_stats

    stats = corpus_stats()
    assert status["judgment"]["records"] == stats["records"]
    assert status["judgment"]["last_30d"] is not None
