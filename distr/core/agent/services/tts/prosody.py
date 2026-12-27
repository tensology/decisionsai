"""Unified prosody parser and provider translator for DecisionsAI TTS.

Lets the LLM emit lightweight, provider-agnostic expressive directives
(e.g. ``<warm>``, ``<whisper>``, ``<excited>``, ``<sigh>``, ``<laugh>``,
``<pause=150ms>``, ``<emphasis>word</emphasis>``) and maps them cleanly to:
  - ElevenLabs v3 native dialogue tags (``[whispers]``, ``[laughs]``, etc.)
  - Fish Audio S1/S2 native cues (``(whispering)``, ``(laughing)``, etc.)
  - Kokoro ONNX 256-dim style-vector blending + clause speed + PCM pauses
  - Clean stripped text for unsupported providers and chat transcripts
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
import re
from typing import Iterable

logger = logging.getLogger(__name__)


SUPPORTED_MOODS = ("neutral", "warm", "excited", "whisper", "serious", "curious")
SUPPORTED_EVENTS = ("sigh", "laugh", "chuckle")

# Strict allowlist so arbitrary XML/HTML/SSML tags are never preserved.
PROSODY_TAG_RE = re.compile(
    r"<(?:"
    r"mood=(?P<mood_attr>neutral|warm|excited|whisper|serious|curious)"
    r"|(?P<mood_short>neutral|warm|excited|whisper|serious|curious)"
    r"|/(?:mood|warm|excited|whisper|serious|curious)"
    r"|(?P<event>sigh|laugh|chuckle)"
    r"|pause=(?P<pause_ms>\d{2,4})ms"
    r"|(?P<emph_open>emphasis)"
    r"|(?P<emph_close>/emphasis)"
    r")>",
    re.IGNORECASE,
)

_MIN_PAUSE_MS = 50
_MAX_PAUSE_MS = 600


@dataclass(frozen=True)
class ProsodySegment:
    """One speakable span with resolved mood, emphasis, event, and pause hints."""

    text: str
    mood: str = "neutral"
    emphasis: bool = False
    event: str | None = None
    pause_before_ms: int = 0
    pause_after_ms: int = 0


@dataclass(frozen=True)
class KokoroSegment:
    """Provider-ready synthesis plan for one Kokoro ONNX chunk."""

    text: str
    blend_voice: str | None = None
    blend_weight: float = 0.0
    speed: float = 1.0
    pause_before_ms: int = 0
    pause_after_ms: int = 0


def has_prosody_tags(text: str) -> bool:
    """Return True if ``text`` contains any allowlisted universal prosody tag."""
    return bool(text and PROSODY_TAG_RE.search(text))


def strip_prosody_tags(text: str) -> str:
    """Remove all universal prosody tags cleanly for chat UI or plain TTS."""
    if not text:
        return ""
    cleaned = PROSODY_TAG_RE.sub("", text)
    return re.sub(r"[ \t]{2,}", " ", cleaned).strip()


def shield_prosody_tags(text: str) -> tuple[str, dict[str, str]]:
    """Temporarily replace allowlisted prosody tags with inert placeholders."""
    if not text or "<" not in text:
        return text, {}
    placeholders: dict[str, str] = {}

    def _replace(match: re.Match[str]) -> str:
        key = f"PROSODYTAG{len(placeholders)}END"
        placeholders[key] = match.group(0)
        return key

    return PROSODY_TAG_RE.sub(_replace, text), placeholders


def restore_prosody_tags(text: str, placeholders: dict[str, str]) -> str:
    """Restore shielded prosody tags after general text sanitization."""
    if not text or not placeholders:
        return text
    out = text
    for key, tag in placeholders.items():
        out = out.replace(key, tag)
    return out


def parse_prosody_segments(text: str) -> list[ProsodySegment]:
    """Parse text containing universal prosody tags into ordered segments."""
    if not text:
        return []

    segments: list[ProsodySegment] = []
    mood = "neutral"
    emphasis = False
    pending_pause_ms = 0
    cursor = 0

    def _emit_text(raw: str) -> None:
        nonlocal pending_pause_ms
        cleaned = re.sub(r"[ \t]{2,}", " ", raw).strip()
        if not cleaned:
            return
        segments.append(
            ProsodySegment(
                text=cleaned,
                mood=mood,
                emphasis=emphasis,
                pause_before_ms=pending_pause_ms,
            )
        )
        pending_pause_ms = 0

    for match in PROSODY_TAG_RE.finditer(text):
        if match.start() > cursor:
            _emit_text(text[cursor:match.start()])

        token = match.group(0).lower()
        mood_attr = match.group("mood_attr")
        mood_short = match.group("mood_short")
        event = match.group("event")
        pause_ms = match.group("pause_ms")
        emph_open = match.group("emph_open")
        emph_close = match.group("emph_close")

        if mood_attr:
            mood = mood_attr.lower()
        elif mood_short:
            mood = mood_short.lower()
        elif token.startswith("</") and not emph_close:
            mood = "neutral"
        elif emph_open:
            emphasis = True
        elif emph_close:
            emphasis = False
        elif pause_ms:
            clamped = max(_MIN_PAUSE_MS, min(_MAX_PAUSE_MS, int(pause_ms)))
            if segments and pending_pause_ms == 0:
                last = segments[-1]
                segments[-1] = ProsodySegment(
                    text=last.text,
                    mood=last.mood,
                    emphasis=last.emphasis,
                    event=last.event,
                    pause_before_ms=last.pause_before_ms,
                    pause_after_ms=max(last.pause_after_ms, clamped),
                )
            else:
                pending_pause_ms = max(pending_pause_ms, clamped)
        elif event:
            segments.append(
                ProsodySegment(
                    text="",
                    mood=mood,
                    emphasis=emphasis,
                    event=event.lower(),
                    pause_before_ms=pending_pause_ms,
                )
            )
            pending_pause_ms = 0

        cursor = match.end()

    if cursor < len(text):
        _emit_text(text[cursor:])

    return segments


_ELEVENLABS_MOOD_TAGS = {
    "whisper": "[whispers]",
    "excited": "[excited]",
    "curious": "[curious]",
    "warm": "[warmly]",
    "serious": "[seriously]",
}
_ELEVENLABS_EVENT_TAGS = {
    "sigh": "[sighs]",
    "laugh": "[laughs]",
    "chuckle": "[chuckles]",
}


def render_for_elevenlabs(
    text: str,
    *,
    supports_dialogue_tags: bool,
) -> str:
    """Translate universal prosody tags to ElevenLabs v3 cues or clean text."""
    if not text:
        return ""
    if not has_prosody_tags(text):
        return text
    segments = parse_prosody_segments(text)
    if not supports_dialogue_tags:
        return " ".join(seg.text for seg in segments if seg.text).strip()

    parts: list[str] = []
    last_mood = "neutral"
    for seg in segments:
        if seg.event and seg.event in _ELEVENLABS_EVENT_TAGS:
            parts.append(_ELEVENLABS_EVENT_TAGS[seg.event])
            continue
        if not seg.text:
            continue
        prefix = ""
        if seg.mood != last_mood and seg.mood in _ELEVENLABS_MOOD_TAGS:
            prefix = _ELEVENLABS_MOOD_TAGS[seg.mood] + " "
        last_mood = seg.mood
        piece = f"{prefix}{seg.text}".strip()
        if seg.pause_after_ms >= 150 and not piece.endswith((".", "!", "?", "...")):
            piece += "..."
        parts.append(piece)
    rendered = " ".join(parts).strip()
    logger.info("TTS prosody translated: provider=elevenlabs_v3 output=%r", rendered[:120])
    return rendered


_FISHAUDIO_MOOD_TAGS = {
    "whisper": "(whispering)",
    "excited": "(excited)",
    "curious": "(curious)",
    "warm": "(soft tone)",
    "serious": "(serious)",
}
_FISHAUDIO_EVENT_TAGS = {
    "sigh": "(sighing)",
    "laugh": "(laughing)",
    "chuckle": "(chuckling)",
}


def render_for_fishaudio(text: str) -> str:
    """Translate universal prosody tags to Fish Audio S1/S2 inline markers."""
    if not text:
        return ""
    if not has_prosody_tags(text):
        return text
    segments = parse_prosody_segments(text)
    parts: list[str] = []
    last_mood = "neutral"
    for seg in segments:
        if seg.event and seg.event in _FISHAUDIO_EVENT_TAGS:
            parts.append(_FISHAUDIO_EVENT_TAGS[seg.event])
            continue
        if not seg.text:
            continue
        prefix = ""
        if seg.mood != last_mood and seg.mood in _FISHAUDIO_MOOD_TAGS:
            prefix = _FISHAUDIO_MOOD_TAGS[seg.mood] + " "
        last_mood = seg.mood
        piece = f"{prefix}{seg.text}".strip()
        if seg.pause_after_ms >= 150 and not piece.endswith((".", "!", "?", "...")):
            piece += "..."
        parts.append(piece)
    rendered = " ".join(parts).strip()
    logger.info("TTS prosody translated: provider=fishaudio output=%r", rendered[:120])
    return rendered


# Subtle (~20%) Kokoro secondary-voice blend palette by gender prefix.
_KOKORO_BLEND_PALETTE: dict[str, dict[str, tuple[str, float]]] = {
    "af": {
        "warm": ("af_bella", 0.18),
        "excited": ("af_sky", 0.22),
        "whisper": ("af_nicole", 0.24),
        "serious": ("af_sarah", 0.18),
        "curious": ("af_aoede", 0.18),
    },
    "bf": {
        "warm": ("bf_emma", 0.18),
        "excited": ("bf_alice", 0.20),
        "whisper": ("bf_lily", 0.22),
        "serious": ("bf_isabella", 0.18),
        "curious": ("bf_alice", 0.18),
    },
    "am": {
        "warm": ("am_michael", 0.18),
        "excited": ("am_puck", 0.22),
        "whisper": ("am_fenrir", 0.20),
        "serious": ("am_adam", 0.20),
        "curious": ("am_echo", 0.18),
    },
    "bm": {
        "warm": ("bm_george", 0.18),
        "excited": ("bm_fable", 0.22),
        "whisper": ("bm_daniel", 0.20),
        "serious": ("bm_lewis", 0.20),
        "curious": ("bm_fable", 0.18),
    },
}

_KOKORO_SPEED_MULTIPLIERS: dict[str, float] = {
    "neutral": 1.0,
    "warm": 0.98,
    "excited": 1.06,
    "whisper": 0.93,
    "serious": 0.94,
    "curious": 1.03,
}


def _select_kokoro_blend(base_voice: str, mood: str) -> tuple[str | None, float]:
    if not base_voice or mood == "neutral":
        return None, 0.0
    prefix = base_voice[:2].lower()
    palette = _KOKORO_BLEND_PALETTE.get(prefix)
    if not palette:
        return None, 0.0
    choice = palette.get(mood)
    if not choice or choice[0] == base_voice:
        return None, 0.0
    return choice


def render_for_kokoro(
    text: str,
    *,
    base_voice: str,
    base_speed: float = 1.0,
) -> list[KokoroSegment]:
    """Translate universal prosody tags into Kokoro style-blend + speed segments."""
    if not text or not text.strip():
        return []
    if not has_prosody_tags(text):
        return [
            KokoroSegment(
                text=text.strip(),
                speed=max(0.5, min(2.0, float(base_speed))),
            )
        ]

    segments = parse_prosody_segments(text)
    out: list[KokoroSegment] = []
    pending_pause = 0
    for seg in segments:
        if seg.event:
            # Kokoro has no native laugh/sigh tokens; translate into a short natural breath pause.
            pending_pause = max(pending_pause, 120)
            continue
        if not seg.text:
            continue
        blend_voice, blend_weight = _select_kokoro_blend(base_voice, seg.mood)
        mult = _KOKORO_SPEED_MULTIPLIERS.get(seg.mood, 1.0)
        if seg.emphasis:
            mult *= 0.94
        speed = max(0.5, min(2.0, round(float(base_speed) * mult, 3)))
        out.append(
            KokoroSegment(
                text=seg.text,
                blend_voice=blend_voice,
                blend_weight=blend_weight,
                speed=speed,
                pause_before_ms=max(seg.pause_before_ms, pending_pause),
                pause_after_ms=seg.pause_after_ms,
            )
        )
        pending_pause = 0
    if out:
        logger.info(
            "TTS prosody translated: provider=kokoro segments=%d blends=%s",
            len(out),
            [(s.blend_voice, s.blend_weight, s.speed, s.pause_after_ms) for s in out[:4]],
        )
    return out


def join_kokoro_segments_text(segments: Iterable[KokoroSegment]) -> str:
    """Return plain combined text from Kokoro segments for logging/tracking."""
    return " ".join(seg.text for seg in segments if seg.text).strip()
