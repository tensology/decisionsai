"""
Shared Pydantic models, constants, and helpers used across settings route modules.
"""
from functools import wraps
from pydantic import BaseModel, Field, field_validator
from typing import Optional, Dict, Any, List
import json
import logging
import os
from distr.core.hotkeys import DEFAULTS as HOTKEY_DEFAULTS
from distr.core.i18n import SUPPORTED_LANGUAGE_CODES

from fastapi import HTTPException
from fastapi.responses import JSONResponse

from distr.core.paths import DB_DIR
from distr.gui.web.security import (
    mask_secret,
    rate_limiter,
    redact_connected_account,
    redact_thirdparty_settings,
    validate_safe_outbound_url,
)

PROJECT_UPLOADS_DIR = os.path.join(DB_DIR, "project_uploads")

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def route_handler(label: str, *, status_code: int = 500, fallback=None):
    """Decorator that wraps an async route handler with try/except/log/HTTPException.

    Usage::

        @router.get("/foo")
        @route_handler("load foo")
        async def get_foo():
            ...

    On exception it logs ``f"Failed to {label}: {e}"`` and either returns
    *fallback* (if given) as a JSONResponse, or raises HTTPException(status_code).
    """
    def decorator(fn):
        @wraps(fn)
        async def wrapper(*args, **kwargs):
            try:
                return await fn(*args, **kwargs)
            except HTTPException:
                raise  # let FastAPI handle these directly
            except Exception as e:
                logger.error("Failed to %s: %s", label, e, exc_info=True)
                if fallback is not None:
                    return JSONResponse(fallback)
                raise HTTPException(status_code=status_code, detail=str(e))
        return wrapper
    return decorator


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def resolve_secret_update(existing_value: str, incoming_value: str) -> str:
    """Keep existing secret when client submits a blank or displayed masked value."""
    existing = (existing_value or "").strip()
    incoming = (incoming_value or "").strip()
    if not incoming:
        return existing
    if existing and incoming == mask_secret(existing):
        return existing
    return incoming


def parse_connected_accounts(settings: Dict[str, Any]) -> list:
    """Parse connected_accounts from settings (may be JSON string or list)."""
    raw = settings.get("connected_accounts") or "[]"
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except Exception:
            return []
    if isinstance(raw, list):
        return raw
    return []


# ---------------------------------------------------------------------------
# Pydantic models — Third-party / validation
# ---------------------------------------------------------------------------

class ProviderSettings(BaseModel):
    enabled: bool
    key: str = ""


class ThirdPartySettings(BaseModel):
    ollama_url: str = "http://localhost:11434/"
    assemblyai_enabled: bool = False
    assemblyai_key: str = ""
    openai_enabled: bool = False
    openai_key: str = ""
    anthropic_enabled: bool = False
    anthropic_key: str = ""
    cursor_enabled: bool = False
    cursor_key: str = ""
    elevenlabs_enabled: bool = False
    elevenlabs_key: str = ""
    openrouter_enabled: bool = False
    openrouter_key: str = ""
    groq_enabled: bool = False
    groq_key: str = ""
    kilo_enabled: bool = False
    kilo_key: str = ""
    gemini_enabled: bool = False
    gemini_key: str = ""
    nvidia_enabled: bool = False
    nvidia_key: str = ""
    pixazo_enabled: bool = False
    pixazo_key: str = ""
    kie_enabled: bool = False
    kie_key: str = ""
    fal_enabled: bool = False
    fal_key: str = ""
    suno_enabled: bool = False
    suno_key: str = ""
    higgsfield_enabled: bool = False
    higgsfield_key: str = ""
    kling_enabled: bool = False
    kling_key: str = ""
    fishaudio_enabled: bool = False
    fishaudio_key: str = ""
    masko_enabled: bool = False
    masko_key: str = ""
    composio_enabled: bool = False
    composio_key: str = ""
    jev_enabled: bool = False
    jev_key: str = ""
    tensology_enabled: bool = False
    tensology_key: str = ""


