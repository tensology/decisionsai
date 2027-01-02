"""
Settings Utility Module

This module provides utility functions for loading and saving settings.
It handles the persistence of application settings and provides a consistent interface
for accessing and modifying settings across the application.

Key Features:
- Settings loading and saving
- Default settings management
- Settings validation
- Error handling and logging
"""

import copy
import logging
import os
import platform
import threading
import time
from typing import Dict, Any

# Import database utilities
from distr.core.hotkeys import DEFAULTS as HOTKEY_DEFAULTS

# Default settings
DEFAULT_SETTINGS = {
    # Cautious default: off. Set true to auto-move Jira issues on CLI completion.
    "jira_auto_transition_on_cli_complete": False,
    "jira_auto_transition_target_status": "Done",

    # Prefer DECISIONSAI_WHATSAPP_DRY_RUN=1 for local claim/review without live relay POST.
    "whatsapp_send_dry_run": False,

    # MemPalace as consolidated memory backend (default ON — dual-write + prefer-read).
    # Soft-fails if chromadb/mempalace missing. Env: DECISIONS_MEMPALACE_MEMORY_BACKEND=0 to disable.
    "mempalace_memory_backend": True,

    # Durable cost ledger (default ON for local recording). Env: DECISIONS_COST_LEDGER_ENABLED.
    # Recording is a no-op when False.
    "cost_ledger_enabled": True,
    # Invoice display: blended (one figure) | explicit (tokens + provider + resource).
    # Env: DECISIONS_COST_INVOICE_DISPLAY. UI query param display= overrides for view only.
    "cost_invoice_display": "blended",
    "development_hot_corner_pinned_project_ids": [],

    'show_splash_video': True,
    'notification_sound': 'bell',
    'incoming_proposal_sound_enabled': True,
    'incoming_proposals_auto_accept': False,
    'whatsapp_intake_approval_enabled': True,
    'workflow_routine_skip_checkpoints': True,
    # Altitude-depth one-shot engine (Phases 1-7)
    'work_contract_v2_enabled': True,
    'turn_arbiter_enabled': True,
    'work_readiness_gate_enabled': True,
    # Trust Kernel: off | shadow | enforce. Env override: DECISIONS_TRUST_KERNEL.
    'trust_kernel_mode': 'off',
    'trust_verifier_enabled': True,
    'trust_sandbox_backend': 'auto',
    'outcome_routing_enabled': True,
    'work_auto_repair_enabled': True,
    'work_auto_repair_max_attempts': 2,
    'trust_receipt_retention_days': 365,
    'recon_scout_enabled': True,
    'adversarial_review_enabled': True,
    'speculative_candidates_enabled': False,
    'speculative_candidate_count': 2,
    'speculative_cost_cap_usd': 2.0,
    # Own projects only; Tensology/client proposals are never auto-accepted.
    'incoming_proposals_auto_accept_projects': ['Orbit', 'Storefront', 'Brightside', 'Northwind', 'MobileApp', 'FieldOps', 'BookingPortal', 'DecisionsAI'],
    'show_about': False,
    'welcome_greet_me': True,
    'telegram_send_online_notice': False,
    'load_on_startup': True,
    'default_project_editor': 'codex',
    'owner_display_name': '',
    'ui_language': 'en',
    'trial_mode': False,
    'assistant_language': '',
    'artifact_language': '',
    'remote_controls_side': 'right',
    'seasonal_composer_theme': 'auto',
    'queue_auto_archive_every': 5,
    'always_confirm_file_operations': True,
    'restore_position': True,
    'oracle_visible': True,
    'selected_oracle': 'oracle',
    'sphere_size': 100,
        'voice_player_proportion': 2.4,
        'voice_player_px': 240,
        'voice_player_locked': True,
        'voice_player_style': 'voice_note',
        'voice_player_rotation': True,
        'voice_processing_mode': 'auto',
    'playback_speed': 1.0,
    # TTS-time barge-in policy: 'smart' (suppress self-echo, keep user
    # barge-in) | 'always' (legacy energy gate) | 'off' (never interrupt).
    'bargein_mode': 'smart',
    # Acoustic echo cancellation engine: 'livekit' (rtc.AudioProcessingModule,
    # real reverse stream — default) | 'pywebrtc' (legacy ring buffer).
    # Env override: DECISIONS_AEC_ENGINE. Falls back to pywebrtc if livekit
    # is unavailable.
    'aec_engine': 'livekit',
    # Audio I/O backend: 'mediadevices' (rtc.MediaDevices APM, device-timed
    # AEC — default) | 'portaudio' (the legacy PyAudio transport).
    # Env override: DECISIONS_AUDIO_BACKEND.
    'audio_backend': 'auto',
    'startup_listening_state': 'remember',
    'hands_free_mode': False,
    'oracle_position': 'Custom',
    'assemblyai_enabled': False,
    'assemblyai_key': '',
    'speechmatics_enabled': False,
    'speechmatics_key': '',
    'openai_enabled': False,
    'openai_key': '',
    'anthropic_enabled': False,
    'anthropic_key': '',
    'openrouter_enabled': False,
    'openrouter_key': '',
    'groq_enabled': False,
    'groq_key': '',
    'kilo_enabled': False,
    'kilo_key': '',
    'gemini_enabled': False,
    'gemini_key': '',
    'nvidia_enabled': False,
    'nvidia_key': '',
    'pixazo_enabled': False,
    'pixazo_key': '',
    'kie_enabled': False,
    'kie_key': '',
    'dev_files_enabled': True,
    'dev_browser_enabled': False,
    'dev_routine_auto_approve_projects': [],
    'dev_calendar_provider': 'auto',
    'icloud_apple_id': '',
    'icloud_app_password': '',
    'icloud_calendar_name': '',
    'fishaudio_enabled': False,
    'fishaudio_key': '',
    'fishaudio_voice': '9a9cf47702da476aa4629e2506d4a857',
    'fishaudio_tts_model': 's3-pro-free',
    'jev_enabled': False,
    'jev_key': '',
    'tensology_push_paused': False,
    'ollama_enabled': True,
    'ollama_url': 'http://localhost:11434/',
    'accepted_eula': False,
    'locked_input': 'System Default',
    'locked_output': 'System Default',
    # Note: Jira and Trello accounts are now stored in connected_accounts JSON field
    'kanban_cli_tool': '',
    'kanban_cli_auth': '',
    'project_cli_auto_refresh_enabled': True,
    'project_cli_low_backend': 'cursor',
    'project_cli_low_model': 'auto',
    'project_cli_low_model_provider': '',
    'project_cli_medium_backend': 'codex',
    'project_cli_medium_model': 'auto',
    'project_cli_medium_model_provider': '',
    'project_cli_high_backend': 'codex',
    'project_cli_high_model': 'gpt-5.3-codex',
    'project_cli_high_model_provider': '',
    'project_cli_low_codex_intelligence': '',
    'project_cli_low_codex_speed': '',
    'project_cli_medium_codex_intelligence': '',
    'project_cli_medium_codex_speed': '',
    'project_cli_high_codex_intelligence': '',
    'project_cli_high_codex_speed': '',
    'project_cli_low_fallback_backend': '',
    'project_cli_low_fallback_model': '',
    'project_cli_low_fallback_model_provider': '',
    'project_cli_medium_fallback_backend': '',
    'project_cli_medium_fallback_model': '',
    'project_cli_medium_fallback_model_provider': '',
    'project_cli_high_fallback_backend': '',
    'project_cli_high_fallback_model': '',
    'project_cli_high_fallback_model_provider': '',
    'project_cli_low_auto': False,
    'project_cli_medium_auto': False,
    'project_cli_high_auto': False,
    'automation_cli_backend': '',
    'automation_cli_model_provider': '',
    'automation_cli_model': '',
    'mcp_server_enabled': False,
    'mcp_server_relay_vendors': '',
    'orchestrator_enabled': True,
    'orchestrator_provider': '',
    'orchestrator_model': '',
    'orchestrator_validator_provider': '',
    'orchestrator_validator_model': '',
    'orchestrator_correction_provider': '',
    'orchestrator_correction_model': '',
    'orchestrator_memory_export_enabled': False,
    'monk_mode_enabled': False,
    'monk_sites': [],
    'monk_schedule_enabled': False,
    'monk_schedule': [],
    'monk_schedule_state': None,
    # Telegram response format settings
    'telegram_text_only_override': False,
    'telegram_auto_match_mode': True,
    'global_ptt_hotkey_enabled': True,
    'global_ptt_hotkey_combo': HOTKEY_DEFAULTS['global_ptt_hotkey_combo'],
    'oracle_size_hotkey_decrease_modifier': HOTKEY_DEFAULTS['oracle_size_hotkey_decrease_modifier'],
    'oracle_size_hotkey_decrease_key': HOTKEY_DEFAULTS['oracle_size_hotkey_decrease_key'],
    'oracle_size_hotkey_increase_modifier': HOTKEY_DEFAULTS['oracle_size_hotkey_increase_modifier'],
    'oracle_size_hotkey_increase_key': HOTKEY_DEFAULTS['oracle_size_hotkey_increase_key'],
    'recording_hotkey_enabled': True,
    'recording_hotkey_modifier': HOTKEY_DEFAULTS['recording_hotkey_modifier'],
    'recording_hotkey_key': HOTKEY_DEFAULTS['recording_hotkey_key'],
    'dictation_hotkey_enabled': HOTKEY_DEFAULTS['dictation_hotkey_enabled'],
    'dictation_hotkey_modifier': HOTKEY_DEFAULTS['dictation_hotkey_modifier'],
    'dictation_hotkey_key': HOTKEY_DEFAULTS['dictation_hotkey_key'],
    'ticket_dictation_hotkey_enabled': HOTKEY_DEFAULTS['ticket_dictation_hotkey_enabled'],
    'ticket_dictation_hotkey_modifier': HOTKEY_DEFAULTS['ticket_dictation_hotkey_modifier'],
    'ticket_dictation_hotkey_key': HOTKEY_DEFAULTS['ticket_dictation_hotkey_key'],
    'instant_dictation': True,
    'live_tts_enabled': False,
    'live_tts_route_agent': False,
    'live_voice_captions_enabled': False,
    'live_screen_annotations_enabled': True,
    'live_profile': 'balanced',
    'live_confirm_policy': 'destructive',
    'live_budget_cap_usd': 1.0,
    'live_no_auto_stop': True,
    'live_socket_mode': 'turn_scoped',
    'live_idle_sleep_s': 3.5,
    'live_capture_max_width': 1280,
    'live_zero_idle_frames': True,
    'live_local_reflexes': True,
    'live_predictive_cursor': True,
    'live_roi_crop_enabled': True,
    'live_deictic_mouse_enabled': True,
    'live_menubar_reflexes_enabled': True,
    'dictation_ticket_use_llm': True,
    'dictation_ticket_model': 'qwen2.5:0.5b',
    'dictation_ticket_timeout': '1.2',
    'dictation_ticket_prompt': '',
    'openai_tts_model': '',
    'openai_tts_instructions': '',
    'elevenlabs_tts_model': 'eleven_flash_v2_5',
    'openai_stt_prompt': '',
    'openai_stt_noise_reduction': '',
    'skin_nav_hotkey_previous_modifier': HOTKEY_DEFAULTS['skin_nav_hotkey_previous_modifier'],
    'skin_nav_hotkey_previous_key': HOTKEY_DEFAULTS['skin_nav_hotkey_previous_key'],
    'skin_nav_hotkey_next_modifier': HOTKEY_DEFAULTS['skin_nav_hotkey_next_modifier'],
    'skin_nav_hotkey_next_key': HOTKEY_DEFAULTS['skin_nav_hotkey_next_key'],
    'skin_select_hotkey_modifier': HOTKEY_DEFAULTS['skin_select_hotkey_modifier'],
    'web_hotkey_chat_modifier': HOTKEY_DEFAULTS['web_hotkey_chat_modifier'],
    'web_hotkey_chat_key': HOTKEY_DEFAULTS['web_hotkey_chat_key'],
    'web_hotkey_projects_modifier': HOTKEY_DEFAULTS['web_hotkey_projects_modifier'],
    'web_hotkey_projects_key': HOTKEY_DEFAULTS['web_hotkey_projects_key'],
    'web_hotkey_actions_modifier': HOTKEY_DEFAULTS['web_hotkey_actions_modifier'],
    'web_hotkey_actions_key': HOTKEY_DEFAULTS['web_hotkey_actions_key'],
    'web_hotkey_snippets_modifier': HOTKEY_DEFAULTS['web_hotkey_snippets_modifier'],
    'web_hotkey_snippets_key': HOTKEY_DEFAULTS['web_hotkey_snippets_key'],
    'web_hotkey_workflows_modifier': HOTKEY_DEFAULTS['web_hotkey_workflows_modifier'],
    'web_hotkey_workflows_key': HOTKEY_DEFAULTS['web_hotkey_workflows_key'],
    'web_hotkey_automations_modifier': HOTKEY_DEFAULTS['web_hotkey_automations_modifier'],
    'web_hotkey_automations_key': HOTKEY_DEFAULTS['web_hotkey_automations_key'],
    'web_hotkey_preferences_modifier': HOTKEY_DEFAULTS['web_hotkey_preferences_modifier'],
    'web_hotkey_preferences_key': HOTKEY_DEFAULTS['web_hotkey_preferences_key'],
    'web_hotkey_ticket_board_modifier': HOTKEY_DEFAULTS['web_hotkey_ticket_board_modifier'],
    'web_hotkey_ticket_board_key': HOTKEY_DEFAULTS['web_hotkey_ticket_board_key'],
}

