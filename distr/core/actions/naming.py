"""Shared action naming, slugification, and trigger-word helpers."""

from __future__ import annotations

import json
import re
from typing import Optional

_NUM_TO_WORD = {
    1: "one", 2: "two", 3: "three", 4: "four", 5: "five",
    6: "six", 7: "seven", 8: "eight", 9: "nine", 10: "ten",
    11: "eleven", 12: "twelve", 13: "thirteen", 14: "fourteen",
    15: "fifteen", 16: "sixteen", 17: "seventeen", 18: "eighteen",
    19: "nineteen", 20: "twenty",
}
_WORD_TO_NUM = {v: k for k, v in _NUM_TO_WORD.items()}

_INLINE_TITLE_PATTERNS = (
    # "start recording an action called open slack" / "record action named 'deploy'"
    re.compile(
        r"\b(?:start|begin)?\s*record(?:ing)?\s+(?:an?\s+|new\s+)?(?:action\s+)?(?:called|named)\s+['\"]?([^'\"\n.!?]+?)['\"]?\s*$",
        re.IGNORECASE,
    ),
    # "start recording action 'open slack'" / "record action open slack"
    re.compile(
        r"\b(?:start|begin)\s+recording\s+(?:an?\s+|new\s+)?action\s+['\"]?([^'\"\n.!?]+?)['\"]?\s*$",
        re.IGNORECASE,
    ),
    re.compile(
        r"\brecord\s+(?:an?\s+|new\s+)?action\s+['\"]?([^'\"\n.!?]+?)['\"]?\s*$",
        re.IGNORECASE,
    ),
)

_GENERIC_NON_TITLES = frozenset({
    "now", "please", "for me", "my screen", "my desktop", "screen", "desktop",
    "this", "that", "it", "action", "an action", "a new action", "new action",
})


def slugify(text: str) -> str:
    """Convert text to a URL/filename-safe slug."""
    text = (text or "").lower().strip()
    text = re.sub(r"[^\w\s-]", "", text)
    text = re.sub(r"[-\s]+", "-", text)
    return text.strip("-")[:80] or "recording"


def number_to_word(n: int) -> str:
    """Convert number to English word for 1-20."""
    return _NUM_TO_WORD.get(n, str(n))


def word_to_number(w: str) -> Optional[int]:
    """Convert English number word (1-20) to int."""
    if not w:
        return None
    return _WORD_TO_NUM.get(w.strip().lower())


def get_next_title(last_title: Optional[str]) -> Optional[str]:
    """Generate the next sequential title based on a previous title."""
    if not last_title:
        return None

    lower_title = last_title.lower().strip()
    num = word_to_number(lower_title)
    if num is not None:
        if num < 20:
            return number_to_word(num + 1)
        return str(num + 1)

    match = re.search(r"(\d+)$", last_title)
    if match:
        number = int(match.group(1))
        prefix = last_title[:match.start()]
        return f"{prefix}{number + 1}"

    return None


def generate_trigger_words(title: Optional[str]) -> str:
    """Generate relevant JSON-encoded trigger words based on the action title."""
    if not title:
        return "[]"

    triggers: list[str] = []
    lower_title = title.lower().strip()

    num = word_to_number(lower_title)
    if num is not None:
        triggers.append(str(num))

    if lower_title.isdigit():
        try:
            val = int(lower_title)
            word = number_to_word(val)
            if word != lower_title:
                triggers.append(word)
        except (ValueError, KeyError):
            pass

    match_digit = re.search(r"(\d+)$", title)
    if match_digit:
        val = int(match_digit.group(1))
        word = number_to_word(val)
        prefix = title[:match_digit.start()]
        triggers.append(f"{prefix}{word}")
        triggers.append(str(val))

    for n in range(1, 21):
        word = number_to_word(n)
        if lower_title.endswith(f" {word}"):
            prefix = title[:-len(word)]
            triggers.append(f"{prefix}{n}")
            triggers.append(str(n))
            break

    return json.dumps(list(dict.fromkeys(triggers)))


def extract_recording_title(text: Optional[str]) -> Optional[str]:
    """Extract an optional inline action title from a start-recording utterance."""
    cleaned = " ".join(str(text or "").split()).strip()
    if not cleaned:
        return None
    for pattern in _INLINE_TITLE_PATTERNS:
        m = pattern.search(cleaned)
        if m:
            candidate = m.group(1).strip(" '\".,!?;:")
            if candidate and candidate.lower() not in _GENERIC_NON_TITLES:
                return candidate
    return None
