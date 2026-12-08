"""Unit tests for native node-level stencil patching and deterministic linting."""
from __future__ import annotations

from distr.core.planning.stencil_ops import (
    insert_stencil_section,
    lint_stencil,
    parse_stencil_nodes,
    patch_stencil_node,
)


SAMPLE = "\n".join([
    'screen "Home" id=home route="/" layout=v2 vw=1440 ph=900',
    '  stack flow=col gap=12',
    '    header pos=sticky top=0 fill=white',
    '      heading "Storefront" fs=20',
    '    grid columns=4 gap=16',
    '      button w=120 h=36',
    '    box pos=abs fill=light',
])


def test_parse_and_patch_single_node_preserves_rest():
    nodes = parse_stencil_nodes(SAMPLE)
    btn = next(n for n in nodes if n["type"] == "button")
    updated = patch_stencil_node(
        SAMPLE,
        btn["line"],
        label="Shop now",
        attrs={"variant": "primary", "w": "160", "h": None},
    )
    lines = updated.splitlines()
    assert lines[0] == SAMPLE.splitlines()[0]
    assert lines[btn["line"] - 1] == '      button "Shop now" w=160 variant=primary'


def test_insert_stencil_section_indents_under_parent():
    updated = insert_stencil_section(
        SAMPLE,
        parent_line=2,
        section_lines=[
            'footer w=fill fill=light pad="16"',
            '  text "Copyright 2026" fs=12',
        ],
    )
    lines = updated.splitlines()
    assert lines[-2] == '    footer w=fill fill=light pad="16"'
    assert lines[-1] == '      text "Copyright 2026" fs=12'


def test_lint_stencil_flags_missing_mobile_unlabeled_and_anchor():
    findings = lint_stencil(SAMPLE, frac_text="FR-001: Login at /login")
    codes = {f["code"] for f in findings}
    assert "GRID_NO_MOBILE" in codes
    assert "UNLABELED_CONTROL" in codes
    assert "POS_NO_ANCHOR" in codes
    assert "NO_FRAC_LINK" in codes


def test_chat_tools_expand_stencil_patches():
    from distr.core.planning.chat_tools import expand_stencil_patches, normalise_tools

    items = {42: {"id": 42, "item_type": "wireframe", "title": "Interfaces", "content_format": "wire", "content": SAMPLE}}
    edits = [{
        "id": 42,
        "tool": "patch_stencil",
        "node_patches": [{"line": 6, "label": "Buy now", "attrs": {"variant": "primary"}}],
        "section_insert": {"parent_line": 2, "lines": ['footer w=fill fill=light']},
    }]
    expanded = expand_stencil_patches(edits, items)
    names = normalise_tools(expanded)
    assert names == ["update_interface"]
    assert 'button "Buy now"' in expanded[0]["content"]
    assert 'footer w=fill fill=light' in expanded[0]["content"]


def test_plan_setup_persistence_and_prompt_block(tmp_path):
    from distr.core.planning.stencil_ops import load_plan_setup, save_plan_setup, setup_prompt_block

    default = load_plan_setup(tmp_path)
    assert default["plan_type"] == "website"
    saved = save_plan_setup(tmp_path, {
        "plan_type": "video",
        "development_phase": "build",
        "db_mode": "ai_derived",
        "notes": "Single master .blend by default; strict character continuity.",
    })
    assert saved["plan_type"] == "video"
    reloaded = load_plan_setup(tmp_path)
    assert reloaded == saved
    block = setup_prompt_block(reloaded)
    assert "VIDEO PRODUCTION / STORYBOARD" in block
    assert "ACTIVE BUILD" in block
    assert "Single master .blend by default" in block


def test_video_setup_prompt_drops_erd_rule_and_lists_assets(tmp_path):
    from distr.core.planning.stencil_ops import ASSET_SLOTS, load_plan_setup, save_plan_setup, setup_prompt_block

    saved = save_plan_setup(tmp_path, {
        "plan_type": "video",
        "development_phase": "spec",
        "db_mode": "existing",
        "assets": {
            "characters": {"name": "heroes.png", "asset_id": 7},
            "palette": {"name": "ignored", "screen_key": "asset_palette"},
            "environment": {"name": "bad", "asset_id": "nope"},   # invalid: dropped
            "unknown": {"name": "x", "asset_id": 1},               # not a slot: dropped
        },
    })
    assert saved["db_mode"] == "existing"                          # stored strategy is never wiped for video
    assert set(saved["assets"]) == {"characters", "palette"}
    assert load_plan_setup(tmp_path) == saved
    block = setup_prompt_block(saved)
    assert "Data mode" not in block and "ERD" not in block and "Mermaid" not in block
    assert "Asset vault" in block
    assert "Character sheets: attached file heroes.png" in block
    assert "Palette: generated image ignored" in block
    assert "Default environment (.blend): not attached yet" in block
    assert "Audio track: not attached yet" in block
    assert [slot["id"] for slot in ASSET_SLOTS if slot["kind"] == "image"] == ["characters", "palette"]


def test_non_video_setup_prompt_keeps_data_mode_rule(tmp_path):
    from distr.core.planning.stencil_ops import save_plan_setup, setup_prompt_block

    site = save_plan_setup(tmp_path, {"plan_type": "website", "db_mode": "ai_derived", "assets": {"audio": {"name": "a.mp3", "asset_id": 3}}})
    block = setup_prompt_block(site)
    assert "AI-DERIVED ERD" in block and "Asset vault" not in block
    app = setup_prompt_block({"plan_type": "client_app", "db_mode": "existing"})
    assert "EXISTING LIVE DATABASE" in app


def test_asset_generation_prompt_uses_asset_subject_and_vault_files_are_accepted():
    from distr.core.planning.assets import VAULT_SUFFIXES
    from distr.core.planning.frame_regen import compile_frame_prompt

    assert compile_frame_prompt(shot_label="Character sheets", subject="PRODUCTION ASSET").startswith("PRODUCTION ASSET: Character sheets")
    assert compile_frame_prompt(shot_label="S01").startswith("STORYBOARD KEYFRAME: S01")
    assert {".blend", ".mp3", ".wav"} <= VAULT_SUFFIXES


def test_shot_modal_regenerate_estimate_is_a_dry_run_with_catalog_pricing(tmp_path):
    """The shot modal shows cost from the catalog and the estimate call never generates (no provider is contacted)."""
    from distr.core.planning import frame_regen

    models = frame_regen.list_frame_models({})
    assert models and all(isinstance(m["cost_usd"], (int, float)) and m["cost_label"] for m in models)
    pick = next(m for m in models if m["id"] == "kie:nano-banana-pro")
    res = frame_regen.regenerate_frame(tmp_path, screen_key="shot_01", shot_label="S01", note="orbit", model_id=pick["id"], dry_run=True)
    assert res["dry_run"] is True and res["model_id"] == pick["id"]
    assert res["estimated_cost_usd"] == pick["cost_usd"] and res["cost_label"] == pick["cost_label"]
    assert list(tmp_path.iterdir()) == []   # nothing written, nothing generated