_oracle_migration_run = False


def _migrate_legacy_oracle_setting(settings: dict) -> dict:
    from distr.core.skin_migration import migrate_selected_oracle

    global _oracle_migration_run
    selected = settings.get('selected_oracle')
    migrated = migrate_selected_oracle(selected) if isinstance(selected, str) and selected else selected
    if migrated != selected:
        settings['selected_oracle'] = migrated
    if not _oracle_migration_run and migrated != selected:
        from distr.core.utils import save_settings_to_db as core_save_settings
        try:
            core_save_settings(settings)
            logging.info("Migrated selected_oracle from '%s' to '%s'", selected, settings['selected_oracle'])
        except Exception as exc:
            logging.error("Failed to persist migrated selected_oracle: %s", exc)
    _oracle_migration_run = True
    return settings


_settings_wrapper_lock = threading.RLock()
_settings_wrapper_cache: Dict[str, Any] | None = None
_settings_wrapper_key: tuple | None = None
_settings_wrapper_at: float = 0.0
_settings_wrapper_hits: int = 0
_settings_wrapper_loads: int = 0
_settings_revision: int = 0


def get_settings_revision() -> int:
    with _settings_wrapper_lock:
        return int(_settings_revision)


def _settings_wrapper_cache_enabled() -> bool:
    raw = os.environ.get("DECISIONS_SETTINGS_CACHE", "").strip().lower()
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    return not bool(os.environ.get("PYTEST_CURRENT_TEST"))


