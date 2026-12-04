"""
Voices routes — /tts/providers, /voices/*, /custom-voices/*, /elevenlabs-voices/*
"""
from fastapi import Request
from fastapi.responses import JSONResponse
import asyncio
import os

from distr.core.paths import DB_DIR

from ._shared import logger


def _openai_tts_voices_for_request(model: str | None = None) -> list[dict]:
    """OpenAI built-in voices for the selected Speech API model."""
    from distr.core.agent.services.tts.openai_tts_config import voices_for_openai_tts_model

    return [{"id": v, "name": v.capitalize()} for v in sorted(voices_for_openai_tts_model(model))]


# Backward-compatible default list (legacy tts-1 set + common extras used by UI).
OPENAI_TTS_VOICES = _openai_tts_voices_for_request(None)

# Same tree as settings.db (distr.core.paths.DB_DIR) — do not use distr/db/custom_voices.
CUSTOM_VOICE_AUDIO_DIR = os.path.join(DB_DIR, "custom_voices")
VOICE_REFERENCE_LIMITS = {
    "pixazo": {"seconds": 12_000, "sample_rate": 24000},
    "coqui": {"seconds": 15_000, "sample_rate": 22050},
}


def _tts_online_provider_verified(settings: dict, provider_id: str) -> bool:
    """Third-party TTS gates mirroring /api/llms/available-providers (enabled + non-empty key)."""
    from distr.core.chat import voice_provider_is_usable

    return voice_provider_is_usable(provider_id, settings)


def fold_db_custom_voices(voices: list, rows) -> list:
    """Prefer local custom_voices rows over API clones of the same id/name."""
    merged = list(voices or [])
    db_ids: set[str] = set()
    db_names: set[str] = set()
    for row in rows or []:
        status = row[3]
        if status != "ready":
            continue
        vid = str(row[2] or f"custom_{row[0]}")
        db_ids.add(vid)
        db_ids.add(str(row[0]))
        db_names.add((row[1] or "").replace("⭐ ", "").strip().lower())
        merged.append({
            "id": vid,
            "name": f"⭐ {row[1]}",
            "custom": True,
            "custom_voice_id": row[0],
            "provider_voice_id": vid,
            "custom_source": "database",
        })
    if not db_ids and not db_names:
        return merged

    def _keep(voice: dict) -> bool:
        if voice.get("custom_voice_id"):
            return True
        vid = str(voice.get("id") or "")
        name = (voice.get("name") or "").replace("⭐ ", "").strip().lower()
        return vid not in db_ids and name not in db_names

    return [voice for voice in merged if _keep(voice)]


def _tts_provider_eligible_for_dropdown(
    settings: dict, provider_meta: dict, voices: list,
) -> bool:
    """Omit providers with no usable voices or unverified cloud credentials."""
    if not voices:
        return False
    ptype = (provider_meta.get("type") or "").strip().lower()
    if ptype == "offline":
        return True
    pid = provider_meta.get("id") or ""
    return _tts_online_provider_verified(settings, pid)


