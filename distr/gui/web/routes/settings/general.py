"""
General routes — /general, /voice/*, /oracle/*, /play-voice
"""
import asyncio

from fastapi import Request
from fastapi.responses import JSONResponse

from distr.core.hotkeys import DEFAULTS as HOTKEY_DEFAULTS
from distr.core.skin_config import MAX_SKIN_SIZE_SCALE, MIN_SKIN_SIZE_SCALE

from ._shared import (
    logger,
    GeneralSettings,
    VoiceSelectionUpdate,
    PlayVoiceRequest,
    PlaybackSpeedUpdate,
    SpeechVolumeUpdate,
    VadThresholdUpdate,
    BargeinModeUpdate,
    ElevenLabsVoiceSettingsUpdate,
    OraclePositionUpdate,
    UiPreferencesUpdate,
    route_handler,
)

from pydantic import BaseModel, Field


# Local model for oracle size — endpoint stays in general.py
class OracleSizeUpdate(BaseModel):
    sphere_size: int = Field(ge=MIN_SKIN_SIZE_SCALE, le=MAX_SKIN_SIZE_SCALE)


def register_routes(router, templates):

    @router.get("/general")
    @route_handler("load general settings")
    async def get_general_settings():
        """Get current general settings"""
        from distr.core.agent.constants import normalize_voice_provider
        from distr.core.agent.owner_identity import system_owner_name
        from distr.core.i18n import (
            get_ui_direction,
            list_supported_languages,
            normalize_language,
            normalize_optional_language,
            normalize_remote_controls_side,
        )
        from distr.core.settings import load_settings_from_db

        settings = load_settings_from_db()
        ui_language = normalize_language(settings.get("ui_language"))
        assistant_language = normalize_optional_language(settings.get("assistant_language"), allow_auto=True)
        artifact_language = normalize_optional_language(settings.get("artifact_language"), allow_auto=False)
        remote_controls_side = normalize_remote_controls_side(settings.get("remote_controls_side"))
        from distr.core.services.settings_service import normalize_remote_preferences
        remote_preferences = normalize_remote_preferences(
            settings.get("remote_preferences"),
            dictation_mode_fallback=settings.get("remote_dictation_mode"),
        )
        remote_dictation_mode = remote_preferences["dictation_mode"]

        # Prefer tts_provider (canonical id from chat create / agent) then voice_provider (may be display text)
        _raw_vp = settings.get("tts_provider") or settings.get("voice_provider") or "kokoro"
        _voice_provider_id = normalize_voice_provider(str(_raw_vp))

        return JSONResponse({
            "show_splash_video": settings.get("show_splash_video", False),
            "notification_sound": settings.get("notification_sound", "bell"),
            "incoming_proposal_sound_enabled": settings.get("incoming_proposal_sound_enabled", True),
            "show_about": settings.get("show_about", False),
            "welcome_greet_me": settings.get("welcome_greet_me", False),
            "telegram_send_online_notice": settings.get("telegram_send_online_notice", False),
            "load_on_startup": settings.get("load_on_startup", True),
            "default_project_editor": settings.get("default_project_editor", "codex"),
            "owner_display_name": (settings.get("owner_display_name") or "").strip(),
            "resolved_system_name": system_owner_name(),
            "ui_language": ui_language,
            "ui_direction": get_ui_direction(ui_language),
            "assistant_language": assistant_language,
            "artifact_language": artifact_language,
            "remote_controls_side": remote_controls_side,
            "remote_dictation_mode": remote_dictation_mode,
            "remote_preferences": remote_preferences,
            "supported_languages": list_supported_languages(),
            "seasonal_composer_theme": settings.get("seasonal_composer_theme") or "auto",
            "queue_auto_archive_every": (
                5 if settings.get("queue_auto_archive_every") is None
                else max(0, min(100, int(settings.get("queue_auto_archive_every"))))
            ),
            "listening_state": settings.get("listening_state", "remember"),
            # Canonical id for UI selects (normalized). DB may store descriptor display name in tts_provider.
            "tts_provider": _voice_provider_id,
            "voice_provider": _voice_provider_id,
            # Legacy single column: active voice model id for the current provider path (see also per-provider *_voice).
            "tts_voice": settings.get("tts_voice", ""),
            "kokoro_voice": settings.get("kokoro_voice", "af_heart"),
            "elevenlabs_voice": settings.get("elevenlabs_voice", "default"),
            "openai_voice": settings.get("openai_voice", "alloy"),
            "elevenlabs_tts_model": settings.get("elevenlabs_tts_model", "eleven_flash_v2_5"),
            "coqui_voice": settings.get("coqui_voice", "p225"),
            "f5tts_voice": settings.get("f5tts_voice", "default"),
            "voxcpm_voice": settings.get("voxcpm_voice", "default"),
            "pixazo_voice": settings.get("pixazo_voice", "voxcpm"),
            "pixazo_dit_steps": int(settings.get("pixazo_dit_steps") or 6),
            "fishaudio_voice": settings.get("fishaudio_voice", "9a9cf47702da476aa4629e2506d4a857"),
            "fishaudio_tts_model": settings.get("fishaudio_tts_model", "s2.1-pro-free"),
            "supertonic_voice": settings.get("supertonic_voice", "M1"),
            "chatterbox_voice": settings.get("chatterbox_voice", "default"),
            "playback_speed": settings.get("playback_speed", 1.0),
            "speech_volume": settings.get("speech_volume", 100),
            "vad_threshold": settings.get("vad_threshold", 50),
            "bargein_mode": settings.get("bargein_mode", "smart"),
            "elevenlabs_stability": settings.get("elevenlabs_stability", 0.5),
            "elevenlabs_similarity_boost": settings.get("elevenlabs_similarity_boost", 0.6),
            "elevenlabs_style": settings.get("elevenlabs_style", 0.25),
            "elevenlabs_use_speaker_boost": settings.get("elevenlabs_use_speaker_boost", True),
            "restore_position": settings.get("restore_position", True),
            "oracle_position": settings.get("oracle_position", "custom"),
            "global_ptt_hotkey_enabled": settings.get("global_ptt_hotkey_enabled", True),
            "global_ptt_hotkey_combo": settings.get("global_ptt_hotkey_combo", HOTKEY_DEFAULTS["global_ptt_hotkey_combo"]),
        })

    @router.post("/general")
    @route_handler("save general settings")
    async def save_general_settings_route(settings_data: GeneralSettings, request: Request):
        """Save general settings and update oracle"""
        from distr.core.i18n import normalize_language, translate
        from distr.core.services.settings_service import save_general_settings

        save_general_settings(settings_data)
        lang = normalize_language(settings_data.ui_language)
        return JSONResponse({
            "success": True,
            "ui_language": lang,
            "remote_controls_side": settings_data.remote_controls_side,
            "message": translate("api.settings_saved", lang=lang),
        })

    @router.get("/i18n")
    @route_handler("load i18n catalog")
    async def get_i18n_catalog(request: Request, lang: str | None = None):
        """Return localized catalog, supported languages, and current remote layout side."""
        from distr.core.i18n import (
            get_catalog,
            get_remote_controls_side,
            normalize_language,
            resolve_request_language,
        )

        active_lang = normalize_language(lang) if lang else resolve_request_language(request)
        payload = get_catalog(active_lang)
        payload["remote_controls_side"] = get_remote_controls_side()
        return JSONResponse(payload)

    @router.get("/i18n/{lang}/{namespace}")
    @route_handler("load i18n namespace bundle")
    async def get_i18n_namespace_bundle(
        lang: str,
        namespace: str,
        request: Request,
        v: str | None = None,
    ):
        """Return a content-hashed, HTTP-cacheable locale namespace bundle."""
        from fastapi.responses import Response
        from distr.core.i18n import (
            SUPPORTED_LANGUAGES,
            get_namespace_bundle,
            normalize_language,
        )

        active_lang = normalize_language(lang)
        messages, content_hash = get_namespace_bundle(active_lang, namespace)
        etag = f'"{active_lang}-{namespace}-{content_hash}"'
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers={"ETag": etag})

        cache_control = (
            "public, max-age=31536000, immutable"
            if v and v == content_hash
            else "public, max-age=300, must-revalidate"
        )
        return JSONResponse(
            {
                "language": active_lang,
                "dir": SUPPORTED_LANGUAGES[active_lang]["dir"],
                "bcp47": SUPPORTED_LANGUAGES[active_lang]["bcp47"],
                "namespace": namespace,
                "hash": content_hash,
                "messages": messages,
            },
            headers={"ETag": etag, "Cache-Control": cache_control},
        )

    @router.post("/preferences")
    @route_handler("update UI preferences")
    async def update_ui_preferences_route(body: UiPreferencesUpdate):
        """Persist ui_language and/or remote_controls_side and broadcast in real time."""
        from distr.core.i18n import translate
        from distr.core.services.settings_service import update_ui_preferences

        result = update_ui_preferences(
            ui_language=body.ui_language,
            assistant_language=body.assistant_language,
            artifact_language=body.artifact_language,
            remote_controls_side=body.remote_controls_side,
            remote_dictation_mode=body.remote_dictation_mode,
            remote_preferences=body.remote_preferences,
        )
        return JSONResponse({
            "success": True,
            **result,
            "message": translate("api.preferences_saved", lang=result["ui_language"]),
        })

    @router.post("/general/voice-selection")
    @route_handler("save voice selection from chat UI")
    async def save_voice_selection_route(body: VoiceSelectionUpdate):
        """Persist TTS provider and voice model to global settings (same as General tab)."""
        from distr.core.i18n import translate
        from distr.core.services.settings_service import save_voice_selection

        save_voice_selection(body.voice_provider, body.voice_model)
        return JSONResponse({"success": True, "message": translate("api.voice_saved")})

    @router.post("/about/show")
    @route_handler("show about window")
    async def show_about_window():
        """Show the about window and play the splash sound via the desktop app."""
        from distr.core.signals import signal_manager
        signal_manager.show_about_window.emit()
        return JSONResponse({"success": True})

    @router.post("/voice/playback-speed")
    @route_handler("update playback speed")
    async def update_playback_speed_route(data: PlaybackSpeedUpdate):
        """Update playback speed, persist to DB, and emit signal."""
        from distr.core.services.settings_service import update_playback_speed
        speed = update_playback_speed(data.playback_speed)
        return JSONResponse({"success": True, "playback_speed": speed})

    @router.post("/voice/speech-volume")
    @route_handler("update speech volume")
    async def update_speech_volume_route(data: SpeechVolumeUpdate):
        """Update speech volume, persist to DB, and emit signal."""
        from distr.core.services.settings_service import update_speech_volume
        volume = update_speech_volume(data.speech_volume)
        return JSONResponse({"success": True, "speech_volume": volume})

    @router.post("/voice/vad-threshold")
    @route_handler("update VAD threshold")
    async def update_vad_threshold_route(data: VadThresholdUpdate):
        """Update VAD threshold, persist to DB, and emit signal."""
        from distr.core.services.settings_service import update_vad_threshold
        threshold = update_vad_threshold(data.vad_threshold)
        return JSONResponse({"success": True, "vad_threshold": threshold})

    @router.post("/voice/bargein-mode")
    @route_handler("update barge-in mode")
    async def update_bargein_mode_route(data: BargeinModeUpdate):
        """Update TTS-time barge-in policy, persist to DB, and emit signal."""
        from distr.core.services.settings_service import update_bargein_mode
        mode = update_bargein_mode(data.bargein_mode)
        return JSONResponse({"success": True, "bargein_mode": mode})

    @router.post("/voice/elevenlabs-settings")
    @route_handler("update ElevenLabs voice settings")
    async def update_elevenlabs_voice_settings_route(data: ElevenLabsVoiceSettingsUpdate):
        """Update ElevenLabs voice settings, persist to DB, emit signal, clear cache."""
        from distr.core.services.settings_service import update_elevenlabs_settings
        stability, similarity_boost, style, use_speaker_boost = update_elevenlabs_settings(
            data.stability, data.similarity_boost, data.style, data.use_speaker_boost
        )
        return JSONResponse({
            "success": True,
            "elevenlabs_stability": stability,
            "elevenlabs_similarity_boost": similarity_boost,
            "elevenlabs_style": style,
            "elevenlabs_use_speaker_boost": use_speaker_boost,
        })

    @router.post("/oracle/position")
    @route_handler("update oracle position")
    async def update_oracle_position_route(data: OraclePositionUpdate):
        """Update oracle position, persist to DB, and emit signal."""
        from distr.core.services.settings_service import update_oracle_position
        pos = update_oracle_position(data.oracle_position)
        return JSONResponse({"success": True, "oracle_position": pos})

    @router.post("/oracle/size")
    @route_handler("update oracle size")
    async def update_oracle_size_route(data: OracleSizeUpdate):
        """Update oracle size, persist to DB, and emit signal."""
        from distr.core.services.settings_service import update_oracle_size
        actual_size = update_oracle_size(data.sphere_size)
        return JSONResponse({"success": True, "sphere_size": data.sphere_size, "pixels": actual_size})

    @router.post("/play-voice")
    @route_handler("generate voice sample")
    async def play_voice_endpoint(request: PlayVoiceRequest):
        """Generate a voice sample and serve it as WAV for browser playback."""
        from pathlib import Path

        from distr.core.audio.tts_handler import generate_voice_sample
        from starlette.responses import Response
        from distr.core.settings import load_settings_from_db

        from distr.core.agent.constants import normalize_voice_provider

        provider_raw = (request.provider or "").strip()
        provider = normalize_voice_provider(provider_raw)
        voice = (request.voice or "").strip()
        voice_name = (request.voice_name or "").strip() or voice

        # Defensively resolve ElevenLabs voice IDs
        if provider == "elevenlabs":
            try:
                settings = load_settings_from_db()
                api_key = (settings.get("elevenlabs_key", "") or "").strip()
                if api_key:
                    from elevenlabs import ElevenLabs
                    client = ElevenLabs(api_key=api_key)
                    available_voices = client.voices.get_all().voices or []
                    by_id = {v.voice_id: v.voice_id for v in available_voices if getattr(v, "voice_id", None)}
                    by_name = {
                        (v.name or "").strip().lower(): v.voice_id
                        for v in available_voices
                        if getattr(v, "voice_id", None) and getattr(v, "name", None)
                    }

                    requested = (voice or "").strip()
                    requested_l = requested.lower()
                    configured_voice = (settings.get("elevenlabs_voice", "") or "").strip()
                    fallback_voice = available_voices[0].voice_id if available_voices else ""

                    if requested in by_id:
                        resolved_voice = requested
                    elif requested_l and requested_l in by_name:
                        resolved_voice = by_name[requested_l]
                    elif voice_name and voice_name.lower() in by_name:
                        resolved_voice = by_name[voice_name.lower()]
                    elif configured_voice in by_id:
                        resolved_voice = configured_voice
                    else:
                        resolved_voice = fallback_voice

                    if resolved_voice and resolved_voice != voice:
                        logger.info(
                            "play-voice normalized ElevenLabs voice from '%s' to '%s'",
                            voice, resolved_voice,
                        )
                        voice = resolved_voice
            except Exception as resolve_err:
                logger.warning("play-voice ElevenLabs voice normalization failed: %s", resolve_err)

        loop = asyncio.get_event_loop()
        try:
            wav_path = await loop.run_in_executor(
                None,
                lambda: generate_voice_sample(provider, voice, request.speed, voice_name),
            )
        except ValueError as gen_err:
            return JSONResponse({"error": str(gen_err)}, status_code=400)
        logger.info(
            "play-voice served: provider_raw=%r resolved_provider=%r voice=%r speed=%s file=%s",
            request.provider,
            provider,
            voice,
            request.speed,
            wav_path,
        )

        # Read into memory so the response body always matches what was just written (avoids
        # sendfile / inode reuse edge cases with FileResponse on repeated previews).
        payload = Path(wav_path).read_bytes()
        return Response(
            content=payload,
            media_type="audio/wav",
            headers={
                "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                "Pragma": "no-cache",
                "Content-Length": str(len(payload)),
            },
        )
