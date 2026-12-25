"""Phase 8 tests: federated catalog + ECC audit, tiers, context index, revert-by-track, CLI standard."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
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
    monkeypatch.setenv("DECISIONS_CODEGRAPH_DB", str(tmp_path / "graph.sqlite"))
    return tmp_path


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=30, check=True)
    return (proc.stdout or "").strip()


def _git_repo(base: Path, *, test_passes: bool = True) -> tuple[Path, list[str], str]:
    repo = base / "gitrepo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.test")
    _git(repo, "config", "user.name", "Test")
    (repo / "README.md").write_text("# Repo\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_ok.py").write_text(
        "def test_ok():\n    assert 1 == 1\n" if test_passes else "def test_ok():\n    assert 1 == 2\n",
        encoding="utf-8")
    (repo / "pytest.ini").write_text("[pytest]\ntestpaths = tests\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    base_sha = _git(repo, "rev-parse", "HEAD")
    commits = []
    for index in (1, 2, 3):
        (repo / f"feature_{index}.txt").write_text(f"feature {index}\n", encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", f"track {index}")
        commits.append(_git(repo, "rev-parse", "HEAD"))
    (repo / "unrelated.txt").write_text("keep me\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "unrelated")
    return repo, commits, base_sha


# ------------------------------------------------------------------ federation


def test_federated_catalog_has_900_plus_rows_with_provenance_and_tiers():
    from distr.core.skills.federation import (
        conflict_report,
        federated_catalog,
        load_proficiency,
        origin_for,
        tier_counts,
    )

    rows = federated_catalog()
    assert len(rows) >= 900, len(rows)
    for row in rows:
        for field in ("id", "name", "source", "origin", "tier", "category", "hash", "publisher", "proficiency"):
            assert field in row, (row.get("id"), field)
        assert row["origin"] in {"native", "ecc", "imported", "community", "external"}
        assert row["tier"] in {"atomic", "hub", "persona", "recipe", "workflow"}
    tiers = tier_counts(rows)
    assert tiers.get("persona", 0) >= 20  # 10 imported workspace personas + 10 native
    assert tiers.get("recipe", 0) >= 61  # 41 imported + 20 native recipes
    assert tiers.get("workflow", 0) >= 6
    native_personas = [r for r in rows if str(r["id"]).startswith("persona-") and r["origin"] == "native"]
    native_recipes = [r for r in rows if str(r["id"]).startswith("recipe-") and r["origin"] == "native"]
    assert len(native_personas) == 10 and len(native_recipes) == 20
    conflicts = conflict_report()
    assert conflicts["precedence"] == "native > ecc > imported"
    assert isinstance(conflicts["native_over_ecc"], list)
    # provenance: ECC rows carry vendor hashes; native rows carry registry hashes
    ecc_rows = [r for r in rows if r["origin"] == "ecc"]
    assert ecc_rows and all(r["hash"] for r in ecc_rows)
    assert all(r["hash"] for r in rows if r["origin"] == "native")
    assert len(load_proficiency()) == 20


def test_ecc_audit_marks_top20_and_router_requires_explicit_request_for_unverified():
    from distr.core.skills.ecc_audit import PROFICIENCY_FILE
    from distr.core.skills.federation import federated_catalog, routable_ids
    from distr.core.skills.router import route_skills

    assert PROFICIENCY_FILE.is_file()
    audit = json.loads(PROFICIENCY_FILE.read_text(encoding="utf-8"))
    assert audit["evaluated"] == 20
    assert all(row["proficiency"] in {"verified", "untested", "redundant"} for row in audit["skills"])
    assert sum(audit["proficiency_counts"].values()) == 20
    md = next((ROOT / "docs" / "release-evidence").glob("*-ecc-skill-audit.md"))
    assert "ECC skill audit" in md.read_text(encoding="utf-8")

    rows = federated_catalog()
    ecc = [r for r in rows if r["origin"] == "ecc"]
    verified = {r["id"] for r in ecc if r["proficiency"] == "verified"}
    unverified = [r for r in ecc if r["proficiency"] != "verified"]
    assert len(verified) == audit["proficiency_counts"].get("verified", 0)
    assert len(unverified) == len(ecc) - len(verified)
    # router surface shrinks: only verified ECC skills + explicit-name matches are routable
    assert len(routable_ids()) == len(rows) - len(unverified)
    assert len(routable_ids()) < len(rows)

    sample = next(r for r in unverified if r.get("description"))
    desc = " ".join(str(sample["description"]).split()[:18])
    generic = [h.id for h in route_skills(desc, limit=5)]
    assert sample["id"] not in generic, f"unverified ECC skill {sample['id']} routed generically"
    explicit = [h.id for h in route_skills(sample["id"], limit=5)]
    assert sample["id"] in explicit, f"explicitly named ECC skill {sample['id']} did not route"
    # verified ECC skills still route on their description
    if verified:
        v_row = next(r for r in ecc if r["id"] in verified)
        v_desc = " ".join(str(v_row.get("description") or "").split()[:18])
        assert any(h.id == v_row["id"] for h in route_skills(v_desc, limit=5)) or not v_desc


# ------------------------------------------------------------------ context index


def test_context_index_build_and_freshness_detection(tmp_path):
    from distr.core.harness.context_index import build_context_index, check_context_index
    from distr.core.trust.context import context_index_freshness, require_context_index_fresh

    repo = tmp_path / "ctxrepo"
    (repo / ".decisions").mkdir(parents=True)
    (repo / "design").mkdir()
    (repo / ".decisions" / "router.md").write_text("# router\n- project_id: 9\n- kanban_board_id: 13\n", encoding="utf-8")
    (repo / ".decisions" / "agents.md").write_text("# agents\n", encoding="utf-8")
    (repo / "design" / "DESIGN.md").write_text("---\nname: X\n---\n## Overview\nx\n", encoding="utf-8")
    (repo / "AGENTS.md").write_text("# agents entry\n", encoding="utf-8")
    built = build_context_index(repo)
    assert built["files"] >= 4
    index = repo / ".decisions" / "context" / "index.md"
    assert index.is_file() and "Context index" in index.read_text(encoding="utf-8")
    assert (repo / ".decisions" / "context" / "manifest.json").is_file()
    assert check_context_index(repo)["ok"] is True
    assert context_index_freshness(repo)["ok"] is True
    assert require_context_index_fresh(repo)["ok"] is True

    # dry-run does not write
    dry = build_context_index(repo, dry_run=True)
    assert dry["dry_run"] is True

    # editing a source makes the index stale with the changed file listed
    (repo / "design" / "DESIGN.md").write_text("---\nname: X\n---\n## Overview\nchanged\n", encoding="utf-8")
    fresh = check_context_index(repo)
    assert fresh["ok"] is False and fresh["stale"] is True
    assert "design/DESIGN.md" in fresh["changed"]
    with pytest.raises(RuntimeError, match="context index is stale"):
        require_context_index_fresh(repo)
    (repo / "extra.md").write_text("new doc\n", encoding="utf-8")
    rebuilt = build_context_index(repo)
    assert check_context_index(repo)["ok"] is True and rebuilt["files"] >= 4


# ------------------------------------------------------------------ revert-by-track


def test_revert_safe_reverts_exactly_track_and_runs_tests(tmp_path):
    from distr.core.trust.receipts import load_receipts, verify_receipt_chain
    from distr.core.workflow.revert import list_tracks, record_track, revert_card

    repo, commits, base_sha = _git_repo(tmp_path)
    record_track(repo, "track-1", card_id="card-1", phase="implement", task="add feature files",
                 commits=commits, files=["feature_1.txt", "feature_2.txt", "feature_3.txt"],
                 base_sha=base_sha)
    result = revert_card(repo, "card-1", strategy="safe")
    assert result["ok"] is True, result
    assert len(result["commits"]) == 3
    assert result["tests"]["ran"] and result["tests"]["passed"]
    for index in (1, 2, 3):
        assert not (repo / f"feature_{index}.txt").exists()
    assert (repo / "unrelated.txt").is_file(), "unrelated commit must remain"
    assert (repo / "README.md").is_file()
    assert result["card_state"] == "reverted"
    states = (repo / ".decisions" / "card_states.jsonl").read_text(encoding="utf-8")
    assert "card-1" in states and '"state": "reverted"' in states
    assert list_tracks(repo)[0]["status"] == "reverted"
    rows = [r for r in load_receipts() if r.get("event") == "track_reverted"]
    assert rows and rows[-1]["payload"]["ok"] is True and rows[-1]["payload"]["commits"] == result["commits"]
    assert result["receipt_id"] and verify_receipt_chain()["ok"] is True


def test_revert_refuses_wrong_card_dirty_tree_and_rolls_back_failed_tests(tmp_path):
    from distr.core.workflow.revert import RevertError, record_track, revert_card

    repo, commits, base_sha = _git_repo(tmp_path)
    record_track(repo, "track-1", card_id="card-1", commits=commits, base_sha=base_sha,
                 files=["feature_1.txt"], test_command=[sys.executable, "-m", "pytest", "-q"])

    with pytest.raises(RevertError, match="no track recorded"):
        revert_card(repo, "card-unknown", strategy="safe")

    head = _git(repo, "rev-parse", "HEAD")
    dry = revert_card(repo, "card-1", strategy="safe", dry_run=True)
    assert dry["dry_run"] is True and dry["commits"] == list(reversed(commits))
    assert _git(repo, "rev-parse", "HEAD") == head
    assert (repo / "feature_1.txt").is_file()

    # dirty tracked working tree refuses
    (repo / "README.md").write_text("dirty\n", encoding="utf-8")
    with pytest.raises(RevertError, match="working tree is not clean"):
        revert_card(repo, "card-1", strategy="safe")
    _git(repo, "checkout", "--", "README.md")

    # failing test command restores the original HEAD and reports failure
    failed = revert_card(repo, "card-1", strategy="safe",
                         test_command=[sys.executable, "-c", "import sys; sys.exit(1)"])
    assert failed["ok"] is False and failed["tests"]["passed"] is False
    assert failed["restored_after_test_failure"] is True
    assert _git(repo, "rev-parse", "HEAD") == head
    assert (repo / "feature_1.txt").is_file(), "tests failed → files restored"


def test_revert_hard_resets_to_base_sha(tmp_path):
    from distr.core.workflow.revert import record_track, revert_card

    repo, commits, base_sha = _git_repo(tmp_path)
    record_track(repo, "track-1", card_id="card-1", commits=commits, base_sha=base_sha,
                 files=["feature_1.txt"])
    # hard reset to base_sha (before track commits; unrelated commit is after and is also dropped)
    result = revert_card(repo, "card-1", strategy="hard", test_command=[sys.executable, "-c", "pass"])
    assert result["ok"] is True and result["strategy"] == "hard"
    assert _git(repo, "rev-parse", "HEAD") == base_sha
    assert not (repo / "feature_1.txt").exists()


# ------------------------------------------------------------------ CLI standard


def _cli(argv: list[str]) -> tuple[int, dict]:
    from distr.core.cli import run

    payload, code = run(argv)
    assert isinstance(payload, dict)
    return code, payload


def test_cli_json_and_dry_run_mutates_nothing(tmp_path):
    from distr.core.cli import _extract_globals, run  # noqa: F401

    # skills list JSON contract
    code, payload = _cli(["skills", "list", "--json"])
    assert code == 0 and payload["total"] >= 900
    assert all({"source", "hash", "tier"} <= set(row) for row in payload["skills"])
    # flags may appear anywhere and are stripped before parsing
    rest, as_json, dry = _extract_globals(["skills", "--json", "list", "--dry-run"])
    assert rest == ["skills", "list"] and as_json and dry
    code2, payload2 = _cli(["mcp", "list", "--profile", "minimal", "--json"])
    assert code2 == 0 and payload2["count"] <= 8
    code3, payload3 = _cli(["design", "lint", "design/DESIGN.md", "--json"])
    assert code3 == 0 and payload3["summary"]["errors"] == 0
    code4, payload4 = _cli(["policy", "check", "--tool", "decisions_status", "--mode", "default", "--json"])
    assert code4 == 0 and payload4["decision"] == "allow"

    # dry-run: revert on a git repo mutates nothing
    repo, commits, base_sha = _git_repo(tmp_path, test_passes=True)
    from distr.core.workflow.revert import record_track

    record_track(repo, "track-1", card_id="card-1", commits=commits, base_sha=base_sha,
                 files=["feature_1.txt"], test_command=[sys.executable, "-c", "pass"])
    head = _git(repo, "rev-parse", "HEAD")
    code, payload = _cli(["revert", "run", "card-1", "--root", str(repo), "--dry-run", "--json"])
    assert code == 0 and payload["dry_run"] is True and payload["ok"] is True
    assert _git(repo, "rev-parse", "HEAD") == head and (repo / "feature_1.txt").is_file()

    # dry-run: drift --create-cards writes neither report nor cards
    dr_repo = tmp_path / "driftrepo"
    dr_repo.mkdir()
    (dr_repo / "docs").mkdir()
    (dr_repo / "docs" / "spec.md").write_text("Missing `app/ghost.py`.\n", encoding="utf-8")
    code, payload = _cli(["drift", str(dr_repo), "--create-cards", "--dry-run", "--json"])
    assert code == 0 and payload["dry_run"] is True and payload["count"] >= 1
    assert list(dr_repo.glob("*_DRIFT_REPORT.md")) == []
    assert not (tmp_path / "trust" / "drift_cards.jsonl").exists()

    # dry-run: design export / capture / fix write nothing
    out_dir = tmp_path / "export-dry"
    code, payload = _cli(["design", "export", "design/DESIGN.md", "--out", str(out_dir), "--dry-run", "--json"])
    assert code == 0 and payload["dry_run"] is True and not out_dir.exists()
    cap_dir = tmp_path / "cap-dry"
    code, payload = _cli(["design", "capture", "tests/fixtures/design/site-a.html",
                          "--out", str(cap_dir), "--dry-run", "--json"])
    assert code == 0 and payload["dry_run"] is True and not cap_dir.exists()

    # dry-run: context index and graph index write nothing
    ctx_repo = tmp_path / "ctx-dry"
    (ctx_repo / ".decisions").mkdir(parents=True)
    (ctx_repo / ".decisions" / "router.md").write_text("- project_id: 9\n", encoding="utf-8")
    code, payload = _cli(["context", "index", "--root", str(ctx_repo), "--dry-run", "--json"])
    assert code == 0 and payload["dry_run"] is True
    assert not (ctx_repo / ".decisions" / "context" / "index.md").exists()
    graph_db = tmp_path / "never.sqlite"
    os.environ["DECISIONS_CODEGRAPH_DB"] = str(graph_db)
    code, payload = _cli(["graph", "index", "--root", "tests/fixtures/codegraph/py-repo", "--dry-run", "--json"])
    assert code == 0 and payload["dry_run"] is True and not graph_db.exists()

    # refusal exit code 1 with JSON error envelope (wrong card)
    code, payload = _cli(["revert", "run", "nope", "--root", str(repo), "--json"])
    assert code == 1 and payload["error"] == "refused"

    # unknown command / usage error → exit 2 JSON
    payload, code = run(["skills", "bogus-action"])
    assert code == 2 and payload["error"] == "usage"


def test_cli_lint_script_passes_on_probe_subset(tmp_path):
    spec = importlib.util.spec_from_file_location("cli_lint", ROOT / "scripts" / "cli_lint.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    # validate the probe list is well-formed without spawning all 54 subprocesses
    probes = module.probes(tmp_path)
    assert len(probes) >= 20
    groups = {p["argv"][0] for p in probes}
    assert {"skills", "mcp", "graph", "drift", "design", "revert", "context", "policy"} <= groups
    assert all("--json" in p["argv"] for p in probes)
    dry = [p for p in probes if p["dry"]]
    assert all("--dry-run" in p["argv"] for p in dry) and len(dry) >= 8
    # run a subset through the real script
    original = module.probes
    module.probes = lambda _tmp: [p for p in probes if p["name"] in
                                  {"skills.list", "mcp.list", "design.lint", "context.check"}]
    try:
        rc = module.main(["--json", "--out", str(tmp_path / "cli-lint.json")])
    finally:
        module.probes = original
    assert rc == 0
    data = json.loads((tmp_path / "cli-lint.json").read_text(encoding="utf-8"))
    assert data["ok"] is True and data["probes"] == 4
