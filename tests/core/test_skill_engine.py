"""Phase 1 Skill Engine tests: importer, lockfile v2, router, evals, doctor, MCP tools."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _make_reference_repo(refs: Path, repo: str, skills: dict[str, str]) -> None:
    for skill_id, description in skills.items():
        _write(
            refs / repo / "skills" / skill_id / "SKILL.md",
            f"---\nname: {skill_id}\ndescription: {description}\n---\n\n# {skill_id}\n\nBody.\n",
        )


# ------------------------------------------------------------------ importer


def test_importer_imports_new_and_preserves_local_overrides(tmp_path):
    from distr.core.skills.importer import import_skills

    refs = tmp_path / "references"
    _make_reference_repo(refs, "google-skills", {"alpha-skill": "Use when doing alpha."})
    _make_reference_repo(refs, "android-skills", {"beta-skill": "Use when doing beta."})

    skills_dir = tmp_path / "skills"
    # Pre-existing local skill with the same id as an imported one, but different content.
    _write(skills_dir / "alpha-skill" / "SKILL.md", "---\nname: alpha-skill\ndescription: local curated\n---\nlocal\n")
    registry = tmp_path / "skills_registry.json"
    registry.write_text(json.dumps([{"id": "alpha-skill", "name": "alpha-skill", "description": "local curated",
                                     "path": "alpha-skill", "source": "local", "tags": ["curated"]}]),
                        encoding="utf-8")
    lock = tmp_path / "skills-lock.json"

    report = import_skills(
        refs_root=refs,
        skills_dir=skills_dir,
        registry_path=registry,
        lock_path=lock,
    )
    counts = report["counts"]
    assert counts["imported_new"] == 1
    assert counts["kept_local_override"] == 1
    assert (skills_dir / "beta-skill" / "SKILL.md").is_file()
    # Local skill content is untouched + override marker written.
    assert "local curated" in (skills_dir / "alpha-skill" / "SKILL.md").read_text(encoding="utf-8")
    assert (skills_dir / "alpha-skill" / ".decisions-import-override.json").is_file()

    lock_doc = json.loads(lock.read_text(encoding="utf-8"))
    assert lock_doc["version"] == 2
    assert set(lock_doc["skills"]) >= {"alpha-skill", "beta-skill"}
    entry = lock_doc["skills"]["beta-skill"]
    for key in ("source", "sourcePath", "commit", "computedHash", "importedAt", "category", "tier", "publisher"):
        assert key in entry
    assert lock_doc["skills"]["alpha-skill"]["localOverrides"] is True

    rows = {r["id"]: r for r in json.loads(registry.read_text(encoding="utf-8"))}
    for sid in ("alpha-skill", "beta-skill"):
        row = rows[sid]
        assert row["category"] and row["tier"] and row["publisher"] and row["source_path"] and row["hash"]
    # curated description and tags preserved for the pre-existing row
    assert rows["alpha-skill"]["description"] == "local curated"
    assert "curated" in rows["alpha-skill"]["tags"]


def test_importer_is_idempotent(tmp_path):
    from distr.core.skills.importer import import_skills

    refs = tmp_path / "references"
    _make_reference_repo(refs, "google-skills", {"gamma-skill": "Use when gamma."})
    kwargs = dict(
        refs_root=refs,
        skills_dir=tmp_path / "skills",
        registry_path=tmp_path / "skills_registry.json",
        lock_path=tmp_path / "skills-lock.json",
    )
    first = import_skills(**kwargs)
    second = import_skills(**kwargs)
    assert first["counts"]["imported_new"] == 1
    assert second["counts"]["imported_new"] == 0
    assert second["counts"]["adopted_identical"] == 1


def test_importer_dedupes_across_sources_by_priority(tmp_path):
    from distr.core.skills.importer import SOURCE_SPECS, discover

    refs = tmp_path / "references"
    _make_reference_repo(refs, "google-skills", {"dup-skill": "Use when google."})
    _make_reference_repo(refs, "addyosmani-agent-skills", {"dup-skill": "Use when addy."})
    discovered, skipped, _commits = discover(refs)
    ids = [s.skill_id for s in discovered]
    assert ids.count("dup-skill") == 1
    winner = next(s for s in discovered if s.skill_id == "dup-skill")
    priority = {s["repo"]: s["priority"] for s in SOURCE_SPECS}
    assert priority[winner.repo] == 10  # google-skills wins
    assert any(item.get("reason") == "duplicate-id" for item in skipped)


# ------------------------------------------------------------------ router


def test_router_ranks_expected_skill_and_caps_limit():
    from distr.core.skills.router import route_skills

    hits = route_skills("Send an email with Gmail", limit=3)
    assert 1 <= len(hits) <= 3
    assert hits[0].id == "gws-gmail-send"
    assert hits[0].why

    hits2 = route_skills("Deploy a container to Cloud Run", limit=3)
    assert any(h.id == "cloud-run-basics" for h in hits2)
    assert route_skills("", limit=3) == []


# ------------------------------------------------------------------ evals


def test_skill_evals_detect_pass_and_fail(tmp_path):
    from distr.core.skills.evals import evaluate_case, run_suite

    cases_dir = tmp_path / "evals"
    cases_dir.mkdir()
    (cases_dir / "gws-gmail-send.json").write_text(
        json.dumps(
            {
                "skill_name": "gws-gmail-send",
                "trigger": {
                    "positive": [{"prompt": "Send an email with Gmail", "top_k": 3}],
                    "negative": [{"prompt": "Create calendar events from a sheet",
                                  "owner": "recipe-create-events-from-sheet"}],
                },
            }
        ),
        encoding="utf-8",
    )
    report = run_suite(evals_dir=cases_dir)
    assert report["totals"]["positive_passed"] == 1
    assert report["totals"]["negative_passed"] == 1
    assert report["failures"] == []

    failing = evaluate_case(
        {
            "skill_name": "gws-gmail-send",
            "trigger": {"positive": [{"prompt": "Download a YouTube video transcript with yt-dlp", "top_k": 1}]},
        }
    )
    assert failing and failing[0].passed is False


def test_committed_catalog_evals_pass():
    from distr.core.skills.evals import run_suite

    report = run_suite()
    assert report["cases_files"] >= 16
    assert len(report["skills_evaluated"]) >= 15
    assert report["failures"] == [], report["failures"][:5]
    assert report["totals"]["fire_accuracy"] >= 0.9
    assert report["totals"]["false_fire_pass_rate"] >= 0.95


# ------------------------------------------------------------------ doctor + lock


def test_doctor_flags_hash_mismatch_and_own_skill_sections(tmp_path):
    from distr.core.skills.doctor import catalog_doctor

    skills_dir = tmp_path / "skills"
    _write(skills_dir / "own-skill" / "SKILL.md",
           "---\nname: own-skill\ndescription: Use when testing. Skip elsewhere.\n---\n# own\n")
    registry = tmp_path / "skills_registry.json"
    registry.write_text(json.dumps([{
        "id": "own-skill", "name": "own-skill", "description": "Use when testing.",
        "path": "own-skill", "source": "local", "editable": True, "tags": ["local"],
        "category": "harness", "tier": "atomic", "publisher": "decisionsai",
        "source_path": "skills/own-skill/SKILL.md",
    }]), encoding="utf-8")
    lock = tmp_path / "skills-lock.json"
    lock.write_text(json.dumps({"version": 2, "skills": {}}), encoding="utf-8")

    result = catalog_doctor(
        skills_dir=skills_dir, registry_path=registry, lock_path=lock, check_hashes=True
    )
    checks = {f["check"] for f in result["findings"]}
    assert "missing-hash" in checks
    assert "own-missing-red-flags" in checks
    assert "own-missing-verification" in checks
    assert result["passed"] is False


def test_update_skill_refuses_local_edits(tmp_path):
    from distr.core.skills.doctor import update_skill
    from distr.core.skills.importer import import_skills

    refs = tmp_path / "references"
    _make_reference_repo(refs, "google-skills", {"delta-skill": "Use when delta."})
    skills_dir = tmp_path / "skills"
    registry = tmp_path / "skills_registry.json"
    lock = tmp_path / "skills-lock.json"
    import_skills(refs_root=refs, skills_dir=skills_dir, registry_path=registry, lock_path=lock)

    # untouched → update succeeds
    res_ok = update_skill("delta-skill", refs_root=refs, skills_dir=skills_dir,
                          registry_path=registry, lock_path=lock)
    assert res_ok["updated"] is True

    # edit locally then change upstream → update must refuse
    target = skills_dir / "delta-skill" / "SKILL.md"
    target.write_text(target.read_text(encoding="utf-8") + "\nlocal edit\n", encoding="utf-8")
    _write(refs / "google-skills" / "skills" / "delta-skill" / "SKILL.md",
           "---\nname: delta-skill\ndescription: Use when delta v2.\n---\n# delta v2\n")
    res_refused = update_skill("delta-skill", refs_root=refs, skills_dir=skills_dir,
                               registry_path=registry, lock_path=lock)
    assert res_refused["updated"] is False
    assert res_refused["reason"] == "local-edits-detected"


# ------------------------------------------------------------------ MCP surface


def test_mcp_tools_route_skills_and_retrieve_instructions():
    from distr.core.mcp_server.tools import NATIVE_TOOLS, RelayContext, call_exposed_tool

    assert "decisions_route_skills" in NATIVE_TOOLS
    assert "decisions_retrieve_instructions" in NATIVE_TOOLS

    ctx = RelayContext(relay=False)
    routed = call_exposed_tool(ctx, "decisions_route_skills", {"query": "Send an email with Gmail", "limit": 3})
    assert routed["is_error"] is False
    payload = json.loads(routed["text"])
    assert payload["skills"] and payload["skills"][0]["id"] == "gws-gmail-send"

    instr = call_exposed_tool(ctx, "decisions_retrieve_instructions", {"group": "skills"})
    assert instr["is_error"] is False
    text = json.loads(instr["text"])["instructions"]
    assert "decisions_route_skills" in text

    groups = json.loads(call_exposed_tool(ctx, "decisions_retrieve_instructions", {})["text"])
    assert any(g["group"] == "skills" for g in groups["groups"])

    unknown = json.loads(call_exposed_tool(ctx, "decisions_retrieve_instructions", {"group": "nope"})["text"])
    assert "error" in unknown


def test_router_skill_is_catalogued_with_contract_sections():
    from distr.core.skills.catalog import registry_entry_for

    row = registry_entry_for("decisions-skills")
    assert row is not None
    text = (ROOT / "skills" / "decisions-skills" / "SKILL.md").read_text(encoding="utf-8")
    assert "## Red Flags" in text and "## Verification" in text
