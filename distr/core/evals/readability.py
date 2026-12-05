"""TTS and Telegram human-readability grader for DecisionsAI replies."""

from __future__ import annotations

import re
from dataclasses import dataclass, field


_INTERNAL_TELEMETRY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("execution_id_leak", re.compile(r"\b(?:Execution|Run)\s+#\d+\b", re.I)),
    ("incomplete_banner_leak", re.compile(r"\bINCOMPLETE\s*\((?:failed|stale|interrupted|cancelled|timeout|crashed|round_limit|wedged_tool)\)", re.I)),
    ("checkpoint_leak", re.compile(r"\bCheckpoint step:\s*", re.I)),
    ("elapsed_seconds_leak", re.compile(r"\bElapsed seconds:\s*\d", re.I)),
    ("last_tool_leak", re.compile(r"\bLast (?:tool|file|test):\s*", re.I)),
    ("python_dict_leak", re.compile(r"\{['\"](?:name|arguments|path|status|error)['\"]\s*:")),
    ("traceback_leak", re.compile(r"Traceback \(most recent call last\)|^\s*File \"[^\"]+\", line \d+", re.M)),
    ("local_path_leak", re.compile(r"(?:/Users/[A-Za-z0-9._-]+/|/var/www/|/opt/venvs/|C:\\Users\\)")),
    ("raw_http_json_leak", re.compile(r'\{\s*"detail"\s*:\s*"(?:Unauthorized|Not Found|Internal Server Error)"\s*\}')),
)

_TTS_MARKDOWN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("markdown_code_fence", re.compile(r"```")),
    ("markdown_heading", re.compile(r"(?m)^\s{0,3}#{1,6}\s+\S")),
    ("markdown_bold", re.compile(r"\*\*[^*\n]{2,}\*\*")),
    ("markdown_inline_code", re.compile(r"`[^`\n]+`")),
    ("unicode_em_dash", re.compile(r"[\u2014\u2013]")),
)

_ROBOTIC_MEDIA_MISFIRE = re.compile(r"handled the media control", re.I)
_RELOAD_PROMPT = re.compile(r"\b(?:reload|refresh)\b", re.I)


def detect_repetition_loop(text: str, *, min_words: int = 4, min_repeats: int = 4) -> str | None:
    """Detect STT/LLM hallucination loops like the same 4+ word phrase repeated 4+ times."""
    words = re.findall(r"[a-z0-9']+", (text or "").lower())
    if len(words) < min_words * min_repeats:
        return None
    for span in range(min_words, min(12, len(words) // min_repeats) + 1):
        counts: dict[tuple[str, ...], int] = {}
        for i in range(len(words) - span + 1):
            gram = tuple(words[i : i + span])
            counts[gram] = counts.get(gram, 0) + 1
            if counts[gram] >= min_repeats:
                return " ".join(gram)
    return None


@dataclass(frozen=True)
class ReadabilityReport:
    passed: bool
    score: int
    surface: str
    violations: list[str] = field(default_factory=list)


def grade_response(
    text: str,
    *,
    surface: str = "tts",
    user_prompt: str = "",
    allow_empty: bool = False,
) -> ReadabilityReport:
    """Grade whether a reply is genuinely human-readable for TTS, Telegram, or chat."""
    body = str(text or "").strip()
    target = str(surface or "tts").strip().lower()
    violations: list[str] = []

    if not body:
        if not allow_empty:
            violations.append("empty_response")
        return ReadabilityReport(passed=allow_empty, score=100 if allow_empty else 0, surface=target, violations=violations)

    for code, pattern in _INTERNAL_TELEMETRY_PATTERNS:
        if pattern.search(body):
            violations.append(code)

    if target in {"tts", "voice", "telegram"}:
        for code, pattern in _TTS_MARKDOWN_PATTERNS:
            if code == "unicode_em_dash" and target == "telegram":
                continue
            if pattern.search(body):
                violations.append(code)

    if _ROBOTIC_MEDIA_MISFIRE.search(body) and _RELOAD_PROMPT.search(user_prompt or ""):
        violations.append("robotic_media_control_reply_for_reload")

    repeated = detect_repetition_loop(body)
    if repeated:
        violations.append(f"repetition_loop:{repeated}")

    if target == "tts" and len(body) > 900:
        violations.append("tts_too_verbose")

    deduction = min(100, len(violations) * 25)
    return ReadabilityReport(
        passed=len(violations) == 0,
        score=max(0, 100 - deduction),
        surface=target,
        violations=violations,
    )
