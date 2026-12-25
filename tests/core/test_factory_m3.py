"""M3 Autonomous Skill Factory tests: harvest → cluster → author → eval gate → promote/discard."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture(autouse=True)
def _trust(tmp_path, monkeypatch):
    monkeypatch.setenv("DECISIONS_TRUST_DIR", str(tmp_path / "trust"))
    monkeypatch.setenv("DECISIONS_POLICY_STATE", str(tmp_path / "policy_state.json"))
    monkeypatch.delenv("DECISIONS_SKILLS_FTS", raising=False)
    return tmp_path


def _make_skill_file(skill_dir: Path, name: str, description: str) -> None:
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: >-\n  {description}\nmetadata:\n  tier: atomic\n"
        f"  category: test\n  publisher: decisionsai\n  version: \"1.0.0\"\n---\n\n"
        f"# {name}\n\n## Overview\n\nTest fixture skill.\n\n## When to Use\n\n- {description}\n\n"
        f"## Process\n\n1. Do the thing.\n\n## Red Flags\n\n- Doing the wrong thing.\n\n"
        f"## Verification\n\n- The thing is verified.\n", encoding="utf-8")


def _workspace(tmp_path: Path, skills: dict[str, dict], eval_cases: dict[str, dict] | None = None) -> Path:
    from distr.core.skills.importer import dir_hash

    root = tmp_path / "ws"
    (root / "skills" / "evals").mkdir(parents=True)
    rows = []
    for sid, spec in skills.items():
        skill_dir = root / "skills" / sid
        _make_skill_file(skill_dir, sid, spec["description"])
        row = {
            "id": sid, "name": sid, "description": spec["description"], "path": sid,
            "source": "local", "editable": True, "tags": ["test"], "category": "test", "tier": "atomic",
            "publisher": "decisionsai", "version": "1.0.0", "requires": [], "allowed_tools": [],
            "source_path": f"skills/{sid}/SKILL.md", "hash": dir_hash(skill_dir),
            "autosync_description": True,
        }
        if spec.get("negative_triggers"):
            row["negative_triggers"] = spec["negative_triggers"]
        rows.append(row)
    (root / "skills" / "skills_registry.json").write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")
    for sid, case in (eval_cases or {}).items():
        (root / "skills" / "evals" / f"{sid}.json").write_text(json.dumps(case, indent=2) + "\n", encoding="utf-8")
    return root


def _cases(root: Path) -> list[dict]:
    rows = []
    for line in (Path(root) / ".." / "trust" / "factory_changes.jsonl").read_text(encoding="utf-8").splitlines():
        rows.append(json.loads(line))
    return rows


def test_classification_and_clustering_modes(tmp_path):
    from distr.core.workflow.skill_factory import classify_case, cluster_cases

    known = {"solar-report", "lunar-notes"}
    assert classify_case({"kind": "positive", "skill": "solar-report", "prompt": "x", "top": ["other"]}, known) == "trigger_miss"
    assert classify_case({"kind": "positive", "skill": "solar-report", "prompt": "x", "top": ["solar-report"]}, known) == "other"
    assert classify_case({"kind": "negative", "skill": "lunar-notes", "prompt": "x", "top": ["lunar-notes"]}, known) == "false_fire"
    assert classify_case({"kind": "negative", "skill": "lunar-notes", "prompt": "x", "top": ["other"]}, known) == "other"
    assert classify_case({"kind": "positive", "skill": "phantom-skill", "prompt": "x", "top": []}, known) == "missing_skill"
    assert classify_case({"kind": "behaviour", "prompt": "x", "top": []}, known) == "other"

    cases = [
        {"kind": "positive", "skill": "solar-report", "prompt": "write a solar report", "top": []},
        {"kind": "positive", "skill": "solar-report", "prompt": "solar report again", "top": []},
        {"kind": "negative", "skill": "lunar-notes", "prompt": "quarterly metrics deck", "top": ["lunar-notes"]},
        {"kind": "positive", "skill": "phantom-skill", "prompt": "how do I rotate the flurble zonk widgets?", "top": []},
        {"kind": "behaviour", "prompt": "irrelevant", "top": []},
    ]
    clusters = cluster_cases(cases, known)
    by_mode = {c["mode"]: c for c in clusters}
    assert set(by_mode) == {"trigger_miss", "false_fire", "missing_skill"}
    assert len(by_mode["trigger_miss"]["cases"]) == 2
    assert by_mode["missing_skill"]["target_skill"] == "auto-rotate-flurble-zonk"
    assert by_mode["false_fire"]["negative_prompts"] == ["quarterly metrics deck"]


def test_missing_skill_cluster_author_promote_and_proof(tmp_path):
    from distr.core.trust.proof import verify_proof_bundle
    from distr.core.trust.receipts import load_receipts
    from distr.core.skills.router import route_skills
    from distr.core.workflow.skill_factory import factory_metrics, run_factory

    root = _workspace(tmp_path, {"haircut-salon": {"description": "Use when scheduling haircut appointments. Skip for unrelated requests."}},
                      {"haircut-salon": {"skill_name": "haircut-salon",
                                         "trigger": {"positive": [{"prompt": "Book a haircut salon appointment", "top_k": 3}],
                                                     "negative": []}}})
    failure = [{"id": "inj-1", "source": "injected", "kind": "positive", "skill": "phantom-skill",
                "prompt": "How do I rotate the flurble zonk widgets?", "top": []}]
    dry = run_factory(root=root, dry_run=True, failure_cases=failure)
    assert dry["dry_run"] is True and dry["clusters"][0]["mode"] == "missing_skill"
    assert not (root / "skills" / "auto-rotate-flurble-zonk").exists()

    report = run_factory(root=root, failure_cases=failure, author_session="author-1", gate_session="gate-1")
    assert report["promoted"] == 1 and report["discarded"] == 0, report
    change = report["changes"][0]
    assert change["mode"] == "missing_skill" and change["status"] == "promoted"
    assert change["target_skill"] == "auto-rotate-flurble-zonk"
    assert change["eval_delta"]["suite_failures"] == {"before": 0, "after": 0}
    assert change["gate_checks"]["accuracy"] == 1.0
    skill_md = root / "skills" / "auto-rotate-flurble-zonk" / "SKILL.md"
    assert skill_md.is_file() and "flurble" in skill_md.read_text(encoding="utf-8")
    assert (root / "skills" / "evals" / "auto-rotate-flurble-zonk.json").is_file()
    rows = json.loads((root / "skills" / "skills_registry.json").read_text(encoding="utf-8"))
    row = next(r for r in rows if r["id"] == "auto-rotate-flurble-zonk")
    assert row["source"] == "factory" and row["hash"]
    # proof bundle verifies; receipts + canary recorded
    assert change["proof_ok"] is True and Path(change["proof_bundle"]).is_file()
    assert verify_proof_bundle(change["proof_bundle"], root=root, execute=False)["ok"] is True
    events = [r["event"] for r in load_receipts()]
    assert "skill_factory_promoted" in events
    canary = (tmp_path / "trust" / "factory_canary.jsonl").read_text(encoding="utf-8")
    assert "auto-rotate-flurble-zonk" in canary
    # the new skill now routes for its trigger prompt
    from distr.core.workflow.skill_factory import skill_workspace

    with skill_workspace(root):
        hits = [h.id for h in route_skills("How do I rotate the flurble zonk widgets?", limit=3)]
    assert "auto-rotate-flurble-zonk" in hits
    # idempotent: the next cycle sees a green suite (no failure cases) and changes nothing
    again = run_factory(root=root)
    assert again["promoted"] == 0 and again["discarded"] == 0 and again["clusters"] == []
    assert factory_metrics()["promoted"] == 1 and factory_metrics()["changes"] == 1


def test_trigger_miss_edits_description_and_gate_removes_suite_failure(tmp_path):
    from distr.core.skills.router import route_skills
    from distr.core.workflow.skill_factory import run_factory, skill_workspace

    root = _workspace(
        tmp_path,
        {"solar-report": {"description": "Use when writing solar reports. Skip when the request is unrelated."}},
        {"solar-report": {"skill_name": "solar-report",
                          "trigger": {"positive": [{"prompt": "Create a helioscope irradiance summary for panel output", "top_k": 3}],
                                      "negative": []}}},
    )
    with skill_workspace(root):
        assert "solar-report" not in [h.id for h in route_skills(
            "Create a helioscope irradiance summary for panel output", limit=5)]
    report = run_factory(root=root)
    assert report["baseline_failures"] == 1
    change = report["changes"][0]
    assert change["mode"] == "trigger_miss" and change["change_type"] == "edit_description"
    assert change["status"] == "promoted", change
    assert change["eval_delta"]["suite_failures"] == {"before": 1, "after": 0}
    assert change["gate_checks"]["passed"] == change["gate_checks"]["total"]
    md = (root / "skills" / "solar-report" / "SKILL.md").read_text(encoding="utf-8")
    assert "helioscope" in md.lower()
    with skill_workspace(root):
        hits = [h.id for h in route_skills("Create a helioscope irradiance summary for panel output", limit=3)]
    assert "solar-report" in hits
    # no regression: existing suite now passes fully
    from distr.core.skills.evals import run_suite

    with skill_workspace(root):
        assert run_suite(evals_dir=root / "skills" / "evals")["failures"] == []


def test_false_fire_adds_negative_trigger_without_breaking_positive_route(tmp_path):
    from distr.core.skills.router import route_skills
    from distr.core.workflow.skill_factory import run_factory, skill_workspace

    root = _workspace(
        tmp_path,
        {"lunar-notes": {"description": "Use when writing lunar notes; covers quarterly metrics decks for the board. Skip for unrelated requests."}},
        {"lunar-notes": {"skill_name": "lunar-notes",
                         "trigger": {"positive": [{"prompt": "Write a lunar note about tonight's sky", "top_k": 3}],
                                     "negative": [{"prompt": "Summarize the quarterly metrics deck for the board", "owner": ""}]}}},
    )
    with skill_workspace(root):
        pos = [h.id for h in route_skills("Write a lunar note about tonight's sky", limit=3)]
        neg = [h.id for h in route_skills("Summarize the quarterly metrics deck for the board", limit=5)]
        assert "lunar-notes" in pos and "lunar-notes" in neg
    report = run_factory(root=root)
    assert report["baseline_failures"] == 1
    change = report["changes"][0]
    assert change["mode"] == "false_fire" and change["change_type"] == "negative_trigger"
    assert change["status"] == "promoted", change
    assert change["eval_delta"]["suite_failures"] == {"before": 1, "after": 0}
    rows = json.loads((root / "skills" / "skills_registry.json").read_text(encoding="utf-8"))
    row = next(r for r in rows if r["id"] == "lunar-notes")
    assert row["negative_triggers"] and "summarize" in " ".join(row["negative_triggers"]).lower()
    with skill_workspace(root):
        pos_after = [h.id for h in route_skills("Write a lunar note about tonight's sky", limit=3)]
        neg_after = [h.id for h in route_skills("Summarize the quarterly metrics deck for the board", limit=5)]
    assert "lunar-notes" in pos_after, "positive route must be preserved"
    assert "lunar-notes" not in neg_after, "negative trigger must demote the skill"


def test_self_approval_forbidden_and_gate_rejection_rolls_back(tmp_path):
    from distr.core.skills import catalog, router
    from distr.core.trust.receipts import load_receipts
    from distr.core.workflow.skill_factory import run_factory, skill_workspace

    root = _workspace(
        tmp_path,
        {"solar-report": {"description": "Use when writing solar reports. Skip when the request is unrelated."}},
        {"solar-report": {"skill_name": "solar-report",
                          "trigger": {"positive": [{"prompt": "Create a helioscope irradiance summary for panel output", "top_k": 3}],
                                      "negative": []}}},
    )
    registry_before = (root / "skills" / "skills_registry.json").read_text(encoding="utf-8")
    skill_before = (root / "skills" / "solar-report" / "SKILL.md").read_text(encoding="utf-8")

    # author == gate → refused (no self-approval), workspace untouched
    refused = run_factory(root=root, author_session="same-session", gate_session="same-session")
    assert refused["promoted"] == 0 and refused["discarded"] == 1
    assert "self_approval_forbidden" in refused["changes"][0]["reason"]
    assert (root / "skills" / "skills_registry.json").read_text(encoding="utf-8") == registry_before
    assert (root / "skills" / "solar-report" / "SKILL.md").read_text(encoding="utf-8") == skill_before
    assert "skill_factory_discarded" in [r["event"] for r in load_receipts()]

    # bad author draft for a new skill → eval gate fails → workspace restored byte-for-byte
    def bad_author(cluster, rows, skills_dir):
        from distr.core.workflow.skill_factory import propose_change

        proposal = propose_change(cluster, rows, skills_dir)
        old_id = proposal["skill_id"]
        new_desc = "Use when the task is about zebra finance paperwork. Skip otherwise."
        proposal["skill_md"] = proposal["skill_md"].replace(proposal["description"], new_desc).replace(old_id, "auto-zebra-paperwork")
        proposal["description"] = new_desc
        proposal["skill_id"] = "auto-zebra-paperwork"
        proposal["eval_case"] = dict(proposal["eval_case"], skill_name="auto-zebra-paperwork")
        return proposal

    root2 = _workspace(
        tmp_path / "second",
        {"haircut-salon": {"description": "Use when scheduling haircut appointments. Skip otherwise."}},
        {"haircut-salon": {"skill_name": "haircut-salon",
                           "trigger": {"positive": [{"prompt": "Book a haircut salon appointment", "top_k": 3}],
                                       "negative": []}}},
    )
    registry_before2 = (root2 / "skills" / "skills_registry.json").read_text(encoding="utf-8")
    injected = [{"id": "inj-1", "source": "injected", "kind": "positive", "skill": "phantom-skill",
                 "prompt": "How do I rotate the flurble zonk widgets?", "top": []}]
    rejected = run_factory(root=root2, failure_cases=injected, author_fn=bad_author)
    assert rejected["promoted"] == 0 and rejected["discarded"] == 1, rejected
    assert "cluster eval gate failed" in rejected["changes"][0]["reason"]
    assert not (root2 / "skills" / "auto-zebra-paperwork").exists()
    assert not (root2 / "skills" / "evals" / "auto-zebra-paperwork.json").exists()
    assert not (root2 / "skills" / "auto-rotate-flurble-zonk").exists()
    assert (root2 / "skills" / "skills_registry.json").read_text(encoding="utf-8") == registry_before2
    assert catalog.load_registry is not None and router is not None


def test_cli_factory_status_and_dry_run(tmp_path):
    from distr.core.cli import run

    root = _workspace(tmp_path, {"haircut-salon": {"description": "Use when scheduling haircut appointments. Skip otherwise."}},
                      {"haircut-salon": {"skill_name": "haircut-salon",
                                         "trigger": {"positive": [{"prompt": "Book a haircut salon appointment", "top_k": 3}],
                                                     "negative": []}}})
    payload, code = run(["factory", "status", "--json"])
    assert code == 0 and "promoted" in payload
    payload, code = run(["factory", "run", "--root", str(root), "--dry-run", "--json"])
    assert code == 0 and payload["dry_run"] is True and "clusters" in payload
    assert not (root / ".decisions").exists()