class ValidateRequest(BaseModel):
    provider: str
    key: str


class OllamaPullRequest(BaseModel):
    model: str
    size: Optional[str] = None


# ---------------------------------------------------------------------------
# Pydantic models — General / Audio / Oracle / Voice
# ---------------------------------------------------------------------------

class VoiceSelectionUpdate(BaseModel):
    """Persist only TTS provider + voice from chat configure UI (mirrors General voice fields)."""

    voice_provider: str = Field(min_length=1)
    voice_model: str = Field(min_length=1)


class GeneralSettings(BaseModel):
    show_splash_video: bool = False
    notification_sound: str = "bell"
    incoming_proposal_sound_enabled: bool = True
    show_about: bool = False
    welcome_greet_me: bool = False
    telegram_send_online_notice: bool = False
    load_on_startup: bool = True
    default_project_editor: str = Field(default="codex", pattern="^(codex|cursor)$")
    owner_display_name: str = Field(default="", max_length=80)
    ui_language: str = Field(default="en")
    assistant_language: str = Field(default="")
    artifact_language: str = Field(default="")
    remote_controls_side: str = Field(default="right", pattern="^(left|right)$")

    @field_validator("ui_language")
    @classmethod
    def _validate_ui_language(cls, v: str) -> str:
        if v not in SUPPORTED_LANGUAGE_CODES:
            raise ValueError(f"Unsupported language code: {v}")
        return v

    @field_validator("assistant_language")
    @classmethod
    def _validate_assistant_language(cls, v: str) -> str:
        if v not in ("", "auto") and v not in SUPPORTED_LANGUAGE_CODES:
            raise ValueError(f"Unsupported assistant language code: {v}")
        return v

    @field_validator("artifact_language")
    @classmethod
    def _validate_artifact_language(cls, v: str) -> str:
        if v != "" and v not in SUPPORTED_LANGUAGE_CODES:
            raise ValueError(f"Unsupported artifact language code: {v}")
        return v
    seasonal_composer_theme: str = Field(
        default="auto",
        pattern="^(auto|christmas|new_year|valentine|easter|spring|heritage|halloween|off)$",
    )
    queue_auto_archive_every: int = Field(default=5, ge=0, le=100)
    listening_state: str = "remember"
    voice_provider: str = "kokoro"
    kokoro_voice: str = "af_heart"
    elevenlabs_voice: str = "default"
    openai_voice: str = "alloy"
    openai_tts_model: str = "tts-1"
    openai_tts_instructions: str = ""
    elevenlabs_tts_model: str = "eleven_flash_v2_5"
    coqui_voice: str = "p225"
    f5tts_voice: str = "default"
    voxcpm_voice: str = "default"
    pixazo_voice: str = "voxcpm"
    pixazo_dit_steps: int = Field(default=6, ge=4, le=30)
    fishaudio_voice: str = "9a9cf47702da476aa4629e2506d4a857"
    fishaudio_tts_model: str = "s2.1-pro-free"
    supertonic_voice: str = "M1"
    chatterbox_voice: str = "default"
    playback_speed: float = 1.0
    speech_volume: int = 100
    vad_threshold: int = 50
    bargein_mode: str = "smart"
    elevenlabs_stability: float = 0.5
    elevenlabs_similarity_boost: float = 0.6
    elevenlabs_style: float = 0.25
    elevenlabs_use_speaker_boost: bool = True
    restore_position: bool = True
    oracle_position: str = "custom"
    global_ptt_hotkey_enabled: bool = True
    global_ptt_hotkey_combo: str = "option_command"


