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

AVATAR_SKINS = [s for s in SHIPPED_SKINS if s not in {"oracle", "hayley", "headphone-llama"}]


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


# ---------------------------------------------------------------------------
# 5: Clippy skin specific assertions
# ---------------------------------------------------------------------------


class TestClippySkin:
    """Validates: Requirement 12.2"""

    @pytest.fixture()
    def clippy(self):
        return _load_skin("clippy")

    def test_type(self, clippy) -> None:
        assert clippy.type == "avatar"

    def test_name(self, clippy) -> None:
        assert clippy.name == "Clippy"

    def test_tts_response_show_chat_bubble(self, clippy) -> None:
        # The "..." speaking bubble is no longer shown by shipped skins.
        assert clippy.events["tts_response"].show_chat_bubble is False

    def test_tts_response_show_player(self, clippy) -> None:
        # Clippy speaks on screen with the voice player pill on.
        assert clippy.events["tts_response"].show_player is True

    def test_rendering_shape(self, clippy) -> None:
        assert clippy.rendering.shape == "square"

    def test_rendering_border(self, clippy) -> None:
        assert clippy.rendering.border is False

    def test_rendering_shadow(self, clippy) -> None:
        assert clippy.rendering.shadow is False

    def test_rendering_glow_on_hold(self, clippy) -> None:
        assert clippy.rendering.glow_on_hold is False

    def test_has_transitions(self, clippy) -> None:
        assert isinstance(clippy.transitions, dict)
        assert "idle-thinking" in clippy.transitions


# ---------------------------------------------------------------------------
# 6: All avatar skins have a chat bubble on TTS; the voice player is opt-in
# ---------------------------------------------------------------------------

# Skins that ask for the animated voice player pill while they speak. Every
# other skin leaves it off; the switch lives in Settings > Skins.
VOICE_PLAYER_SKINS = {"oracle", "madame-patate", "clippy"}


@pytest.mark.parametrize("skin_name", AVATAR_SKINS)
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
    folder = AVATARS_DIR / skin_name
    animations = {response.animation for response in config.events.values()}
    animations.update(config.transitions.values())
    missing = sorted(name for name in animations if not (folder / name).is_file())
    assert not missing, f"{skin_name} is missing bundled animations: {missing}"


def test_hayley_runtime_states_use_their_matching_animations() -> None:
    hayley = _load_skin("hayley")
    expected = {
        "idle": "idle.webm",
        "hands_free_listening": "hands-free-listening.webm",
        "ptt_active": "ptt-active.webm",
        "dictation": "dictation.webm",
        "ticket_dictation": "ticket-dictation.webm",
        "recording_action": "recording-action.webm",
        "file_drop_success": "file-drop-success.webm",
        "tts_response": "tts-response.webm",
        "running_action": "running-action.webm",
        "running_step_runner": "running-step-runner.webm",
        "snippet_copied": "snippet-copied.webm",
        "needs_attention": "needs-attention.webm",
        "thinking": "thinking.webm",
        "talking": "talking.webm",
    }

    assert {
        hook: hayley.events[hook].animation
        for hook in expected
    } == expected
    assert set(hayley.events) == set(expected) == set(EVENT_HOOKS)
    assert all((AVATARS_DIR / "hayley" / name).is_file() for name in expected.values())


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
