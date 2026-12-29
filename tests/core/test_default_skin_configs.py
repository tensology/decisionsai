# Feature: oracle-skins-system, Task 2.5: Unit tests for default skin configs
# Validates: Requirements 12.1, 12.2, 12.11
"""Unit tests verifying each shipped skin.json parses correctly, validates
with no errors, and contains the expected field values."""

from pathlib import Path

import pytest
from PIL import Image

from distr.core.skin_config import EVENT_HOOKS, parse, validate
from distr.core.skin_discovery import BUILTIN_SKIN_IDS

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

PROJECT_ROOT = Path(__file__).resolve().parents[2]
AVATARS_DIR = PROJECT_ROOT / "assets" / "avatars"

SHIPPED_SKINS = BUILTIN_SKIN_IDS

CHARACTER_SKINS = [s for s in SHIPPED_SKINS if s not in ("oracle", "mist", "3d-character")]
ANIMATED_14_SKINS = list(CHARACTER_SKINS)


def _load_skin(name: str):
    """Load and parse a skin.json by avatar folder name."""
    path = AVATARS_DIR / name / "skin.json"
    return parse(path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 1 & 2 & 3: Every shipped skin parses and validates without errors
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("skin_name", SHIPPED_SKINS)
def test_shipped_skin_parses(skin_name: str) -> None:
    """Each shipped skin.json parses without errors."""
    config = _load_skin(skin_name)
    assert config is not None


@pytest.mark.parametrize("skin_name", SHIPPED_SKINS)
def test_shipped_skin_validates(skin_name: str) -> None:
    """Each shipped skin.json validates with no errors."""
    config = _load_skin(skin_name)
    errors = validate(config)
    assert errors == [], f"Validation errors for {skin_name}: {errors}"


# ---------------------------------------------------------------------------
# 4: Oracle skin specific assertions
# ---------------------------------------------------------------------------


class TestOracleSkin:
    """Validates: Requirement 12.1"""

    @pytest.fixture()
    def oracle(self):
        return _load_skin("oracle")

    def test_type(self, oracle) -> None:
        assert oracle.type == "oracle"

    def test_name(self, oracle) -> None:
        assert oracle.name == "Oracle"

    def test_tts_response_show_player(self, oracle) -> None:
        assert oracle.events["tts_response"].show_player is True

    def test_tts_response_show_chat_bubble(self, oracle) -> None:
        assert oracle.events["tts_response"].show_chat_bubble is False

    def test_hands_free_listening_glow_color(self, oracle) -> None:
        assert tuple(oracle.events["hands_free_listening"].glow_color) == (0, 170, 255)

    def test_hands_free_listening_glow_style(self, oracle) -> None:
        assert oracle.events["hands_free_listening"].glow_style == "breathing"

    def test_hands_free_listening_glow_speed(self, oracle) -> None:
        assert oracle.events["hands_free_listening"].glow_speed == 875

    def test_dictation_glow_style(self, oracle) -> None:
        assert oracle.events["dictation"].glow_style == "fade"

    def test_dictation_glow_color(self, oracle) -> None:
        assert tuple(oracle.events["dictation"].glow_color) == (76, 175, 80)

    def test_ptt_active_glow_style(self, oracle) -> None:
        assert oracle.events["ptt_active"].glow_style == "pulse"

    def test_file_drop_success_glow_style(self, oracle) -> None:
        assert oracle.events["file_drop_success"].glow_style == "flash"

    def test_recording_action_tray_icon(self, oracle) -> None:
        assert oracle.events["recording_action"].tray_icon == "recording"

    def test_rendering_shape(self, oracle) -> None:
        assert oracle.rendering.shape == "round"

    def test_rendering_border(self, oracle) -> None:
        assert oracle.rendering.border is True

    def test_rendering_shadow(self, oracle) -> None:
        assert oracle.rendering.shadow is True

    def test_rendering_glow_on_hold(self, oracle) -> None:
        assert oracle.rendering.glow_on_hold is True


@pytest.mark.parametrize("skin_name", ANIMATED_14_SKINS)
def test_character_skin_ships_all_14_distinct_webm_animations(skin_name: str) -> None:
    config = _load_skin(skin_name)
    folder = AVATARS_DIR / skin_name
    assert config.type == "avatar"
    assert config.rendering.chroma_key == (0, 255, 0)
    assert set(config.events) == set(EVENT_HOOKS)
    animations = {response.animation for response in config.events.values()}
    assert len(animations) == len(EVENT_HOOKS)
    assert all(name.endswith(".webm") and (folder / name).is_file() for name in animations)


@pytest.mark.parametrize(
    "skin_name",
    ["eric", "anime-heroine", "kung-fu-fighter", "ninja", "superhero", "tarzan", "layla", "potato"],
)
def test_rollout_skins_keep_transparent_640_stills(skin_name: str) -> None:
    for still_name in ("idle.webp", "drop.webp"):
        with Image.open(AVATARS_DIR / skin_name / still_name) as image:
            assert image.size == (640, 640)
            assert image.mode == "RGBA"
            assert not image.is_animated
            alpha = image.getchannel("A")
            assert alpha.getextrema() == (0, 255)
            assert all(alpha.getpixel(point) == 0 for point in [(0, 0), (639, 0), (0, 639), (639, 639)])


def test_retired_built_in_art_is_absent():
    from distr.core.skin_migration import RETIRED_SKIN_REPLACEMENTS

    assert all(not (AVATARS_DIR / folder).exists() for folder in RETIRED_SKIN_REPLACEMENTS)


# ---------------------------------------------------------------------------
# 6: All avatar skins have a chat bubble on TTS; the voice player is opt-in
# ---------------------------------------------------------------------------

# Skins that ask for the animated voice player pill while they speak. Every
# other skin leaves it off; the switch lives in Settings > Skins.
VOICE_PLAYER_SKINS = {"oracle", "superhero", "headphone-llama"}


@pytest.mark.parametrize("skin_name", CHARACTER_SKINS)
def test_avatar_tts_show_chat_bubble(skin_name: str) -> None:
    """No shipped skin shows a "..." bubble while speaking.

    The voice player pill is the speaking indicator; the placeholder bubble was
    removed from every shipped skin (a skin can still opt back in in its JSON).
    """
    config = _load_skin(skin_name)
    assert config.events["tts_response"].show_chat_bubble is False


@pytest.mark.parametrize("skin_name", SHIPPED_SKINS)
def test_tts_show_player_is_opt_in_per_skin(skin_name: str) -> None:
    """Only the skins that ask for the voice player pill get it."""
    config = _load_skin(skin_name)
    enabled = config.events["tts_response"].show_player
    assert enabled is (skin_name in VOICE_PLAYER_SKINS)


@pytest.mark.parametrize("skin_name", SHIPPED_SKINS)
def test_builtin_skin_ships_its_configured_animations(skin_name: str) -> None:
    config = _load_skin(skin_name)
    if config.type == "visualizer":
        assert config.visualization is not None
        return
    if config.type == "3d":
        assert config.model_3d and (AVATARS_DIR / skin_name / config.model_3d).is_file()
        return
    folder = AVATARS_DIR / skin_name
    animations = {response.animation for response in config.events.values()}
    animations.update(config.transitions.values())
    missing = sorted(name for name in animations if not (folder / name).is_file())
    assert not missing, f"{skin_name} is missing bundled animations: {missing}"


def test_hayley_runtime_states_use_their_matching_animations() -> None:
    hayley = _load_skin("hayley")
    expected_hooks = set(EVENT_HOOKS)
    assert set(hayley.events) == expected_hooks
    assert all(
        hayley.events[hook].animation.endswith(".webm")
        and (AVATARS_DIR / "hayley" / hayley.events[hook].animation).is_file()
        for hook in expected_hooks
    )


def test_headphone_llama_ships_a_distinct_asset_for_every_behavior() -> None:
    config = _load_skin("headphone-llama")
    folder = AVATARS_DIR / "headphone-llama"
    assert config.type == "avatar"
    assert config.rendering.shape == "square"
    assert not config.rendering.border
    assert not config.rendering.shadow
    assert not config.rendering.glow_on_hold
    assert config.rendering.chroma_key == (0, 255, 0)
    assert config.rendering.default_size_px == 280
    assert config.events["idle"].playback == "loop"
    assert set(config.events) == set(EVENT_HOOKS)
    animations = {response.animation for response in config.events.values()}
    assert len(animations) == len(EVENT_HOOKS)
    assert all((folder / name).is_file() for name in animations)
    with Image.open(folder / "idle.webp") as preview:
        assert preview.size == (1080, 1080)
        assert preview.is_animated
        assert preview.info["loop"] == 0
        assert preview.convert("RGBA").getpixel((0, 0))[3] == 0