def register_routes(router, templates):

    _voices_cache: dict = {}       # provider_id -> (voices_list, timestamp)
    _voices_cache_ttl = 300.0      # seconds before re-fetching (invalidated on writes)
    _voices_locks: dict[str, asyncio.Lock] = {}

    def _invalidate_voices_cache(provider_id: str | None = None) -> None:
        if provider_id:
            _voices_cache.pop(provider_id, None)
        else:
            _voices_cache.clear()

    def _custom_voice_entry(cv):
        provider_voice_id = cv.provider_voice_id or f"custom_{cv.id}"
        return {
            "id": provider_voice_id,
            "name": f"⭐ {cv.name}",
            "custom": True,
            "custom_voice_id": cv.id,
            "provider_voice_id": provider_voice_id,
            "custom_source": "database",
        }

    def _prepared_reference_path(provider: str, source_path: str, target_dir: str) -> str:
        """Return the provider-ready audio sample used for cloning/transcription."""
        limit = VOICE_REFERENCE_LIMITS.get(provider)
        if not limit or source_path.lower().endswith(".json"):
            return source_path

        from pydub import AudioSegment

        audio = AudioSegment.from_file(source_path)
        audio = audio[: int(limit["seconds"])]
        audio = audio.set_channels(1).set_frame_rate(int(limit["sample_rate"])).set_sample_width(2)
        prepared_path = os.path.join(target_dir, "reference.wav")
        audio.export(prepared_path, format="wav")
        return prepared_path

    async def _transcribe_provider_reference(provider: str, file_path: str) -> str:
        """Transcribe the exact sample used by providers that clip voice references."""
        import shutil
        import tempfile

        target_dir = tempfile.mkdtemp(prefix="decision_voice_ref_")
        try:
            prepared_path = _prepared_reference_path(provider, file_path, target_dir)
            return await _transcribe_audio(prepared_path)
        finally:
            shutil.rmtree(target_dir, ignore_errors=True)

    def _elevenlabs_api_voice_entry(voice):
        category = (getattr(voice, "category", "") or "").strip().lower()
        voice_id = getattr(voice, "voice_id", "") or ""
        name = getattr(voice, "name", voice_id) or voice_id
        is_custom = bool(category and category != "premade")
        if not is_custom:
            return {"id": voice_id, "name": name, "category": category or "premade"}
        label = category.replace("_", " ").title()
        return {
            "id": voice_id,
            "name": f"⭐ {name} ({label})",
            "custom": True,
            "api_cloned": category == "cloned",
            "custom_source": "elevenlabs_api",
            "provider_voice_id": voice_id,
            "category": category,
        }

    async def _get_voices_for_provider(provider_id: str):
        """Fetch voice list for a provider with single-flight coalescing and timeout."""
        import time as _time
        cached = _voices_cache.get(provider_id)
        if cached and (_time.time() - cached[1]) < _voices_cache_ttl:
            logger.debug("Voices cache hit for %s (age: %.1fs)", provider_id, _time.time() - cached[1])
            return cached[0]

        lock = _voices_locks.setdefault(provider_id, asyncio.Lock())
        async with lock:
            # Re-check after acquiring lock so concurrent callers reuse the single fetch.
            cached = _voices_cache.get(provider_id)
            if cached and (_time.time() - cached[1]) < _voices_cache_ttl:
                return cached[0]
            stale_voices = cached[0] if cached else None
            return await _fetch_voices_for_provider_unlocked(provider_id, stale_voices)

    async def _fetch_voices_for_provider_unlocked(provider_id: str, stale_voices=None):
        import time as _time
        voices = []
        try:
            if provider_id == "kokoro":
                from distr.core.agent.constants import KOKORO_VOICES
                voices = [{"id": vid, "name": name} for vid, name in KOKORO_VOICES.items()]
            elif provider_id == "elevenlabs":
                from distr.core.settings import load_settings_from_db
                settings = load_settings_from_db()
                api_key = settings.get("elevenlabs_key", "").strip()
                if api_key:
                    def _el_voices():
                        from elevenlabs import ElevenLabs
                        client = ElevenLabs(api_key=api_key)
                        return [_elevenlabs_api_voice_entry(v) for v in client.voices.get_all().voices]

                    voices = await asyncio.wait_for(
                        asyncio.get_running_loop().run_in_executor(None, _el_voices),
                        timeout=3.5,
                    )
            elif provider_id == "openai":
                from distr.core.settings import load_settings_from_db
                _oa_settings = load_settings_from_db()
                voices = _openai_tts_voices_for_request(_oa_settings.get("openai_tts_model"))
            elif provider_id == "coqui":
                from distr.core.agent.constants import COQUI_VOICES
                voices = [{"id": vid, "name": name} for vid, name in COQUI_VOICES.items()]
            elif provider_id == "supertonic":
                from distr.core.agent.services.tts.supertonic_descriptor import SUPERTONIC_VOICES
                voices = [{"id": vid, "name": name} for vid, name in SUPERTONIC_VOICES.items()]
            elif provider_id == "pixazo":
                from distr.core.agent.services.tts.pixazo_descriptor import PIXAZO_VOICES
                voices = [dict(v) for v in PIXAZO_VOICES]
            elif provider_id == "fishaudio":
                from distr.core.agent.services.tts.registry import tts_registry
                voices = await asyncio.wait_for(
                    asyncio.get_running_loop().run_in_executor(
                        None, tts_registry.get("fishaudio").get_voices
                    ),
                    timeout=3.5,
                )
        except Exception as e:
            logger.warning("Could not load voices for %s: %s", provider_id, e)
            if stale_voices is not None:
                return stale_voices

        # Append custom voices from DB (status=ready)
        # For ElevenLabs: API cloned voices are already marked custom above.
        # DB entries take precedence — replace API-cloned entries that match DB records.
        if provider_id in ("kokoro", "elevenlabs", "coqui", "supertonic", "pixazo", "fishaudio"):
            try:
                from distr.core.db import get_session
                from sqlalchemy import text
                session = get_session()
                try:
                    rows = session.execute(text(
                        "SELECT id, name, provider_voice_id, status FROM custom_voices "
                        "WHERE provider = :p AND status != 'failed'"
                    ), {"p": provider_id}).fetchall()
                    logger.info("Custom voices for %s: %s", provider_id, [(r[0], r[1], r[2], r[3]) for r in rows])
                    before = len(voices)
                    voices = fold_db_custom_voices(voices, rows)
                    logger.info("Folded custom voices for %s: %d -> %d", provider_id, before, len(voices))
                finally:
                    session.close()
            except Exception as e:
                logger.warning("Could not load custom voices for %s: %s", provider_id, e)

        # Cache the result
        import time as _time
        _voices_cache[provider_id] = (voices, _time.time())
        return voices

    @router.get("/tts/providers")
    async def get_tts_providers():
        """Return all enabled TTS providers with their voices. Single source of truth for the UI."""
        from distr.core.agent.constants import TTS_PROVIDERS
        from distr.core.settings import load_settings_from_db

        settings = load_settings_from_db()
        result = []
        enabled = [p for p in TTS_PROVIDERS if p["enabled"]]
        voice_lists = await asyncio.gather(*[_get_voices_for_provider(p["id"]) for p in enabled])
        for p, voices in zip(enabled, voice_lists):
            if not _tts_provider_eligible_for_dropdown(settings, p, voices):
                continue
            entry = {
                "id": p["id"],
                "name": p["name"],
                "type": p["type"],
                "default_voice": p["default_voice"],
                "settings_key": p["settings_key"],
                "voices": voices,
                "supports_custom_voices": p.get("supports_custom_voices", False),
            }
            limit = p.get("custom_voice_limit", 0)
            if limit:
                entry["custom_voice_limit"] = limit
            result.append(entry)
        return result

    @router.get("/voices/kokoro")
    async def get_kokoro_voices():
        """Return canonical Kokoro voice list plus any custom cloned voices."""
        try:
            from distr.core.agent.constants import KOKORO_VOICES
            voices = [{"id": vid, "name": name} for vid, name in KOKORO_VOICES.items()]
        except Exception as e:
            logger.warning(f"Could not load KOKORO_VOICES: {e}")
            voices = [{"id": "af_heart", "name": "Heart"}]

        # Append custom voices (Kanade voice cloning)
        try:
            from distr.core.db import get_session, CustomVoice
            session = get_session()
            try:
                customs = session.query(CustomVoice).filter(
                    CustomVoice.provider == 'kokoro', CustomVoice.status == 'ready'
                ).all()
                for cv in customs:
                    voices.append(_custom_voice_entry(cv))
            finally:
                session.close()
        except Exception as e:
            logger.debug("Could not load Kokoro custom voices: %s", e)

        return voices

    @router.get("/voices/elevenlabs")
    async def get_elevenlabs_voices():
        """Return ElevenLabs voices from API using saved key (dynamic)."""
        try:
            from distr.core.settings import load_settings_from_db
            settings = load_settings_from_db()
            api_key = settings.get("elevenlabs_key", "").strip()
            if not api_key:
                return []
            from elevenlabs import ElevenLabs
            client = ElevenLabs(api_key=api_key)
            voices = client.voices.get_all().voices
            result = []
            for v in voices:
                result.append(_elevenlabs_api_voice_entry(v))
            return result
        except Exception as e:
            logger.warning(f"Could not load ElevenLabs voices: {e}")
            return []

    @router.get("/voices/openai")
    async def get_openai_voices(model: str = None):
        """Return OpenAI TTS voice list for the selected Speech API model."""
        if model is None:
            try:
                from distr.core.settings import load_settings_from_db
                model = load_settings_from_db().get("openai_tts_model")
            except Exception:
                model = None
        return _openai_tts_voices_for_request(model)

    @router.get("/voices/coqui")
    async def get_coqui_voices():
        """Return Coqui VCTK voice list plus any custom cloned voices (XTTS v2)."""
        try:
            from distr.core.agent.constants import COQUI_VOICES
            voices = [{"id": vid, "name": name} for vid, name in COQUI_VOICES.items()]
        except Exception as e:
            logger.warning("Could not load COQUI_VOICES: %s", e)
            voices = [{"id": "p225", "name": "Sarah"}]

        # Append custom cloned voices
        try:
            from distr.core.db import get_session, CustomVoice
            session = get_session()
            try:
                customs = session.query(CustomVoice).filter(
                    CustomVoice.provider == 'coqui', CustomVoice.status == 'ready'
                ).all()
                for cv in customs:
                    voices.append(_custom_voice_entry(cv))
            finally:
                session.close()
        except Exception as e:
            logger.debug("Could not load Coqui custom voices: %s", e)

        return voices

    # ── Custom Voices CRUD ──────────────────────────────────────────────

    @router.get("/custom-voices")
    async def list_custom_voices(provider: str = None):
        """List custom voices, optionally filtered by provider."""
        from distr.core.db import get_session, CustomVoice
        session = get_session()
        try:
            q = session.query(CustomVoice)
            if provider:
                q = q.filter(CustomVoice.provider == provider)
            voices = q.order_by(CustomVoice.created_date.desc()).all()
            return [
                {
                    "id": v.id,
                    "name": v.name,
                    "provider": v.provider,
                    "system_prompt": v.system_prompt or "",
                    "personality": v.personality or "",
                    "status": v.status,
                    "provider_voice_id": v.provider_voice_id or "",
                    "error_message": v.error_message or "",
                }
                for v in voices
            ]
        finally:
            session.close()

    @router.post("/custom-voices")
    async def create_custom_voice(request: Request):
        """Create a custom voice. Accepts multipart form: name, provider, system_prompt, audio files."""
        from distr.core.db import get_session, CustomVoice
        form = await request.form()
        name = (form.get("name") or "").strip()
        provider = (form.get("provider") or "").strip().lower()
        system_prompt = (form.get("system_prompt") or "").strip()
        personality = (form.get("personality") or "").strip()
        gender = (form.get("gender") or "female").strip().lower()
        if gender not in ("male", "female"):
            gender = "female"

        if not name:
            return JSONResponse({"error": "Name is required"}, status_code=400)
        if provider not in ("elevenlabs", "kokoro", "coqui", "supertonic", "pixazo", "fishaudio"):
            return JSONResponse({"error": "Provider must be elevenlabs, kokoro, coqui, supertonic, pixazo, or fishaudio"}, status_code=400)

        # Check ElevenLabs limit (max 5 custom voices)
        session = get_session()
        try:
            if provider == "elevenlabs":
                count = session.query(CustomVoice).filter(
                    CustomVoice.provider == "elevenlabs",
                    CustomVoice.status != "failed",
                ).count()
                if count >= 5:
                    return JSONResponse({"error": "ElevenLabs allows a maximum of 5 custom voices"}, status_code=400)

            # Create DB record
            voice = CustomVoice(name=name, provider=provider, system_prompt=system_prompt, personality=personality, gender=gender, status="pending")
            session.add(voice)
            session.commit()
            voice_id = voice.id

            # Save uploaded audio files
            audio_dir = os.path.join(CUSTOM_VOICE_AUDIO_DIR, str(voice_id))
            os.makedirs(audio_dir, exist_ok=True)
            voice.audio_dir = audio_dir

            saved_files = []
            for key in form:
                item = form[key]
                if hasattr(item, 'filename') and item.filename:
                    # It's an uploaded file
                    safe_name = os.path.basename(item.filename)
                    dest = os.path.join(audio_dir, safe_name)
                    content = await item.read()
                    with open(dest, 'wb') as f:
                        f.write(content)
                    saved_files.append(dest)

            if provider == "supertonic" and not any(p.lower().endswith(".json") for p in saved_files):
                voice.status = "failed"
                voice.error_message = "Supertonic custom voices require a Voice Builder .json file"
                session.commit()
                return JSONResponse({"error": "Supertonic custom voices require a Voice Builder .json file"}, status_code=400)

            if not saved_files:
                voice.status = "failed"
                voice.error_message = "At least one audio file is required"
                session.commit()
                return JSONResponse({"error": "At least one audio file is required"}, status_code=400)

            if provider in VOICE_REFERENCE_LIMITS:
                source_audio = next((p for p in saved_files if not p.lower().endswith(".json")), None)
                if source_audio:
                    prepared_path = _prepared_reference_path(provider, source_audio, audio_dir)
                    for path in saved_files:
                        if path != prepared_path:
                            try:
                                os.remove(path)
                            except OSError:
                                pass
                    saved_files = [prepared_path]
                    try:
                        voice.system_prompt = await _transcribe_audio(prepared_path)
                    except Exception as transcribe_error:
                        logger.warning(
                            "Could not transcribe prepared %s custom voice reference: %s",
                            provider,
                            transcribe_error,
                        )

            session.commit()
        finally:
            session.close()

        # Kick off async processing in background
        import threading
        threading.Thread(
            target=_process_voice_bg,
            args=(voice_id,),
            daemon=True,
        ).start()

        return JSONResponse({"id": voice_id, "status": "processing", "name": name})

    @router.delete("/custom-voices/{voice_id}")
    async def delete_custom_voice(voice_id: int):
        """Delete a custom voice and its audio files."""
        from distr.core.db import get_session, CustomVoice
        import shutil
        session = get_session()
        try:
            voice = session.query(CustomVoice).filter(CustomVoice.id == voice_id).first()
            if not voice:
                return JSONResponse({"error": "Not found"}, status_code=404)

            # Delete remote clone when the vendor owns it
            if voice.provider == "elevenlabs" and voice.provider_voice_id:
                try:
                    from distr.core.settings import load_settings_from_db
                    settings = load_settings_from_db()
                    api_key = (settings.get("elevenlabs_key") or "").strip()
                    if api_key:
                        from elevenlabs import ElevenLabs
                        client = ElevenLabs(api_key=api_key)
                        client.voices.delete(voice.provider_voice_id)
                except Exception as e:
                    logger.warning("Could not delete ElevenLabs voice %s: %s", voice.provider_voice_id, e)
            elif voice.provider == "fishaudio" and voice.provider_voice_id:
                try:
                    from distr.core.settings import load_settings_from_db
                    from distr.core.agent.services.tts.fishaudio_client import delete_voice_model

                    settings = load_settings_from_db()
                    delete_voice_model(
                        (settings.get("fishaudio_key") or "").strip(),
                        voice.provider_voice_id,
                    )
                except Exception as e:
                    logger.warning("Could not delete Fish Audio voice %s: %s", voice.provider_voice_id, e)

            # Delete audio files
            if voice.audio_dir and os.path.isdir(voice.audio_dir):
                shutil.rmtree(voice.audio_dir, ignore_errors=True)

            session.delete(voice)
            session.commit()
            _invalidate_voices_cache(provider)
            return JSONResponse({"success": True})
        finally:
            session.close()

    @router.delete("/elevenlabs-voices/{voice_id}")
    async def delete_elevenlabs_voice_by_provider_id(voice_id: str):
        """Delete a cloned ElevenLabs voice directly via the API (not in local DB)."""
        try:
            from distr.core.settings import load_settings_from_db
            settings = load_settings_from_db()
            api_key = (settings.get("elevenlabs_key") or "").strip()
            if not api_key:
                return JSONResponse({"error": "No ElevenLabs API key configured"}, status_code=400)
            from elevenlabs import ElevenLabs
            client = ElevenLabs(api_key=api_key)
            client.voices.delete(voice_id)
            _invalidate_voices_cache("elevenlabs")
            return JSONResponse({"success": True})
        except Exception as e:
            logger.warning("Could not delete ElevenLabs voice %s: %s", voice_id, e)
            return JSONResponse({"error": str(e)}, status_code=500)

    @router.delete("/fishaudio-voices/{voice_id}")
    async def delete_fishaudio_voice_by_provider_id(voice_id: str):
        """Delete a Fish studio clone that is not stored in the local custom_voices table."""
        try:
            from distr.core.settings import load_settings_from_db
            from distr.core.agent.services.tts.fishaudio_client import delete_voice_model

            settings = load_settings_from_db()
            api_key = (settings.get("fishaudio_key") or "").strip()
            if not api_key:
                return JSONResponse({"error": "No Fish Audio API key configured"}, status_code=400)
            delete_voice_model(api_key, voice_id)
            _invalidate_voices_cache("fishaudio")
            return JSONResponse({"success": True})
        except Exception as e:
            logger.warning("Could not delete Fish Audio voice %s: %s", voice_id, e)
            return JSONResponse({"error": str(e)}, status_code=500)

    @router.get("/custom-voices/{voice_id}/reference-audio")
    async def get_custom_voice_reference_audio(voice_id: int):
        """Serve reference WAV locally (fallback when relay staging is not used)."""
        from fastapi.responses import FileResponse
        from distr.core.agent.services.tts.pixazo_descriptor import PixazoDescriptor
        from distr.core.db import get_session, CustomVoice

        session = get_session()
        try:
            voice = session.query(CustomVoice).filter(CustomVoice.id == voice_id).first()
            if not voice or voice.provider != "pixazo":
                return JSONResponse({"error": "Not found"}, status_code=404)
            path = PixazoDescriptor.reference_audio_path(f"custom_{voice_id}")
            if not path or not os.path.isfile(path):
                return JSONResponse({"error": "Reference audio not found"}, status_code=404)
            return FileResponse(path, media_type="audio/wav", filename=os.path.basename(path))
        finally:
            session.close()

    @router.get("/custom-voices/{voice_id}/status")
    async def get_custom_voice_status(voice_id: int):
        """Poll processing status of a custom voice."""
        from distr.core.db import get_session, CustomVoice
        session = get_session()
        try:
            voice = session.query(CustomVoice).filter(CustomVoice.id == voice_id).first()
            if not voice:
                return JSONResponse({"error": "Not found"}, status_code=404)
            return {"id": voice.id, "status": voice.status, "error_message": voice.error_message or ""}
        finally:
            session.close()

    @router.patch("/custom-voices/{voice_id}")
    async def update_custom_voice(voice_id: int, request: Request):
        """Update a custom voice (currently only personality is editable)."""
        from distr.core.db import get_session, CustomVoice
        from datetime import datetime
        session = get_session()
        try:
            voice = session.query(CustomVoice).filter(CustomVoice.id == voice_id).first()
            if not voice:
                return JSONResponse({"error": "Not found"}, status_code=404)
            body = await request.json()
            if "personality" in body:
                voice.personality = (body["personality"] or "").strip()
            voice.modified_date = datetime.utcnow()
            session.commit()
            return JSONResponse({"success": True})
        except Exception as e:
            logger.error("Failed to update custom voice %s: %s", voice_id, e, exc_info=True)
            return JSONResponse({"error": str(e)}, status_code=500)
        finally:
            session.close()

    @router.post("/custom-voices/transcribe")
    async def transcribe_audio_for_custom_voice(request: Request):
        """Transcribe an uploaded audio file and return the text. Used by the custom voice modal."""
        form = await request.form()
        provider = (form.get("provider") or "").strip().lower()
        audio_file = None
        for key in form:
            item = form[key]
            if hasattr(item, 'filename') and item.filename:
                audio_file = item
                break
        if not audio_file:
            return JSONResponse({"error": "No audio file provided"}, status_code=400)

        import tempfile
        content = await audio_file.read()
        suffix = os.path.splitext(audio_file.filename or "audio.wav")[1] or ".wav"
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
        try:
            tmp.write(content)
            tmp.close()
            transcript = await _transcribe_provider_reference(provider, tmp.name)
            return {"transcript": transcript}
        except Exception as e:
            logger.error("Transcription failed: %s", e, exc_info=True)
            return JSONResponse({"error": str(e)[:200]}, status_code=500)
        finally:
            try:
                os.unlink(tmp.name)
            except OSError:
                pass

    async def _transcribe_audio(file_path: str) -> str:
        """Delegate to voice_cloning service."""
        from distr.core.audio.voice_cloning import transcribe_audio_file
        return transcribe_audio_file(file_path)

    def _process_voice_bg(voice_id: int):
        """Delegate to voice_cloning service."""
        from distr.core.audio.voice_cloning import process_custom_voice
        try:
            process_custom_voice(voice_id)
        finally:
            _invalidate_voices_cache()
