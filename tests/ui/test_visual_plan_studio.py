"""Tests for the Photoshop-style Visual Plan Studio editor and image-to-LLM attachment flow."""

from __future__ import annotations

import base64
from pathlib import Path

from distr.core.workflow.development_harness.routing_and_context import (
    _safe_turn_attachments,
)


def test_visual_plan_png_attachment_flows_into_development_turn_with_image_capability(tmp_path: Path):
    """Verify a Visual Plan PNG attachment is preserved and flags image capability for Development LLMs."""
    png_1x1 = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO7Z0s0AAAAASUVORK5CYII="
    )
    vp_file = tmp_path / "visual-plan-2026-12-05.png"
    vp_file.write_bytes(png_1x1)

    safe = _safe_turn_attachments(
        [
            {
                "path": str(vp_file),
                "name": vp_file.name,
                "mime_type": "image/png",
                "origin": "visual-plan",
            }
        ],
        project_folder=str(tmp_path),
    )
    assert len(safe) == 1
    assert safe[0]["mime_type"] == "image/png"
    assert safe[0]["name"] == vp_file.name
    has_images = any(str(item.get("mime_type") or "").startswith("image/") for item in safe)
    assert has_images is True


def test_visual_plan_studio_markup_has_photoshop_tools_layers_and_exports():
    template = Path("distr/gui/web/templates/development/threads/composer.html").read_text(encoding="utf-8")
    for required_id in (
        'id="visual-plan-dialog"',
        'id="vp-tool-rail"',
        'id="vp-rail-grip"',
        'data-vp-tool="move"',
        'data-vp-tool="marquee"',
        'data-vp-tool="pen"',
        'data-vp-tool="eraser"',
        'data-vp-tool="arrow"',
        'data-vp-tool="rect"',
        'data-vp-tool="frame"',
        'data-vp-tool="text"',
        'data-vp-tool="fill"',
        'data-vp-tool="eyedropper"',
        'data-vp-tool="image"',
        'id="vp-fg-swatch"',
        'id="vp-bg-swatch"',
        'id="vp-swap-colors"',
        'id="vp-reset-colors"',
        'data-vp-undo',
        'data-vp-redo',
        'id="vp-font-family"',
        'id="vp-layers-list"',
        'id="vp-layer-add"',
        'id="vp-canvas-preset"',
        'id="vp-export-png"',
        'id="vp-export-psd"',
        'id="visual-plan-done"',
    ):
        assert required_id in template, f"Missing {required_id} in composer.html"
