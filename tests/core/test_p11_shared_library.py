"""P11 tests: cross-harness recursion capability, shared library, overlays, export/merge."""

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
    monkeypatch.setenv("DECISIONS_TRUST_DIR", str(tmp_path / "trust"))
    monkeypatch.setenv("DECISIONS_POLICY_STATE", str(tmp_path / "policy.json"))
    monkeypatch.setenv("DECISIONS_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("DECISIONS_MW_RECEIPTS", str(tmp_path / "receipts.jsonl"))
    monkeypatch.delenv("DECISIONS_HARNESS_LIBRARY", raising=False)
    monkeypatch.delenv("DECISIONS_HARNESS_LIBRARY_DIR", raising=False)
    return tmp_path


def _stub_llm(monkeypatch):
    def fake_stream(p, m, messages, settings):
        yield json.dumps({"accept": True,
                          "edits": {"tool_guidance.normalize_queries": True},
                          "why": "failure traces show typo tokens; normalize queries"})

    monkeypatch.setattr("distr.core.settings.load_settings_from_db", lambda: {})
    monkeypatch.setattr("distr.core.llm_factory.resolve_llm_candidates",
                        lambda settings: [("openrouter", "gpt-4o-mini")])
    monkeypatch.setattr("distr.core.llm_factory.create_stream", fake_stream)


@pytest.mark.parametrize("harnesses,overlay_paths", [
    (["cursor", "claude-code"], {".cursor/rules/decisions-harness.mdc",
                                 ".claude/decisions-harness.md"}),
    (["codex"], {"home/.codex/decisions-harness.md"}),
    (["gemini"], {".gemini/decisions-harness.md"}),
])
def test_substrate_install_exposes_recursion_and_overlay_per_harness(tmp_path, harnesses,
                                                                     overlay_paths):
    from distr.core.substrate import install_substrate, substrate_status, verify_substrate

    repo = tmp_path / "repo"
    repo.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    result = install_substrate(repo, harnesses, home=home)
    assert set(result["overlays"]) == set(harnesses)
    for rel in overlay_paths:
        path = (home / rel[len("home/"):]) if rel.startswith("home/") else (repo / rel)
        assert path.is_file(), path
        text = path.read_text(encoding="utf-8")
        assert "decisions-harness:managed" in text
        assert "decisions_harness_improve" in text
        assert "decisions harness run" in text
    verification = verify_substrate(repo, home=home)
    assert verification["ok"] is True
    assert set(verification["capabilities"]) >= {"recursion", "library", "overlay"}
    for name in harnesses:
        check = verification["harnesses"][name]
        assert check["ok"] and check["recursion_ok"] and check["overlay_ok"]
        skill = check["skill_ok"]
        assert skill is True
    # router skill advertises recursion + shared library for each harness
    manifest = json.loads((repo / ".decisions" / "substrate.json").read_text(encoding="utf-8"))
    assert "recursion" in manifest["capabilities"] and "library" in manifest["capabilities"]
    for name in harnesses:
        skill_path = Path(manifest["harnesses"][name]["skills"])
        text = skill_path.read_text(encoding="utf-8")
        assert "decisions_harness_improve" in text
        assert "harness run" in text and ".decisions/harness/library" in text
        assert manifest["harnesses"][name]["overlay"].endswith(
            ".cursor/rules/decisions-harness.mdc" if name == "cursor" else
            (".claude/decisions-harness.md" if name == "claude-code" else
             ("decisions-harness.md" if name in ("codex", "gemini") else "")))
    # auto-detect with 2 markers wires both and verifies
    auto_repo = tmp_path / "auto"
    (auto_repo / ".cursor").mkdir(parents=True)
    (auto_repo / ".gemini").mkdir(parents=True)
    auto_home = tmp_path / "auto-home"
    auto_home.mkdir()
    auto = install_substrate(auto_repo, ["auto"], home=auto_home)
    assert set(auto["harnesses"]) == {"cursor", "gemini"}
    assert verify_substrate(auto_repo, home=auto_home)["ok"] is True
    status = substrate_status(auto_repo, home=auto_home)
    assert sorted(status["wired"]) == ["cursor", "gemini"]


def test_cross_harness_runs_share_one_library_and_second_reads_entries(tmp_path, monkeypatch):
    from distr.core.harness.action import run_harness_action
    from distr.core.harness.library import Library, library_root_for

    _stub_llm(monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    from distr.core.substrate import install_substrate

    install_substrate(repo, ["cursor", "claude-code"], home=home)
    # two different harnesses/surfaces invoke the shared action on the same workspace
    first = run_harness_action({"task_id": "noisy-code-review", "mode": "parallel", "k": 1,
                                "workers": 1, "root": str(repo)})
    assert first["ok"] and first["library"]["recorded"] is True
    assert Path(first["library_root"]) == repo / ".decisions" / "harness" / "library"
    second = run_harness_action({"task_id": "noisy-bigquery", "mode": "sequential", "k": 1,
                                 "workers": 1, "root": str(repo)})
    assert second["ok"] and second["library"]["recorded"] is True
    lib = Library(library_root_for(repo), "code-review")
    assert lib.exists() and "noisy-code-review" in lib.entries()
    # index built from disk lists the lesson
    idx = lib.index.read_text(encoding="utf-8")
    assert "noisy-code-review" in idx and "cue:" in idx
    manifests = list((lib.dir / "harnesses").rglob("entry.json"))
    assert manifests and json.loads(manifests[0].read_text(encoding="utf-8"))["content_hash"]
    # CLI library reports both domains + entries
    from distr.core.cli import run

    payload, code = run(["harness", "library", "--root", str(library_root_for(repo)), "--json"])
    assert code == 0 and payload["entry_count"] >= 2 and set(payload["domains"]) == {
        "code-review", "data-query"}


def test_library_export_merge_dedupes_and_rejects_contaminated(tmp_path):
    from distr.core.harness.library import (Library, export_library, merge_library)
    from distr.core.harness.tree import DEFAULT_TREE

    src = tmp_path / "src"
    lib = Library(src, "code-review")
    lesson = {"cue": "typo tokens", "lesson": "normalize queries",
              "evidence": "base_ok=False final_ok=True", "confidence": "high"}
    lib.add("task-a", DEFAULT_TREE, why="contrast", label="parallel-k1", run_id="r1", lesson=lesson)
    out = tmp_path / "bundle.json"
    dry = export_library(src, out, dry_run=True)
    assert dry["dry_run"] is True and not out.exists()
    real = export_library(src, out)
    assert real["entries"] == 1 and out.is_file()
    dst = tmp_path / "dst"
    merged = merge_library(out, dst)
    assert merged["added"] == 1 and merged["duplicates"] == 0
    again = merge_library(out, dst)
    assert again["added"] == 0 and again["duplicates"] == 1
    dst_lib = Library(dst, "code-review")
    assert dst_lib.entries() == ["task-a"]
    assert "Transferable lesson" in (dst_lib.entry_dir("task-a") / "EXPERIENCE.md").read_text(encoding="utf-8")
    assert "normalize queries" in (dst_lib.entry_dir("task-a") / "EXPERIENCE.md").read_text(encoding="utf-8")

    # contaminated bundle is rejected before any write
    bad = json.loads(out.read_text(encoding="utf-8"))
    bad["entries"][0]["experience_md"] += "\ngrader verdict: passed\n"
    bad_path = tmp_path / "bad.json"
    bad_path.write_text(json.dumps(bad), encoding="utf-8")
    with pytest.raises(ValueError, match="contamination"):
        merge_library(bad_path, tmp_path / "dst2")
    assert not (tmp_path / "dst2").exists()
    # CLI merge surfaces the rejection with a findings exit code
    from distr.core.cli import run

    payload, code = run(["harness", "library", "--merge", str(bad_path), "--into",
                         str(tmp_path / "dst3"), "--json"])
    assert code == 1 and payload["error"] == "contamination_or_invalid"


def test_library_kill_switch_and_cap_prune(tmp_path, monkeypatch):
    from distr.core.harness import library as lib_mod
    from distr.core.harness.action import run_harness_action
    from distr.core.harness.library import Library
    from distr.core.harness.tree import DEFAULT_TREE

    _stub_llm(monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setenv("DECISIONS_HARNESS_LIBRARY", "0")
    result = run_harness_action({"task_id": "noisy-code-review", "mode": "parallel", "k": 1,
                                 "workers": 1, "root": str(repo)})
    assert result["ok"] is True
    assert result["library_enabled"] is False
    assert result["library"]["recorded"] is False and result["library"]["reason"] == "library_disabled"
    assert not (repo / ".decisions" / "harness" / "library").exists()
    monkeypatch.delenv("DECISIONS_HARNESS_LIBRARY", raising=False)

    # cap pruning keeps highest confidence entries
    monkeypatch.setattr(lib_mod, "MAX_ENTRIES_PER_DOMAIN", 2)
    lib = Library(tmp_path / "cap", "data-query")
    for idx, conf in enumerate(("low", "high", "medium")):
        lesson = {"cue": f"c{idx}", "lesson": f"l{idx}", "evidence": f"e{idx}", "confidence": conf}
        lib.add(f"task-{idx}", DEFAULT_TREE, lesson=lesson)
    entries = lib.entries()
    assert len(entries) == 2
    names_by_conf = {m.get("task_id"): m.get("confidence") for m in
                     (lib._read_manifest(n) for n in entries)}
    assert set(names_by_conf.values()) == {"high", "medium"}
    assert (tmp_path / "cap" / "data-query" / "INDEX.md").is_file()
