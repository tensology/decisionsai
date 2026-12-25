"""Phase 5 (RANGE B — Autonomy): Desktop Action Guard with human takeover + categorized sync paths."""

from __future__ import annotations

from distr.core.mempalace.bootstrap import reference_mempalace_root
from distr.core.plugins.paths import (
    agent_reach_reference_dir,
    builderio_skills_reference_dir,
    yt_dlp_reference_dir,
)
from distr.core.substrate.desktop_guard import evaluate_desktop_action


def test_desktop_guard_yields_immediately_on_human_takeover():
    res = evaluate_desktop_action(action="click", target_app="Safari", human_active=True)
    assert res["allowed"] is False
    assert res["reason"] == "human_takeover_yield"


def test_desktop_guard_blocks_protected_credential_apps():
    res = evaluate_desktop_action(action="type", target_app="1Password", text="hello")
    assert res["allowed"] is False
    assert res["reason"] == "protected_credential_app"
    assert res["requires_confirmation"] is True


def test_desktop_guard_gates_destructive_shortcuts_and_commands():
    r1 = evaluate_desktop_action(action="shortcut", target_app="Finder", shortcut="cmd+q")
    assert r1["allowed"] is False
    assert r1["requires_confirmation"] is True

    r2 = evaluate_desktop_action(action="type", target_app="Terminal", text="rm -rf /tmp/demo")
    assert r2["allowed"] is False
    assert r2["requires_confirmation"] is True

    r3 = evaluate_desktop_action(action="shortcut", target_app="Finder", shortcut="cmd+q", confirmed=True)
    assert r3["allowed"] is True
    assert r3["reason"] == "confirmed_destructive"


def test_desktop_guard_allows_read_only_observations():
    res = evaluate_desktop_action(action="read_accessibility_tree", target_app="Safari")
    assert res["allowed"] is True
    assert res["reason"] == "read_only_observation"


def test_reference_paths_point_to_categorized_references_folder():
    assert "references/Agents & Harnesses/mempalace" in reference_mempalace_root().as_posix()
    assert "references/Video, Media & Browser/agent-reach" in agent_reach_reference_dir().as_posix()
    assert "references/Video, Media & Browser/yt-dlp" in yt_dlp_reference_dir().as_posix()
    assert "references/Skills & Prompt Packs/builderio-skills" in builderio_skills_reference_dir().as_posix()
