"""Avatar and voice-player sizing controls must agree everywhere.

The web UI slider, the menu arrows and the agent tools all go through
``distr.core.appearance`` so they cannot drift apart.
"""

from __future__ import annotations

import json

import pytest

from distr.core import appearance

BASE_STATE = {
    "sphere_size": 180,
    "voice_player_proportion": 1.9,
    "voice_player_px": 0,
    "voice_player_locked": True,
    "selected_oracle": "oracle",
}


@pytest.fixture()
def state(monkeypatch):
    data = dict(BASE_STATE)
    monkeypatch.setattr(appearance, "_load", lambda: dict(data))
    monkeypatch.setattr(appearance, "_save", lambda s: data.update(s))
    monkeypatch.setattr(appearance, "_emit_player_prefs", lambda prefs: None)
    return data


def test_player_size_steps_in_twenty_pixel_increments(state):
    before = appearance.player_prefs()["player_px"]
    after = appearance.increase_player_size()["player_px"]
    assert after - before == appearance.SIZE_STEP_PX == 20
    assert appearance.decrease_player_size()["player_px"] == before


def test_avatar_size_steps_in_twenty_pixel_increments(state, monkeypatch):
    emitted: list[int] = []
    monkeypatch.setattr(appearance, "player_prefs", lambda s=None: {"avatar_px": 180})
    monkeypatch.setattr(appearance, "set_avatar_size",
                        lambda px: emitted.append(px) or px)
    appearance.increase_avatar_size()
    appearance.decrease_avatar_size(2)
    assert emitted == [200, 140]


def test_locked_sizing_keeps_the_proportion_when_the_avatar_grows(state):
    # Locked at 1.9 with a 180 px avatar -> 342 px pill.
    assert appearance.player_prefs()["player_px"] == 342
    state["sphere_size"] = 240
    assert appearance.player_prefs()["player_px"] == 456  # still 1.9x


def test_unlocked_sizing_keeps_its_own_size_when_the_avatar_grows(state):
    appearance.set_player_prefs(locked=False, px=300)
    state["sphere_size"] = 240
    assert appearance.player_prefs()["player_px"] == 300


def test_stepping_while_locked_rewrites_the_proportion(state):
    appearance.increase_player_size()
    prefs = appearance.player_prefs()
    assert prefs["player_px"] == 362
    assert prefs["proportion"] == pytest.approx(362 / 180)


def test_player_size_is_clamped_to_usable_bounds(state):
    for _ in range(50):
        appearance.increase_player_size()
    assert appearance.player_prefs()["player_px"] == appearance.MAX_PILL_PX
    for _ in range(50):
        appearance.decrease_player_size()
    assert appearance.player_prefs()["player_px"] == appearance.MIN_PILL_PX


def test_enabling_the_player_writes_the_skin_and_signals(tmp_path, monkeypatch):
    skin_dir = tmp_path / "oracle"
    skin_dir.mkdir()
    (skin_dir / "skin.json").write_text(json.dumps({
        "type": "oracle",
        "name": "Oracle",
        "rendering": {"shape": "round", "border": True, "shadow": True, "glow_on_hold": True},
        "events": {"idle": {"animation": "0.webm"},
                   "tts_response": {"animation": "talking.webm", "show_player": False}},
        "transitions": {},
    }))

    import distr.core.paths as paths
    import distr.core.signals as signals

    monkeypatch.setattr(paths, "AVATARS_DIR", str(tmp_path))
    # Replace the whole manager: a Qt singleton can already be torn down when a
    # GUI test ran earlier in the same session.
    from types import SimpleNamespace

    monkeypatch.setattr(
        signals,
        "signal_manager",
        SimpleNamespace(skin_config_updated=SimpleNamespace(emit=lambda *_, **__: None)),
    )

    assert appearance.player_enabled_for_skin("oracle") is False
    result = appearance.set_player_enabled(True, "oracle")
    assert result["success"] is True
    assert appearance.player_enabled_for_skin("oracle") is True

    saved = json.loads((skin_dir / "skin.json").read_text())
    assert saved["events"]["tts_response"]["show_player"] is True

def test_player_style_round_trip(state):
    assert appearance.player_style() == "voice_note"
    assert appearance.set_player_style("serpent") == "serpent"
    assert appearance.player_style() == "serpent"
    # Unknown/blank values fall back to the rotation.
    appearance.set_player_style("")
    assert appearance.player_style() == "voice_note"


def test_player_rotation_mode_round_trips(state):
    assert appearance.player_rotation() is True
    appearance.set_player_style("flip", rotating=False)
    assert appearance.player_style() == "flip"
    assert appearance.player_rotation() is False
    appearance.set_player_style("mutating", rotating=True)
    assert appearance.player_rotation() is True


def test_setting_a_style_without_the_mode_leaves_it_alone(state):
    appearance.set_player_style("silk", rotating=False)
    appearance.set_player_style("serpent")
    assert appearance.player_style() == "serpent"
    assert appearance.player_rotation() is False
