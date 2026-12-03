from __future__ import annotations

from pathlib import Path


def test_community_skills_pack_projects(tmp_path, monkeypatch):
    from distr.core.community_skills_pack import ensure_community_skills_pack_setup

    monkeypatch.setattr(
        "distr.core.community_skills_pack.detected_harnesses",
        lambda: {"codex": True, "cursor": False, "claude": False, "pi": False},
    )
    result = ensure_community_skills_pack_setup(home=tmp_path, run_full=False)
    assert result["vendor_ready"] is True
    assert result["skill_count"] >= 10
    assert (tmp_path / "plugins" / "decisions-codex" / "skills" / "humanizer" / "SKILL.md").is_file()
    assert (tmp_path / "plugins" / "decisions-codex" / "skills" / "last30days" / "SKILL.md").is_file()
    assert (tmp_path / ".decisions" / "community-skills-pack-state.json").is_file()


def test_merge_community_adds_humanizer_for_content():
    from distr.core.community_skills_pack import merge_community_pre_chain

    chain = merge_community_pre_chain(["article-writing"], project_folder="")
    assert "humanizer" in chain
    assert "article-writing" in chain


def test_ui_specialists_are_discoverable_through_the_shared_harness(tmp_path, monkeypatch):
    from distr.core.community_skills_pack import ensure_community_skills_pack_setup
    from distr.core.skills.catalog import skill_directory_for_id

    monkeypatch.setattr(
        "distr.core.community_skills_pack.detected_harnesses",
        lambda: {"codex": True, "claude": True, "cursor": True, "grok": True},
    )
    ensure_community_skills_pack_setup(home=tmp_path)

    for harness in (".codex", ".claude", ".cursor"):
        skills = tmp_path / harness / "skills"
        ui_router = (skills / "ui-ux-system" / "SKILL.md").read_text(encoding="utf-8")
        for skill_id in (
            "impeccable", "design-taste-frontend", "unslop",
            "extract-design", "modern-web-guidance", "playwright-cli",
        ):
            assert f"`{skill_id}`" in ui_router
            skill_md = skills / skill_id / "SKILL.md"
            assert skill_md.resolve().parent == skill_directory_for_id(skill_id)
            assert f"name: {skill_id}" in skill_md.read_text(encoding="utf-8")
    for path in (tmp_path / ".codex" / "AGENTS.md", tmp_path / ".claude" / "CLAUDE.md"):
        assert "read `~/.agents/skills/ui-ux-system/SKILL.md`" in path.read_text(encoding="utf-8")


def test_design_startup_instructions_preserve_operator_rules(tmp_path, monkeypatch):
    from distr.core.community_skills_pack import ensure_community_skills_pack_setup

    monkeypatch.setattr("distr.core.community_skills_pack.detected_harnesses", lambda: {"codex": True})
    override = tmp_path / ".codex" / "AGENTS.override.md"
    override.parent.mkdir()
    override.write_text("Existing user instructions.\n", encoding="utf-8")
    ensure_community_skills_pack_setup(home=tmp_path)
    first = override.read_text(encoding="utf-8")
    assert first.startswith("Existing user instructions.\n")
    assert first.count("<!-- >>> decisions-ui-ux >>> -->") == 1
    ensure_community_skills_pack_setup(home=tmp_path)
    assert override.read_text(encoding="utf-8") == first
    assert not (override.parent / "AGENTS.md").exists()


def test_ui_specialists_are_available_when_only_grok_is_installed(tmp_path, monkeypatch):
    from distr.core.community_skills_pack import ensure_community_skills_pack_setup

    monkeypatch.setattr(
        "distr.core.community_skills_pack.detected_harnesses",
        lambda: {"grok": True},
    )
    ensure_community_skills_pack_setup(home=tmp_path)

    skills = tmp_path / ".cursor" / "skills"
    for skill_id in ("ui-ux-system", "unslop", "extract-design", "modern-web-guidance", "playwright-cli"):
        assert (skills / skill_id / "SKILL.md").is_file()


def test_merge_community_adds_taste_skill_for_design_prompts():
    from distr.core.community_skills_pack import merge_community_pre_chain

    chain = merge_community_pre_chain(["design-taste", "anti-slop"], project_folder="")
    assert "design-taste-frontend" in chain
    assert "decisions-design-aesthetics" in chain