def _settings_wrapper_ttl() -> float:
    try:
        return max(0.0, float(os.environ.get("DECISIONS_SETTINGS_CACHE_TTL", "2.0")))
    except ValueError:
        return 2.0


def invalidate_settings_wrapper_cache() -> None:
    global _settings_wrapper_cache, _settings_wrapper_key, _settings_wrapper_at, _settings_revision
    with _settings_wrapper_lock:
        _settings_wrapper_cache = None
        _settings_wrapper_key = None
        _settings_wrapper_at = 0.0
        _settings_revision += 1


def get_settings_wrapper_cache_stats() -> Dict[str, int]:
    with _settings_wrapper_lock:
        return {
            "hits": _settings_wrapper_hits,
            "db_loads": _settings_wrapper_loads,
            "total_calls": _settings_wrapper_hits + _settings_wrapper_loads,
        }


def load_settings_from_db() -> Dict[str, Any]:
    """
    Load settings from the database.
    
    Returns:
        Dict[str, Any]: Loaded settings dictionary
    """
    global _settings_wrapper_cache, _settings_wrapper_key, _settings_wrapper_at
    global _settings_wrapper_hits, _settings_wrapper_loads, _settings_revision
    if _settings_wrapper_cache_enabled():
        key = (
            os.environ.get("DECISIONS_DB_DIR", ""),
            os.environ.get("HOME", ""),
            os.environ.get("DECISIONSAI_SETTINGS_SECRET", ""),
        )
        ttl = _settings_wrapper_ttl()
        now = time.monotonic()
        with _settings_wrapper_lock:
            if (
                _settings_wrapper_cache is not None
                and _settings_wrapper_key == key
                and (now - _settings_wrapper_at) <= ttl
            ):
                _settings_wrapper_hits += 1
                return copy.deepcopy(_settings_wrapper_cache)
    try:
        from distr.core.utils import load_settings_from_db as core_load_settings
        # Use the core utility to load settings
        settings = core_load_settings()
        
        # If no settings found, return defaults
        if not settings:
            logging.debug("No settings found in database, using defaults")
            return DEFAULT_SETTINGS.copy()
        
        # Merge with defaults for any missing values.
        # IMPORTANT: settings from DB take precedence over defaults, but SQL NULL
        # must not clobber defaults (boolean columns often deserialize as None).
        db_overlay = {k: v for k, v in settings.items() if v is not None}
        merged_settings = {**DEFAULT_SETTINGS, **db_overlay}

        # Resolve retired skins and persist the migration once per process.
        merged_settings = _migrate_legacy_oracle_setting(merged_settings)
        try:
            from distr.core.kanban.tier_fallback import ensure_tier_fallbacks

            merged_settings = ensure_tier_fallbacks(merged_settings)
        except Exception:
            logging.getLogger(__name__).warning("Could not default blank tier fallbacks", exc_info=True)

        # Log EULA status for debugging
        if 'accepted_eula' in merged_settings:
            logging.debug(f"Loaded settings: accepted_eula={merged_settings.get('accepted_eula')}")
        if _settings_wrapper_cache_enabled():
            with _settings_wrapper_lock:
                _settings_wrapper_loads += 1
                _settings_wrapper_cache = copy.deepcopy(merged_settings)
                _settings_wrapper_key = (
                    os.environ.get("DECISIONS_DB_DIR", ""),
                    os.environ.get("HOME", ""),
                    os.environ.get("DECISIONSAI_SETTINGS_SECRET", ""),
                )
                _settings_wrapper_at = time.monotonic()
                _settings_revision += 1
        return merged_settings
    except Exception as e:
        logging.error(f"Error loading settings from database: {str(e)}")
        return DEFAULT_SETTINGS.copy()

