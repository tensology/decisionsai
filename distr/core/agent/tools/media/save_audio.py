"""
Save Audio Tool for LangChain.

This tool saves clipboard content as a WAV or MP3 file using TTS.
"""

from typing import Any, Optional
from langchain.tools import BaseTool
from pydantic import Field
import logging
import time
import os
import platform
import re
import shutil
import subprocess
from datetime import datetime
from distr.core.agent.tools.base import get_platform_modifier_key
from distr.core.agent.libs import pyautogui

logger = logging.getLogger(__name__)

EXPORT_CHUNK_MAX_ATTEMPTS = 3
EXPORT_RETRY_DELAYS_SEC = (2.0, 5.0)


def split_export_text(text: str, max_chars: int = 800) -> list[str]:
    """Split long narration into provider-safe chunks at natural boundaries."""
    value = str(text or "").strip()
    if not value:
        return []
    sentences = re.split(r"(?<=[.!?])\s+|\n+", value)
    chunks: list[str] = []
    current = ""
    for sentence in sentences:
        sentence = sentence.strip()
        while len(sentence) > max_chars:
            split_at = sentence.rfind(" ", 0, max_chars + 1)
            if split_at < max_chars // 2:
                split_at = max_chars
            piece, sentence = sentence[:split_at].strip(), sentence[split_at:].strip()
            if current:
                chunks.append(current)
                current = ""
            if piece:
                chunks.append(piece)
        candidate = f"{current} {sentence}".strip() if current else sentence
        if current and len(candidate) > max_chars:
            chunks.append(current)
            current = sentence
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks


def generate_export_chunk(
    text: str,
    *,
    provider: Optional[str],
    voice: Optional[str],
    max_attempts: int = EXPORT_CHUNK_MAX_ATTEMPTS,
) -> str:
    """Generate one resumable export chunk, retrying transient provider failures."""
    from distr.core.audio.tts_handler import generate_tts_audio

    last_error: Optional[Exception] = None
    for attempt in range(1, max_attempts + 1):
        try:
            generated_wav = generate_tts_audio(
                text,
                provider=provider,
                voice=voice,
                speed=1.0,
            )
            if generated_wav and os.path.exists(generated_wav):
                return generated_wav
            raise RuntimeError("TTS provider did not produce an audio file")
        except Exception as exc:
            last_error = exc
            if attempt >= max_attempts:
                break
            delay = EXPORT_RETRY_DELAYS_SEC[min(attempt - 1, len(EXPORT_RETRY_DELAYS_SEC) - 1)]
            logger.warning(
                "Save audio: Chunk attempt %d/%d failed (%s); retrying in %.1fs",
                attempt,
                max_attempts,
                exc,
                delay,
            )
            time.sleep(delay)
    raise RuntimeError(
        f"TTS provider failed after {max_attempts} attempts: {last_error}"
    ) from last_error


def get_clipboard_content():
    """Get content from clipboard using platform-specific methods."""
    try:
        system = platform.system()
        
        if system == "Darwin":  # macOS
            result = subprocess.run(
                ['pbpaste'],
                capture_output=True,
                text=True,
                timeout=1
            )
            return result.stdout if result.returncode == 0 else None
        elif system == "Windows":
            result = subprocess.run(
                ['powershell', '-command', 'Get-Clipboard'],
                capture_output=True,
                text=True,
                timeout=1
            )
            return result.stdout.strip() if result.returncode == 0 else None
        else:  # Linux
            try:
                # Try xclip first
                result = subprocess.run(
                    ['xclip', '-selection', 'clipboard', '-o'],
                    capture_output=True,
                    text=True,
                    timeout=1
                )
                if result.returncode == 0:
                    return result.stdout
            except Exception:
                pass
            try:
                # Fallback to xsel
                result = subprocess.run(
                    ['xsel', '--clipboard', '--output'],
                    capture_output=True,
                    text=True,
                    timeout=1
                )
                return result.stdout if result.returncode == 0 else None
            except Exception:
                pass
            return None
    except Exception as e:
        logger.error(f"Error getting clipboard content: {e}", exc_info=True)
        return None


def get_output_path(destination: str) -> str:
    """Resolve the supported user-facing output folder names."""
    folder = str(destination or "downloads").strip().lower()
    if folder in {"download", "downloads"}:
        return os.path.join(os.path.expanduser("~"), "Downloads")
    if folder == "desktop":
        return os.path.join(os.path.expanduser("~"), "Desktop")
    raise ValueError("Choose Downloads or Desktop as the audio destination.")


