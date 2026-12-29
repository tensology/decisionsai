"""Tests for the 'visualizer' skin type, built-in Mist skin, prompt-to-config, and renderer."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from distr.core.skin_config import (
    VISUALIZER_MODES,
    VISUALIZER_SHAPES,
    VisualizationConfig,
    parse,
    to_json,
    validate,
)
from distr.core.skin_discovery import BUILTIN_SKIN_IDS, discover_skins
from distr.core.visualizer_prompt import apply_visualizer_prompt, sanitize_visualization_dict
from distr.gui.oracle.render_strategy import VisualizerRenderer, build_shape_path, create_renderer

ROOT = Path(__file__).resolve().parents[2]
AVATARS_DIR = ROOT / "assets/avatars"


def test_mist_builtin_skin_validates_and_roundtrips():
    raw = (AVATARS_DIR / "mist" / "skin.json").read_text(encoding="utf-8")
    cfg = parse(raw)
    assert cfg.type == "visualizer"
    assert cfg.name == "Mist"
    assert cfg.visualization is not None
    assert validate(cfg) == []

    reparsed = parse(to_json(cfg))
    assert reparsed == cfg


def test_mist_is_second_in_discovery_order():
    assert BUILTIN_SKIN_IDS[0] == "oracle"
    assert BUILTIN_SKIN_IDS[1] == "mist"
    assert BUILTIN_SKIN_IDS[2] == "3d-character"
    discovered = discover_skins(AVATARS_DIR)
    folders = [folder for folder, _ in discovered]
    assert folders[0] == "oracle"
    assert folders[1] == "mist"
    assert folders[2] == "3d-character"


def test_3d_character_skin_validates_and_has_rigged_glb():
    raw = (AVATARS_DIR / "3d-character" / "skin.json").read_text(encoding="utf-8")
    cfg = parse(raw)
    assert cfg.type == "3d"
    assert cfg.name == "3D Character"
    assert cfg.model_3d == "character.glb"
    assert validate(cfg) == []
    assert parse(to_json(cfg)) == cfg
    glb_path = AVATARS_DIR / "3d-character" / "character.glb"
    assert glb_path.is_file() and glb_path.stat().st_size > 100_000


def test_visualizer_config_validation_rejects_bad_values():
    raw = json.loads((AVATARS_DIR / "mist" / "skin.json").read_text(encoding="utf-8"))
    raw["visualization"]["mode"] = "not-a-mode"
    raw["visualization"]["shape"] = "octagon"
    raw["visualization"]["background_color"] = "red"
    cfg = parse(json.dumps(raw))
    errors = validate(cfg)
    assert any("visualization.mode" in e for e in errors)
    assert any("visualization.shape" in e for e in errors)
    assert any("visualization.background_color" in e for e in errors)


def test_visualizer_renderer_supports_all_shapes():
    raw = (AVATARS_DIR / "mist" / "skin.json").read_text(encoding="utf-8")
    cfg = parse(raw)
    renderer = create_renderer(cfg)
    assert isinstance(renderer, VisualizerRenderer)

    for shape in VISUALIZER_SHAPES:
        path = build_shape_path(shape, 200, 160)
        assert not path.isEmpty()
        r = VisualizerRenderer(VisualizationConfig(shape=shape))
        mask = r.create_mask(200, 160)
        assert not mask.isEmpty()


def test_visualizer_widget_renders_idle_and_psychedelic_tts_frames():
    from PySide6.QtWidgets import QApplication
    from distr.gui.oracle.visualizer_widget import VisualizerWidget

    app = QApplication.instance() or QApplication([])
    assert app is not None

    for mode in VISUALIZER_MODES:
        vis = VisualizationConfig(mode=mode, background_mode="transparent")
        widget = VisualizerWidget(vis)
        widget.resize(180, 180)
        idle_img = widget.render_frame_image()
        assert not idle_img.isNull()
        assert idle_img.width() > 0

        widget.set_hook_state("talking")
        widget.push_tts_levels([0.85, 0.92], bands=[[0.8, 0.7, 0.9], [0.9, 0.85, 0.95]])
        widget._advance_audio(0.05)
        tts_img = widget.render_frame_image()
        assert not tts_img.isNull()
        widget.stop()
        widget.deleteLater()


def test_visualizer_prompt_local_rules_and_clamping():
    updated, summary, source = apply_visualizer_prompt(
        "make it a transparent triangle of purple smoke with wild rainbow ripples when talking",
        current_visualization=None,
        settings=None,
    )
    assert source == "local"
    assert updated["shape"] == "triangle"
    assert updated["background_mode"] == "transparent"
    assert updated["tts_style"] == "ripple"
    assert updated["psychedelic_mode"] is True
    assert "shape=triangle" in summary

    fixed, _, _ = apply_visualizer_prompt("fixed black background oval milkdrop", updated, None)
    assert fixed["background_mode"] == "fixed"
    assert fixed["background_color"] == "#000000"
    assert fixed["shape"] == "oval"
    assert fixed["mode"] == "milkdrop"

    clamped = sanitize_visualization_dict({}, {"speed": 999, "trail_decay": -5, "mode": "bogus"})
    assert clamped["speed"] == 4.0
    assert clamped["trail_decay"] == 0.3
    assert clamped["mode"] == "mist"