class ShortcutSettings(BaseModel):
    global_ptt_hotkey_enabled: bool = True
    global_ptt_hotkey_combo: str = HOTKEY_DEFAULTS["global_ptt_hotkey_combo"]
    oracle_size_hotkey_decrease_modifier: str = HOTKEY_DEFAULTS["oracle_size_hotkey_decrease_modifier"]
    oracle_size_hotkey_decrease_key: str = HOTKEY_DEFAULTS["oracle_size_hotkey_decrease_key"]
    oracle_size_hotkey_increase_modifier: str = HOTKEY_DEFAULTS["oracle_size_hotkey_increase_modifier"]
    oracle_size_hotkey_increase_key: str = HOTKEY_DEFAULTS["oracle_size_hotkey_increase_key"]
    recording_hotkey_enabled: bool = True
    recording_hotkey_modifier: str = HOTKEY_DEFAULTS["recording_hotkey_modifier"]
    recording_hotkey_key: str = HOTKEY_DEFAULTS["recording_hotkey_key"]
    skin_nav_hotkey_previous_modifier: str = HOTKEY_DEFAULTS["skin_nav_hotkey_previous_modifier"]
    skin_nav_hotkey_previous_key: str = HOTKEY_DEFAULTS["skin_nav_hotkey_previous_key"]
    skin_nav_hotkey_next_modifier: str = HOTKEY_DEFAULTS["skin_nav_hotkey_next_modifier"]
    skin_nav_hotkey_next_key: str = HOTKEY_DEFAULTS["skin_nav_hotkey_next_key"]
    skin_select_hotkey_modifier: str = HOTKEY_DEFAULTS["skin_select_hotkey_modifier"]
    web_hotkey_chat_modifier: str = HOTKEY_DEFAULTS["web_hotkey_chat_modifier"]
    web_hotkey_chat_key: str = HOTKEY_DEFAULTS["web_hotkey_chat_key"]
    web_hotkey_projects_modifier: str = HOTKEY_DEFAULTS["web_hotkey_projects_modifier"]
    web_hotkey_projects_key: str = HOTKEY_DEFAULTS["web_hotkey_projects_key"]
    web_hotkey_actions_modifier: str = HOTKEY_DEFAULTS["web_hotkey_actions_modifier"]
    web_hotkey_actions_key: str = HOTKEY_DEFAULTS["web_hotkey_actions_key"]
    web_hotkey_snippets_modifier: str = HOTKEY_DEFAULTS["web_hotkey_snippets_modifier"]
    web_hotkey_snippets_key: str = HOTKEY_DEFAULTS["web_hotkey_snippets_key"]
    web_hotkey_workflows_modifier: str = HOTKEY_DEFAULTS["web_hotkey_workflows_modifier"]
    web_hotkey_workflows_key: str = HOTKEY_DEFAULTS["web_hotkey_workflows_key"]
    web_hotkey_automations_modifier: str = HOTKEY_DEFAULTS["web_hotkey_automations_modifier"]
    web_hotkey_automations_key: str = HOTKEY_DEFAULTS["web_hotkey_automations_key"]
    web_hotkey_ticket_board_modifier: str = HOTKEY_DEFAULTS["web_hotkey_ticket_board_modifier"]
    web_hotkey_ticket_board_key: str = HOTKEY_DEFAULTS["web_hotkey_ticket_board_key"]
    web_hotkey_preferences_modifier: str = HOTKEY_DEFAULTS["web_hotkey_preferences_modifier"]
    web_hotkey_preferences_key: str = HOTKEY_DEFAULTS["web_hotkey_preferences_key"]
    dictation_hotkey_enabled: bool = HOTKEY_DEFAULTS["dictation_hotkey_enabled"]
    dictation_hotkey_modifier: str = HOTKEY_DEFAULTS["dictation_hotkey_modifier"]
    dictation_hotkey_key: str = HOTKEY_DEFAULTS["dictation_hotkey_key"]
    ticket_dictation_hotkey_enabled: bool = HOTKEY_DEFAULTS["ticket_dictation_hotkey_enabled"]
    ticket_dictation_hotkey_modifier: str = HOTKEY_DEFAULTS["ticket_dictation_hotkey_modifier"]
    ticket_dictation_hotkey_key: str = HOTKEY_DEFAULTS["ticket_dictation_hotkey_key"]
    dictation_ticket_use_llm: bool = True
    dictation_ticket_model: str = "qwen2.5:0.5b"
    dictation_ticket_timeout: str = "1.2"
    dictation_ticket_prompt: str = ""


