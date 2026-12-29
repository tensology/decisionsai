"""Tests for DESIGN.md token extraction, Double-Sided Side A/B split, and validation."""
from __future__ import annotations

from distr.core.planning.design_contract import (
    contrast_ratio,
    emit_design_md,
    extract_tokens_from_layout,
    split_template_and_content,
    validate_design_contract,
)


def _merrypak_sample_layout() -> dict:
    return {
        "vw": 1280,
        "vh": 800,
        "records": [
            {"k": 1, "p": 0, "t": "body", "r": [0, 0, 1280, 1438], "fg2": [0, 0, 0, 1], "bg2": [255, 255, 255, 1], "fz": 16, "fw": 400},
            {"k": 2, "p": 1, "t": "header", "r": [0, 0, 1280, 138], "bg2": [0, 173, 239, 1], "fg2": [255, 255, 255, 1], "fz": 14, "fw": 400},
            {"k": 3, "p": 2, "t": "input", "r": [384, 67, 596, 52], "label": "Search for products", "bg2": [255, 255, 255, 1], "rad": 4, "fz": 16, "fw": 400},
            {"k": 4, "p": 1, "t": "main", "r": [64, 178, 1152, 280], "bg2": [255, 255, 255, 1], "rad": 8, "fz": 14, "fw": 400},
            {"k": 5, "p": 4, "t": "h1", "r": [120, 184, 116, 32], "label": "My Orders", "fg2": [0, 0, 0, 1], "fz": 24, "fw": 700},
            {"k": 6, "p": 4, "t": "input", "r": [81, 253, 320, 40], "label": "Search orders", "fg2": [66, 66, 66, 1], "rad": 4, "fz": 14, "fw": 400},
            {"k": 7, "p": 4, "t": "a", "r": [81, 365, 60, 16], "label": "ORD-101", "fg2": [7, 89, 133, 1], "fz": 14, "fw": 600},
            {"k": 8, "p": 1, "t": "footer", "r": [0, 900, 1280, 538], "bg2": [33, 33, 33, 1], "fg2": [255, 255, 255, 1], "fz": 14, "fw": 400},
        ],
    }


def test_extract_tokens_and_validate_merrypak_orders() -> None:
    tokens = extract_tokens_from_layout(_merrypak_sample_layout())
    assert tokens["colors"]["primary"] == "#00adef"
    assert tokens["colors"]["link"] == "#075985"
    assert tokens["colors"]["surface"] == "#ffffff"
    assert tokens["colors"]["footer-surface"] == "#212121"
    assert tokens["colors"]["text"] == "#000000"
    assert tokens["typography"]["body_px"] == 14
    assert tokens["typography"]["heading_px"] == 24

    check = validate_design_contract(tokens)
    assert check["ok"] is True
    assert contrast_ratio("#000000", "#ffffff") == 21.0
    assert contrast_ratio("#075985", "#ffffff") >= 4.5


def test_split_template_and_content_separates_shell_from_page() -> None:
    split = split_template_and_content(_merrypak_sample_layout(), template_name="merrypak-storefront-shell")
    assert split["template"] == "merrypak-storefront-shell"
    assert split["slots"] == ["main"]
    side_a_labels = {r["label"] for r in split["side_a"]}
    side_b_labels = {r["label"] for r in split["side_b"]}
    assert "Search for products" in side_a_labels
    assert "Search orders" in side_b_labels
    assert "My Orders" in side_b_labels
    assert "ORD-101" in side_b_labels
    assert all(r["change"] == "existing" for r in split["side_a"] + split["side_b"])


def test_split_template_none_keeps_all_records_in_side_b() -> None:
    split = split_template_and_content(_merrypak_sample_layout(), template_name="none")
    assert split["template"] == "none"
    assert split["slots"] == []
    assert split["side_a_count"] == 0
    assert split["side_b_count"] == 7


def test_emit_design_md_contains_yaml_front_matter_and_rules() -> None:
    tokens = extract_tokens_from_layout(_merrypak_sample_layout())
    md = emit_design_md("Merrypak", tokens, template_name="merrypak-storefront-shell", reference_route="/shop/orders")
    assert md.startswith("---\n")
    assert 'primary: "#00adef"' in md
    assert 'defaultTemplate: "merrypak-storefront-shell"' in md
    assert "Side A (Base Template" in md
    assert "Side B (Page Content" in md
