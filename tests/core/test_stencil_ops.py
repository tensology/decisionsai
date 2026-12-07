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