class AudioSettings(BaseModel):
    input_device: str = "System Default"
    output_device: str = "System Default"
    remember_audio_settings: bool = False
    locked_output: Optional[str] = None
    locked_input: Optional[str] = None
    # "auto" = VoiceProcessingIO only in continuous mode; "vpio" and "sdapm"
    # force a specific macOS path.
    audio_backend: Optional[str] = None


class PlayVoiceRequest(BaseModel):
    provider: str
    voice: str
    speed: float = 1.0
    voice_name: Optional[str] = None


# ---------------------------------------------------------------------------
# Pydantic models — LLMs / Advanced / Initiative
# ---------------------------------------------------------------------------

class LLMSettings(BaseModel):
    stt_model: str = "whisper"
    conversational_provider: str = "ollama"
    conversational_model: str = ""
    coding_provider: str = "ollama"
    coding_model: str = ""
    vision_provider: str = "ollama"
    vision_model: str = ""
    image_provider: str = "ollama"
    image_model: str = ""
    video_provider: str = ""
    video_model: str = ""
    computer_use_provider: str = ""
    computer_use_model: str = ""
    live_provider: Optional[str] = None
    live_model: Optional[str] = None
    live_tts_enabled: Optional[bool] = None
    project_cli_low_backend: str = "cursor"
    project_cli_low_model: str = "auto"
    project_cli_medium_backend: str = "codex"
    project_cli_medium_model: str = "auto"
    project_cli_high_backend: str = "codex"
    project_cli_high_model: str = "gpt-5.3-codex"
    project_cli_low_codex_intelligence: str = ""
    project_cli_low_codex_speed: str = ""
    project_cli_medium_codex_intelligence: str = ""
    project_cli_medium_codex_speed: str = ""
    project_cli_high_codex_intelligence: str = ""
    project_cli_high_codex_speed: str = ""
    laya_mode: str = "off"
    instant_dictation: bool = True


class AdvancedSettings(BaseModel):
    exclude_types: str = ""
    indexed_folders: List[str] = Field(default_factory=list)
    orchestrator_enabled: bool = True
    orchestrator_memory_export_enabled: bool = False
    orchestrator_provider: str = ""
    orchestrator_model: str = ""
    orchestrator_validator_provider: str = ""
    orchestrator_validator_model: str = ""
    orchestrator_correction_provider: str = ""
    orchestrator_correction_model: str = ""


class InitiativeSettings(BaseModel):
    initiative_level: str = "operate"
    initiative_allow_telegram: bool = False
    initiative_allow_routine_tasks: bool = False
    initiative_scan_boards: bool = True
    initiative_scan_external_boards: bool = False
    initiative_scan_email: bool = False
    initiative_scan_whatsapp: bool = True
    initiative_scan_telegram: bool = True
    initiative_suggest_backlog_promotion: bool = True
    initiative_allow_ticket_lane_moves: bool = False
    initiative_allow_workflow_start: bool = False
    initiative_allow_project_cli: bool = False
    initiative_ask_external_comms: bool = True
    initiative_ask_file_changes: bool = True
    initiative_ask_sensitive: bool = True
    initiative_telegram_notify_suggestions: bool = False
    initiative_recommendations: bool = False
    initiative_own_channel: str = ""
    initiative_owner_whatsapp: str = ""
    orchestrator_debug_enabled: bool = False
    planning_dev_server_url: str = ""
    initiative_monitored_urls: str = ""
    initiative_quiet_hours_start: int = 22
    initiative_quiet_hours_end: int = 7