def _normalize_provider(value: Optional[str]) -> Optional[str]:
    """Normalize any display name or id through the registry-driven provider path.

    Accepts every registered descriptor id (fishaudio, coqui, kokoro, pixazo,
    supertonic, elevenlabs, openai, ...) and display labels such as
    ``Fish Audio (Online)``. Empty input returns None.
    """
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        from distr.core.agent.constants import normalize_voice_provider

        return normalize_voice_provider(raw) or None
    except Exception:
        logger.debug("Save audio: provider normalization failed for %r", raw, exc_info=True)
        return raw.lower()


def _selected_chat_voice(chat_id: Any) -> tuple[Optional[str], Optional[str]]:
    """Return (voice_provider, voice_model) configured on the chat's root row."""
    if chat_id is None:
        return None, None
    try:
        from distr.core.agent.command_handler import _load_root_chat_voice

        provider, voice = _load_root_chat_voice(chat_id)
        return provider, voice
    except Exception:
        logger.debug("Save audio: could not read chat voice for chat %s", chat_id, exc_info=True)
        return None, None


class SaveAudioTool(BaseTool):
    """Tool for rendering text or clipboard content to a speech audio file."""
    
    name: str = "save_audio"
    description: str = """EXECUTE saving speech as an audio file (MP3 or WAV) on Desktop or Downloads.

    Use this whenever the user asks to create/save an audio file, voice note, or spoken version of a message,
    reply, or selection — for example "create an audio file on my desktop that has this in it",
    "save this as audio", or "save clipboard to audio".

    Arguments:
    - content: the exact text to speak. Pass the message/reply content here when the user wants a specific text
      turned into audio. Omit it to use the current clipboard (the tool copies the selection with Cmd+C).
    - text: optional raw user request, used only to infer format (MP3/WAV) and destination (Desktop/Downloads).
    - audio_format / destination / provider / voice: optional explicit overrides.

    The audio is generated with the selected agent's configured TTS provider and voice (falling back to the global
    voice settings), never a generic system voice.

    CALL THE TOOL - never describe it or script it yourself."""
    
    tts_service: Optional[Any] = Field(default=None, exclude=True)
    chat_manager: Optional[Any] = Field(default=None, exclude=True)
    
    def __init__(self, tts_service=None, chat_manager=None, **kwargs):
        super().__init__(**kwargs)
        self._tts_service = tts_service
        self._chat_manager = chat_manager

    def set_tts_service(self, tts_service) -> None:
        """Refresh the runtime TTS dependency after the tool cache is warmed."""
        self._tts_service = tts_service

    def set_chat_manager(self, chat_manager) -> None:
        """Refresh the chat manager after the tool cache is warmed."""
        self._chat_manager = chat_manager

    def _service_voice(self) -> tuple[Optional[str], Optional[str]]:
        """Return provider and voice metadata from the injected TTS service."""
        service = self._tts_service
        if service is None:
            return None, None
        provider = getattr(service, "_provider_id", None)
        if not provider:
            module_name = type(service).__module__.rsplit(".", 1)[-1].lower()
            provider = module_name
        provider = _normalize_provider(provider)
        voice = (
            getattr(service, "voice_id", None)
            or getattr(service, "voice", None)
            or getattr(service, "voice_name", None)
        )
        return provider, voice

    def _current_chat_id(self) -> Optional[Any]:
        manager = self._chat_manager
        if manager is None:
            return None
        try:
            return manager.get_current_chat()
        except Exception:
            return None

    def _active_voice(
        self,
        provider: Optional[str] = None,
        voice: Optional[str] = None,
    ) -> tuple[Optional[str], Optional[str]]:
        """Resolve the provider/voice for the selected agent, then live service, then settings.

        Explicit arguments win. Otherwise the selected agent's chat root voice config is used,
        normalised through the registry so every provider (including Fish Audio) resolves.
        """
        explicit_provider = _normalize_provider(provider)
        explicit_voice = str(voice or "").strip() or None

        chat_provider, chat_voice = _selected_chat_voice(self._current_chat_id())
        chat_provider = _normalize_provider(chat_provider)
        chat_voice = str(chat_voice or "").strip() or None

        service_provider, service_voice = self._service_voice()
        service_voice = str(service_voice or "").strip() or None

        resolved_provider = explicit_provider or chat_provider or service_provider
        resolved_voice = explicit_voice or chat_voice or service_voice
        return resolved_provider, resolved_voice
    
    def _run(
        self,
        text: str = "",
        audio_format: str = "mp3",
        destination: str = "downloads",
        content: str = "",
        provider: str = "",
        voice: str = "",
        **kwargs,
    ) -> str:
        """Execute save audio action."""
        try:
            text_lower = text.lower() if text else ""
            explicit_content = str(content or "").strip()

            # Check if user said "save clipboard to audio" - if so, skip copying step
            use_clipboard_directly = "clipboard" in text_lower and "save" in text_lower
            
            # Step 1: Press Cmd+C to copy (unless an explicit content payload or clipboard-only request)
            if not use_clipboard_directly and not explicit_content:
                from distr.core.agent.tools.input.ui_sync import (
                    get_pasteboard_change_count,
                    wait_for_pasteboard_change,
                )

                prev_count = get_pasteboard_change_count()
                prev_text = get_clipboard_content() if prev_count is None else None
                cmd_key = get_platform_modifier_key()
                logger.info(f"Save audio: Pressing {cmd_key}+C to copy selection")
                pyautogui.keyDown(cmd_key)
                pyautogui.press('c')
                pyautogui.keyUp(cmd_key)
                wait_for_pasteboard_change(
                    prev_count,
                    prev_text=prev_text,
                    get_text_fn=get_clipboard_content,
                    timeout_s=0.25,
                )
            else:
                logger.info("Save audio: Using clipboard directly (no copy needed)")
            
            # Step 2: Resolve the text to speak (explicit content wins over clipboard)
            if explicit_content:
                text_to_save = explicit_content
                logger.info(f"Save audio: Using explicit content ({len(text_to_save)} chars)")
            else:
                clipboard_text = get_clipboard_content()
                if not clipboard_text or not clipboard_text.strip():
                    logger.warning("Save audio: Clipboard is empty")
                    return "Error: Clipboard is empty. Select text or pass the text in the 'content' argument."
                text_to_save = clipboard_text.strip()
                logger.info(f"Save audio: Got clipboard content ({len(text_to_save)} chars)")
            
            # Step 3: Generate audio through the shared provider registry.
            try:
                logger.info(f"Save audio: Generating audio for {len(text_to_save)} characters")
                from distr.core.audio.tts_handler import wav_to_mp3

                provider, voice = self._active_voice(provider=provider, voice=voice)
                chunks = split_export_text(text_to_save)
                generated_wavs = []
                for index, chunk in enumerate(chunks, start=1):
                    logger.info(
                        "Save audio: Generating chunk %d/%d (%d characters)",
                        index,
                        len(chunks),
                        len(chunk),
                    )
                    generated_wav = generate_export_chunk(
                        chunk,
                        provider=provider,
                        voice=voice,
                    )
                    generated_wavs.append(generated_wav)
                
                # Step 4: Save audio in the requested format and folder.
                output_format = str(audio_format or "mp3").strip().lower()
                if "wav" in text_lower:
                    output_format = "wav"
                if output_format not in {"mp3", "wav"}:
                    return "Error: Audio format must be MP3 or WAV."
                resolved_destination = "desktop" if "desktop" in text_lower else destination
                output_dir = get_output_path(resolved_destination)
                os.makedirs(output_dir, exist_ok=True)
                timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                stem = f"clipboard_speech_{timestamp}"
                output_path = os.path.join(output_dir, f"{stem}.{output_format}")
                source_wav = generated_wavs[0]
                combined_wav = None
                if len(generated_wavs) > 1:
                    from pydub import AudioSegment

                    combined = AudioSegment.empty()
                    pause = AudioSegment.silent(duration=120)
                    for index, wav_path in enumerate(generated_wavs):
                        if index:
                            combined += pause
                        combined += AudioSegment.from_wav(wav_path)
                    combined_wav = os.path.join(output_dir, f".{stem}.wav")
                    combined.export(combined_wav, format="wav")
                    source_wav = combined_wav
                if output_format == "mp3":
                    wav_to_mp3(source_wav, output_path)
                else:
                    shutil.copyfile(source_wav, output_path)
                if combined_wav:
                    try:
                        os.remove(combined_wav)
                    except OSError:
                        logger.debug("Could not remove combined temporary WAV: %s", combined_wav)

                logger.info("Save audio: Saved audio file to %s", output_path)
                return f"Successfully saved audio to {output_path}"
                
            except Exception as e:
                logger.error(f"Error generating audio: {e}", exc_info=True)
                return f"Error generating audio: {str(e)}"
            
        except Exception as e:
            logger.error(f"Error in SaveAudioTool: {e}", exc_info=True)
            return f"Error executing save audio: {str(e)}"
    
    async def _arun(
        self,
        text: str = "",
        audio_format: str = "mp3",
        destination: str = "downloads",
        content: str = "",
        provider: str = "",
        voice: str = "",
        **kwargs,
    ) -> str:
        # Filter out any unexpected arguments
        return self._run(
            text=text,
            audio_format=audio_format,
            destination=destination,
            content=content,
            provider=provider,
            voice=voice,
        )
