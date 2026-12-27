"""Robust sentence extraction for streaming TTS buffers."""

from __future__ import annotations

import re


_PLACEHOLDER = "\x00DOT\x00"
_DECIMAL_RE = re.compile(r"(\d)\.(\d)")
_ABBREV_RE = re.compile(
    r"\b(?:"
    r"Mr|Mrs|Ms|Dr|Prof|Sr|Sra|Dra|Jr|St|No|Vol|Ch|Fig|Sec|Art|Ref|"
    r"M|Mme|Mlle|"
    r"Ave|Blvd|Dept|Est|Ltd|Inc|Corp|Co|"
    r"vs|etc|cf|approx|ibid|"
    r"e\.g|i\.e|p\.ej|op\.cit|"
    r"Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Oct|Nov|Dec"
    r")\.",
    re.IGNORECASE,
)
# Hostnames / domain-like project folder names ("example.com", "site.co.today").
# Protect every internal dot so sentence splitting cannot treat them as stops and
# drop the leading labels (heard as only ".co.za"). Require 2+ dots or a common
# lowercase TLD so "immediately.Gamma" stays a real sentence boundary.
_DOMAIN_LIKE_COMMON_TLDS = (
    "com|net|org|io|ai|dev|app|co|za|uk|us|info|biz|today|xyz|me|tv|cc|cloud|tech"
)
_DOMAIN_LIKE_RE = re.compile(
    rf"\b(?:[A-Za-z0-9](?:[A-Za-z0-9-]{{0,61}}[A-Za-z0-9])?\.){{2,}}[a-z]{{2,24}}\b"
    rf"|\b[A-Za-z0-9](?:[A-Za-z0-9-]{{0,61}}[A-Za-z0-9])?\.(?:{_DOMAIN_LIKE_COMMON_TLDS})\b"
)
_WORD_RE = re.compile(r"\b[\w']+\b")
_CJK_UNIT_RE = re.compile(r"[\u3040-\u30FF\u4E00-\u9FFF]")
# The lookahead requires a word character before the stop without the old
# ambiguous "[^.!?]*\w[^.!?]*", which backtracked catastrophically on long text
# with no full stop (200 words took 5.6 s; a 1,500-char reply froze the voice).
# Support ASCII (.!?), Arabic (؟), and CJK (。！？) sentence terminators.
# CJK sentences do not require trailing spaces before the next character.
_SENTENCE_BOUNDARY_RE = re.compile(
    r"((?=[^.!?؟。！？]*\w)[^.!?؟。！？]*(?:[.!?؟]+(?:[\"'”’)\]]|\s*»)*|[。！？]+[」』】）”\"']*))"
    r"(\s+|$|(?=[A-Z0-9])|(?<=。)|(?<=！)|(?<=？)|(?<=」)|(?<=』))"
)
_HAS_STOP_RE = re.compile(r"[.!?؟。！？]")
_CLAUSE_BOUNDARY_RE = re.compile(r"(?:[,;:]\s+|\s+-\s+)")


def spoken_word_count(text: str) -> int:
    """Count spoken words for deciding whether a TTS chunk has enough weight.

    Unspaced CJK scripts (Chinese/Japanese) do not separate words with whitespace,
    so each Han/Kana character is counted as a spoken unit alongside Latin/Arabic words.
    """
    raw = text or ""
    cjk_chars = len(_CJK_UNIT_RE.findall(raw))
    non_cjk = _CJK_UNIT_RE.sub(" ", raw) if cjk_chars else raw
    return len(_WORD_RE.findall(non_cjk)) + cjk_chars


def tts_chunk_has_enough_weight(
    sentences: list[str],
    *,
    min_words: int = 80,
    min_chars: int = 360,
    max_sentences: int = 3,
) -> bool:
    """Return True when a sentence group is substantial enough to synthesize.

    For live playback, short sentence-by-sentence synthesis sounds chopped up.
    Prefer at least three complete sentences, while still allowing very long
    text to flush before it becomes an oversized provider request.
    """
    if not sentences:
        return False
    text = " ".join(s.strip() for s in sentences if s.strip())
    if not text:
        return False
    return (
        spoken_word_count(text) >= min_words
        or len(text) >= min_chars
        or len(sentences) >= max_sentences
    )