# ---------------------------------------------------------------------------
# Pydantic models — Skins
# ---------------------------------------------------------------------------

class SkinSelectRequest(BaseModel):
    skin_name: str


class SkinConfigResponse(BaseModel):
    type: str
    name: str
    rendering: dict
    events: dict
    transitions: dict


class SkinFilesResponse(BaseModel):
    files: list[str]


class OraclePositionUpdate(BaseModel):
    oracle_position: str = "custom"


class PlaybackSpeedUpdate(BaseModel):
    playback_speed: float = Field(ge=0.5, le=2.0)


class SpeechVolumeUpdate(BaseModel):
    speech_volume: int = Field(ge=0, le=100)


class VadThresholdUpdate(BaseModel):
    vad_threshold: int = Field(ge=0, le=100)


class BargeinModeUpdate(BaseModel):
    bargein_mode: str = Field(pattern="^(smart|always|off)$")


class ElevenLabsVoiceSettingsUpdate(BaseModel):
    stability: float = Field(ge=0.0, le=1.0)
    similarity_boost: float = Field(ge=0.0, le=1.0)
    style: float = Field(ge=0.0, le=1.0)
    use_speaker_boost: bool = True


# ---------------------------------------------------------------------------
# Pydantic models — Actions / Skills / Projects
# ---------------------------------------------------------------------------

class ActionUpdate(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    additional_trigger_words: Optional[str] = "[]"
    is_instruction: Optional[bool] = None
    instruction_text: Optional[str] = None


class ActionCreate(BaseModel):
    title: str = "New Action"
    description: Optional[str] = ""
    additional_trigger_words: Optional[str] = "[]"
    is_instruction: bool = False
    instruction_text: Optional[str] = None


class SnippetUpdate(BaseModel):
    title: Optional[str] = None
    text: Optional[str] = None
    description: Optional[str] = None
    additional_trigger_words: Optional[str] = None
    remote_hotkey: Optional[str] = None


class ProjectUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    notes: Optional[str] = None
    folder_location: Optional[str] = None
    additional_trigger_words: Optional[str] = None
    startup_instructions: Optional[str] = None
    coding_backend: Optional[str] = None
    coding_backend_model: Optional[str] = None
    provider: Optional[str] = None
    board_id: Optional[str] = None
    board_name: Optional[str] = None
    kanban_board_id: Optional[int] = None
    start_time_tracker: Optional[bool] = None
    agent_ignored: Optional[bool] = None


class ContextItemCreate(BaseModel):
    title: str
    content: str


class ContextItemUpdate(BaseModel):
    title: Optional[str] = None
    content: Optional[str] = None


class UiPreferencesUpdate(BaseModel):
    ui_language: Optional[str] = Field(default=None)
    assistant_language: Optional[str] = Field(default=None)
    artifact_language: Optional[str] = Field(default=None)
    remote_controls_side: Optional[str] = Field(default=None, pattern="^(left|right)$")
    remote_dictation_mode: Optional[str] = Field(default=None, pattern="^(dictate|mic)$")
    remote_preferences: Optional[Dict[str, Any]] = Field(default=None)

    @field_validator("ui_language")
    @classmethod
    def _validate_ui_language(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and v not in SUPPORTED_LANGUAGE_CODES:
            raise ValueError(f"Unsupported language code: {v}")
        return v

    @field_validator("assistant_language")
    @classmethod
    def _validate_assistant_language(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and v not in ("", "auto") and v not in SUPPORTED_LANGUAGE_CODES:
            raise ValueError(f"Unsupported assistant language code: {v}")
        return v

    @field_validator("artifact_language")
    @classmethod
    def _validate_artifact_language(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and v != "" and v not in SUPPORTED_LANGUAGE_CODES:
            raise ValueError(f"Unsupported artifact language code: {v}")
        return v