def save_settings_to_db(settings: Dict[str, Any]) -> None:
    """
    Save settings to the database.
    
    Args:
        settings (Dict[str, Any]): Settings to save
    """
    try:
        from distr.core.utils import save_settings_to_db as core_save_settings
        try:
            from distr.core.kanban.tier_fallback import ensure_tier_fallbacks

            settings = ensure_tier_fallbacks(settings)
        except Exception:
            logging.getLogger(__name__).warning("Could not default blank tier fallbacks on save", exc_info=True)
        # Use the core utility to save settings
        core_save_settings(settings)
        invalidate_settings_wrapper_cache()
        logging.debug("Settings saved successfully to database")
    except Exception as e:
        logging.error(f"Error saving settings to database: {str(e)}")

def get_system_folder_paths() -> Dict[str, str]:
    """
    Get mapping of common folder names to their actual system paths.
    
    Returns:
        Dict mapping folder names (like "Desktop", "Documents") to full paths
    """
    home = os.path.expanduser("~")
    system = platform.system()
    
    folder_map = {}
    
    if system == "Darwin":  # macOS
        folder_map = {
            "Desktop": os.path.join(home, "Desktop"),
            "Documents": os.path.join(home, "Documents"),
            "Downloads": os.path.join(home, "Downloads"),
            "Pictures": os.path.join(home, "Pictures"),
            "Music": os.path.join(home, "Music"),
            "Movies": os.path.join(home, "Movies"),
            "Applications": "/Applications",
            "my Desktop": os.path.join(home, "Desktop"),
            "my Documents": os.path.join(home, "Documents"),
            "my Downloads": os.path.join(home, "Downloads"),
        }
    elif system == "Windows":
        folder_map = {
            "Desktop": os.path.join(home, "Desktop"),
            "Documents": os.path.join(home, "Documents"),
            "Downloads": os.path.join(home, "Downloads"),
            "Pictures": os.path.join(home, "Pictures"),
            "Music": os.path.join(home, "Music"),
            "Videos": os.path.join(home, "Videos"),
            "my Desktop": os.path.join(home, "Desktop"),
            "my Documents": os.path.join(home, "Documents"),
            "my Downloads": os.path.join(home, "Downloads"),
        }
    else:  # Linux
        folder_map = {
            "Desktop": os.path.join(home, "Desktop"),
            "Documents": os.path.join(home, "Documents"),
            "Downloads": os.path.join(home, "Downloads"),
            "Pictures": os.path.join(home, "Pictures"),
            "Music": os.path.join(home, "Music"),
            "Videos": os.path.join(home, "Videos"),
            "my Desktop": os.path.join(home, "Desktop"),
            "my Documents": os.path.join(home, "Documents"),
            "my Downloads": os.path.join(home, "Downloads"),
        }
    
    return folder_map