def extract_complete_sentences(text: str) -> tuple[list[str], str]:
    """Extract complete sentences from a streaming text buffer.

    The live TTS providers receive arbitrary deltas, so sentence boundaries can
    arrive around decimals, abbreviations, domain-like names, markdown cleanup,
    or punctuation with no following whitespace. This splitter protects common
    non-boundary dots and keeps any text before a mid-buffer match so leading
    labels of hostnames are never dropped.
    """
    if not text:
        return [], ""

    protected = text
    while True:
        replaced = _DECIMAL_RE.sub(
            lambda match: match.group(1) + _PLACEHOLDER + match.group(2),
            protected,
        )
        if replaced == protected:
            break
        protected = replaced

    # Protect hostnames before abbreviations: otherwise \bCo. inside
    # "example.com" is treated as the company abbreviation and only the
    # trailing ".co.za" fragment survives as a spoken sentence.
    protected = _DOMAIN_LIKE_RE.sub(
        lambda match: match.group(0).replace(".", _PLACEHOLDER),
        protected,
    )

    protected = _ABBREV_RE.sub(
        lambda match: match.group(0).replace(".", _PLACEHOLDER),
        protected,
    )

    sentences_raw: list[str] = []
    pos = 0
    while pos < len(protected):
        if not _HAS_STOP_RE.search(protected, pos):
            break  # no stop left: the rest is the unfinished tail
        match = _SENTENCE_BOUNDARY_RE.search(protected[pos:])
        if not match:
            break
        # search() can match after the current cursor (false boundary dots). Keep
        # the skipped prefix so "Project example.com started." is not reduced
        # to "co.za started."
        absolute_end = pos + match.end()
        sentence = (protected[pos:pos + match.start()] + match.group(1)).strip()
        if absolute_end >= len(protected) and re.search(
            rf"\b[vV]?\d+(?:{re.escape(_PLACEHOLDER)}\d+)*\.$",
            sentence,
        ):
            break
        if len(sentence.replace(_PLACEHOLDER, "")) >= 2:
            sentences_raw.append(sentence)
        pos = absolute_end

    remaining = protected[pos:]

    def restore(value: str) -> str:
        return value.replace(_PLACEHOLDER, ".")

    return [restore(sentence) for sentence in sentences_raw], restore(remaining)


def extract_first_clause(
    text: str,
    *,
    min_words: int = 5,
    max_words: int = 14,
) -> tuple[str | None, str]:
    """Flush the opening clause of a reply early to cut time-to-first-audio.

    Only intended for the first spoken chunk of a conversational turn when no
    complete sentence has arrived yet. Never splits inside an unclosed angle-
    bracket prosody tag (``<...>``).
    """
    if not text or not text.strip():
        return None, text or ""

    # If a tag is mid-stream at the tail (e.g. "<pau"), wait for it to close.
    last_open = text.rfind("<")
    if last_open != -1 and text.find(">", last_open) == -1:
        return None, text

    # Prefer a real clause boundary once we have enough words to sound natural.
    for match in _CLAUSE_BOUNDARY_RE.finditer(text):
        candidate = text[: match.end()].strip()
        if spoken_word_count(candidate) >= min_words:
            # Avoid splitting inside an open prosody tag.
            if candidate.count("<") != candidate.count(">"):
                continue
            return candidate, text[match.end() :]

    # If the opening sentence is very long without punctuation, flush at max_words.
    words = list(re.finditer(r"\S+", text))
    if len(words) > max_words:
        split_at = words[max_words - 1].end()
        candidate = text[:split_at].strip()
        if candidate.count("<") == candidate.count(">"):
            return candidate, text[split_at:].lstrip()

    return None, text


SPOKEN_ANNOUNCE_MAX_CHARS = 1500


def cap_spoken_text(text: str, max_chars: int = SPOKEN_ANNOUNCE_MAX_CHARS) -> str:
    """Limit spoken text to ``max_chars`` without ever stopping mid-sentence.

    Whole sentences are kept while they fit. A single sentence longer than the
    limit is cut at the last word boundary and closed with a full stop, so the
    voice never ends on half a word.
    """
    clean = (text or "").strip()
    if len(clean) <= max_chars:
        return clean
    sentences, trailing = extract_complete_sentences(clean)
    if trailing.strip():
        sentences = list(sentences) + [trailing.strip()]
    kept: list[str] = []
    used = 0
    for sentence in sentences:
        extra = len(sentence) + (1 if kept else 0)
        if used + extra > max_chars:
            break
        kept.append(sentence)
        used += extra
    if kept:
        return " ".join(kept)
    head = clean[: max(1, max_chars - 1)]  # leave room for the closing full stop
    cut = head.rfind(" ")
    if cut > 0:
        head = head[:cut]
    head = head.rstrip(" ,;:-\u2014")
    return head if head.endswith((".", "!", "?", "\u2026")) else head + "."


def is_redundant_sentence(
    normalized_sentence: str,
    processed_sentences: set[str],
    *,
    min_subset_chars: int = 20,
) -> bool:
    """Return True only for deterministic duplicate/redundant sentence cases.

    Streaming providers can resend the same sentence or emit a shorter partial
    sentence followed by a longer final version. The old word-overlap heuristic
    skipped legitimate sentences that merely shared wording, which made live TTS
    sound like it had dropped whole sentences. Keep this exact/subset-only.
    """
    if normalized_sentence in processed_sentences:
        return True
    if len(normalized_sentence) <= min_subset_chars:
        return False
    for processed in processed_sentences:
        if len(processed) > min_subset_chars and normalized_sentence in processed:
            return True
    return False