def resolve_folder_path(folder_name: str) -> str:
    """
    Resolve a folder name (like "my Desktop") to its actual system path.
    
    Args:
        folder_name: The folder name to resolve (e.g., "my Desktop", "Desktop")
        
    Returns:
        The full path to the folder, or the original name if not found
    """
    folder_map = get_system_folder_paths()
    
    # Try exact match first
    if folder_name in folder_map:
        return folder_map[folder_name]
    
    # Try case-insensitive match
    folder_name_lower = folder_name.lower()
    for key, path in folder_map.items():
        if key.lower() == folder_name_lower:
            return path
    
    # If not found in map, check if it's already a valid path
    if os.path.exists(folder_name):
        return folder_name
    
    # Return original if nothing found
    logging.warning(f"Could not resolve folder path for: {folder_name}")
    return folder_name


def validate_settings(settings: Dict[str, Any]) -> bool:
    """
    Validate settings dictionary.
    
    Args:
        settings (Dict[str, Any]): Settings to validate
        
    Returns:
        bool: True if settings are valid
    """
    try:
        # Check required keys
        required_keys = set(DEFAULT_SETTINGS.keys())
        if not all(key in settings for key in required_keys):
            logging.error("Missing required settings keys")
            return False
            
        # Validate specific settings
        if not isinstance(settings['sphere_size'], (int, float)) or settings['sphere_size'] < 60:
            logging.error("Invalid sphere size")
            return False
            
        if not isinstance(settings['playback_speed'], (int, float)) or settings['playback_speed'] < 0.5:
            logging.error("Invalid playback speed")
            return False
        
        # Validate folder paths if indexed_folders exists
        if 'indexed_folders' in settings:
            indexed_folders = settings['indexed_folders']
            if isinstance(indexed_folders, str):
                try:
                    import json
                    indexed_folders = json.loads(indexed_folders)
                except (json.JSONDecodeError, ValueError):
                    indexed_folders = []
            
            if isinstance(indexed_folders, list):
                for folder in indexed_folders:
                    resolved = resolve_folder_path(folder)
                    if not os.path.exists(resolved):
                        logging.warning(f"Indexed folder path does not exist: {resolved}")
            
        return True
    except Exception as e:
        logging.error(f"Error validating settings: {str(e)}")
        return False
