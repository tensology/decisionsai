"""Zero-leak voice guard for owner-facing and client-facing messages.

Stdlib-only sanitization, leak detection, sentence-boundary bounding, and
voice formatting so internal orchestration tokens, robotic boilerplate,
Unicode em/en dashes, and developer-plural phrasing never leak to humans.
"""

from __future__ import annotations

import re

from distr.core.comms.events import CommsEvent

# Patterns that must never appear in outbound user-facing messages.
_ROBOTIC_LEAK_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bThread\s*#\d+\b", re.I),
    re.compile(r"\bcandidate_id=\d+\b", re.I),
    re.compile(r"\bRun\s+INCOMPLETE\b", re.I),
    re.compile(r"\bChecks\s+were\s+skipped\b", re.I),
    re.compile(r"\bno\s+checks\s+were\s+required\b", re.I),
    re.compile(r"\bactions?\s*·", re.I),
    re.compile(r"\bProject\s+execution\s+session\b", re.I),
    re.compile(r"\bWorkflow\s+completed\s+successfully\b", re.I),
    re.compile(r"\[UNPROVEN\]\s*Ticket\s*#", re.I),
    re.compile(r"\bClassified\s+as\b", re.I),
    re.compile(r"\bFolded\s+adds:", re.I),
    re.compile(r"[\u2014\u2013]"),
)

_LEADING_PERCENT_RE = re.compile(r"^\s*\d{1,3}%\s*done\.?\s*:?\s*", re.I)
_SEVERITY_TAG_RE = re.compile(r"\[(?:LOW|MEDIUM|HIGH|CRITICAL|UNPROVEN)\]\s*", re.I)
_THREAD_ID_RE = re.compile(r"(?:\(\s*)?\bThread\s*#\d+\b(?:\s*\))?\s*[-:|]?\s*", re.I)
_TICKET_ID_RE = re.compile(r"(?:\(\s*)?(?:\[UNPROVEN\]\s*)?\bTicket\s*#\d+\b(?:\s*\))?\s*[-:|]?\s*", re.I)
_CANDIDATE_ID_RE = re.compile(r"(?:\(\s*)?\bcandidate_id=\d+\b(?:\s*\))?\s*[,;:\-|]?\s*", re.I)
_ACTIONS_VERIFIED_RE = re.compile(
    r"(?:\(\s*)?\b\d+\s+actions?\s*·\s*\d+\s+verified\b(?:\s*\))?\.?\s*", re.I
)
_STRAY_ACTIONS_DOT_RE = re.compile(r"\bactions?\s*·\s*", re.I)
_RUN_INCOMPLETE_RE = re.compile(r"\bRun\s+INCOMPLETE(?:\s*\([^)]*\))?\.?\s*:?\s*", re.I)
_CHECKS_SKIPPED_SENTENCE_RE = re.compile(
    r"(?:^|(?<=[.!?]\s))Checks\s+were\s+skipped\s*:?[^.!?\n]*(?:[.!?]|$)\s*", re.I
)
_NO_CHECKS_REQUIRED_SENTENCE_RE = re.compile(
    r"(?:^|(?<=[.!?]\s))[^.!?\n]*\bno\s+checks\s+were\s+required\b[^.!?\n]*(?:[.!?]|$)\s*", re.I
)
_PROJECT_EXEC_SESSION_RE = re.compile(
    r"(?:^|(?<=[.!?]\s))Project\s+execution\s+session(?:\s+completed)?\.?\s*", re.I
)
_WORKFLOW_COMPLETED_RE = re.compile(
    r"(?:^|(?<=[.!?]\s))Workflow\s+completed\s+successfully\.?\s*", re.I
)
_CLASSIFIED_AS_RE = re.compile(
    r"(?:^|(?<=[.!?]\s))Classified\s+as\b[^.!?\n]*(?:[.!?]|$)\s*", re.I
)
_FOLDED_ADDS_RE = re.compile(
    r"(?:^|(?<=[.!?]\s))Folded\s+adds:[^.!?\n]*(?:[.!?]|$)\s*", re.I
)
_STARTING_NARRATION_RE = re.compile(
    r"(?:^|(?<=[.!?]\s))I(?:'m| am)\s+starting\b[^.!?\n]*(?:[.!?]|$)\s*", re.I
)

# Client-facing cleanup patterns.
_CLIENT_FILLER_OPENING_RE = re.compile(
    r"(?:^|(?<=[.!?,]\s))"
    r"(?:just\s+a\s+quick\s+update|quick\s+update|in\s+plain\s+english|"
    r"to\s+put\s+it\s+simply|in\s+layman'?s\s+terms)\s*[:,\-]*\s*",
    re.I,
)
_CLIENT_TEAM_SWAPS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bour\s+team\s+has\b", re.I), "I have"),
    (re.compile(r"\bour\s+team\s+is\b", re.I), "I am"),
    (re.compile(r"\bour\s+team\s+was\b", re.I), "I was"),
    (re.compile(r"\bour\s+team\s+will\b", re.I), "I will"),
    (re.compile(r"\bour\s+team\b", re.I), "I"),
)
_CLIENT_WE_SWAPS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bwe've\b", re.I), "I've"),
    (re.compile(r"\bwe\s+have\b", re.I), "I've"),
    (re.compile(r"\bwe're\b", re.I), "I'm"),
    (re.compile(r"\bwe\s+are\b", re.I), "I am"),
    (re.compile(r"\bwe'll\b", re.I), "I'll"),
    (re.compile(r"\bwe\s+will\b", re.I), "I will"),
    (re.compile(r"\bwe'd\b", re.I), "I'd"),
    (re.compile(r"\bwe\s+were\b", re.I), "I was"),
    (re.compile(r"\bourselves\b", re.I), "myself"),
    (re.compile(r"\bours\b", re.I), "mine"),
    (re.compile(r"\bour\b", re.I), "my"),
    (re.compile(r"\blet\s+us\b", re.I), "let me"),
    (re.compile(r"\bwe\b", re.I), "I"),
)
_CLIENT_US_OBJECT_RE = re.compile(
    r"\b(to|with|from|for|let|give|send|tell|ask|call|email|message|ping|contact|reach)\s+us\b",
    re.I,
)

# Internal technical artifacts to strip from client-facing messages.
_TEST_COUNT_PAREN_RE = re.compile(
    r"\(\s*(?:all\s+)?\d+(?:\s*/\s*\d+)?\s+(?:unit\s+|integration\s+|regression\s+)?(?:tests?|checks?|specs?)\s+(?:passed|passing|pass|green|ok)\s*\)",
    re.I,
)
_COMMIT_CLAUSE_RE = re.compile(
    r"(?:\(\s*)?(?:in\s+)?\bcommit\s+[0-9a-f]{7,40}\b(?:\s*\))?",
    re.I,
)
_PAREN_COMMIT_HASH_RE = re.compile(
    r"\(\s*(?=[0-9a-f]{7,40}\s*\))(?=[^)]*\d)(?=[^)]*[a-f])[0-9a-f]{7,40}\s*\)"
)
_BARE_COMMIT_HASH_RE = re.compile(
    r"\b(?=[0-9a-f]{7,40}\b)(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}\b"
)
_RAW_FILE_PATH_RE = re.compile(
    r"`?(?:[A-Za-z0-9_.\-]+/)+[A-Za-z0-9_.\-]+\.[A-Za-z0-9]{1,8}(?::\d+(?:-\d+)?)?`?"
)


def _replace_unicode_dashes(text: str) -> str:
    out = str(text or "")
    out = out.replace(" \u2014 ", " - ")
    out = out.replace("\u2014", ", ")
    out = out.replace("\u2013", "-")
    return out


def _cleanup_punctuation(text: str) -> str:
    out = str(text or "")
    out = re.sub(r"\(\s*\)", "", out)
    out = re.sub(r"\s+([,.;:!?])", r"\1", out)
    out = re.sub(r"([,;:])\s*([.!?])", r"\2", out)
    out = re.sub(r"\.{2,}", ".", out)
    out = re.sub(r"[ \t]{2,}", " ", out)
    out = re.sub(r"\n{3,}", "\n\n", out)
    out = out.strip(" \t\r\n-:|;,")
    return out


def _ensure_terminal_punctuation(text: str) -> str:
    clean = str(text or "").strip()
    if not clean:
        return ""
    if clean[-1] in ".!?":
        return clean
    return clean + "."


def _match_case(source: str, replacement: str) -> str:
    if source[:1].isupper() and replacement[:1].islower():
        return replacement[:1].upper() + replacement[1:]
    return replacement


def find_robotic_leaks(text: str) -> list[str]:
    """Return every leaked internal token or robotic boilerplate hit found in *text*."""
    raw = str(text or "")
    found: list[str] = []
    seen: set[str] = set()
    for pattern in _ROBOTIC_LEAK_PATTERNS:
        for match in pattern.finditer(raw):
            token = match.group(0)
            key = token.casefold()
            if key not in seen:
                seen.add(key)
                found.append(token)
    return found


def bound_complete_sentences(text: str, max_chars: int = 380) -> str:
    """Bound *text* cleanly at complete sentence boundaries.

    Never chops mid-word and never appends ``...``. If a single sentence
    exceeds *max_chars*, trims cleanly at the last word boundary and closes
    with a period.
    """
    clean = re.sub(r"\s+", " ", str(text or "")).strip()
    if not clean:
        return ""
    if max_chars <= 0:
        return ""
    if len(clean) <= max_chars:
        return clean

    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", clean) if s.strip()]
    kept: list[str] = []
    total = 0
    for sentence in sentences:
        sep = 1 if kept else 0
        if total + sep + len(sentence) <= max_chars:
            kept.append(sentence)
            total += sep + len(sentence)
        else:
            break

    if kept:
        return " ".join(kept)

    # Single sentence exceeds max_chars: trim cleanly at a word boundary + period.
    limit = max(1, max_chars - 1)
    prefix = clean[:limit]
    if len(clean) > limit and not clean[limit].isspace():
        last_space = prefix.rfind(" ")
        if last_space > 0:
            prefix = prefix[:last_space]
    prefix = prefix.rstrip(" ,;:-([{\"'\u2014\u2013.")
    if not prefix:
        prefix = clean[:limit].rstrip(".")
    return prefix + "."


def sanitize_owner_text(text: str, *, max_chars: int = 420) -> str:
    """Strip percentages, robotic boilerplate, internal IDs, and Unicode dashes."""
    out = _replace_unicode_dashes(str(text or ""))
    out = _LEADING_PERCENT_RE.sub("", out)
    out = _CHECKS_SKIPPED_SENTENCE_RE.sub("", out)
    out = _NO_CHECKS_REQUIRED_SENTENCE_RE.sub("", out)
    out = _PROJECT_EXEC_SESSION_RE.sub("", out)
    out = _WORKFLOW_COMPLETED_RE.sub("", out)
    out = _RUN_INCOMPLETE_RE.sub("", out)
    out = _ACTIONS_VERIFIED_RE.sub("", out)
    out = _STRAY_ACTIONS_DOT_RE.sub("", out)
    out = _TICKET_ID_RE.sub("", out)
    out = _THREAD_ID_RE.sub("", out)
    out = _CANDIDATE_ID_RE.sub("", out)
    out = _CLASSIFIED_AS_RE.sub("", out)
    out = _FOLDED_ADDS_RE.sub("", out)
    out = _SEVERITY_TAG_RE.sub("", out)
    out = _STARTING_NARRATION_RE.sub("", out)
    out = _cleanup_punctuation(out)
    if not out:
        return ""
    return bound_complete_sentences(out, max_chars=max_chars)


def format_owner_message(event: CommsEvent) -> str:
    """Render a CommsEvent in calm, natural chief-of-staff prose for the owner."""
    project = sanitize_owner_text(event.project, max_chars=80).rstrip(".!?: ")
    job_name = sanitize_owner_text(event.job_name, max_chars=100).rstrip(".!?: ")
    if project and job_name:
        if project.casefold() in job_name.casefold():
            label = job_name
        else:
            label = f"{project} ({job_name})"
    else:
        label = project or job_name

    outcome = sanitize_owner_text(event.outcome, max_chars=320)
    blocker = sanitize_owner_text(event.blocker, max_chars=260)
    next_action = sanitize_owner_text(event.next_action, max_chars=200)

    kind = str(event.kind or "info").strip().lower()
    parts: list[str] = []

    if kind == "failure":
        primary = blocker or outcome or "The run did not finish cleanly."
        parts.append(_ensure_terminal_punctuation(primary))
        if blocker and outcome and outcome.casefold() != blocker.casefold():
            parts.append(_ensure_terminal_punctuation(outcome))
        if next_action:
            parts.append(_ensure_terminal_punctuation(next_action))
    elif kind in {"input", "approval"}:
        default_prompt = (
            "Needs your approval before continuing."
            if kind == "approval"
            else "Needs your input before continuing."
        )
        primary = blocker or outcome or default_prompt
        parts.append(_ensure_terminal_punctuation(primary))
        if blocker and outcome and outcome.casefold() != blocker.casefold():
            parts.append(_ensure_terminal_punctuation(outcome))
        if next_action:
            parts.append(_ensure_terminal_punctuation(next_action))
    elif kind == "success":
        primary = outcome or "Finished cleanly."
        parts.append(_ensure_terminal_punctuation(primary))
        if next_action:
            parts.append(_ensure_terminal_punctuation(next_action))
    else:
        for piece in (outcome, blocker, next_action):
            if piece:
                parts.append(_ensure_terminal_punctuation(piece))

    body = " ".join(dict.fromkeys(p for p in parts if p))
    if label and body:
        if body.casefold().startswith(label.casefold()):
            combined = body
        else:
            combined = f"{label}: {body}"
    elif body:
        combined = body
    elif label:
        combined = _ensure_terminal_punctuation(label)
    else:
        combined = ""

    return sanitize_owner_text(combined, max_chars=420)


def format_client_message(text: str, *, contact: str = "", channel: str = "whatsapp") -> str:
    """Enforce Paul's external human writing contract for client-facing messages."""
    out = _replace_unicode_dashes(str(text or ""))
    out = _LEADING_PERCENT_RE.sub("", out)
    out = _CLIENT_FILLER_OPENING_RE.sub("", out)

    # Rewrite developer plural phrasing into single-developer first-person.
    out = _CLIENT_US_OBJECT_RE.sub(lambda m: f"{m.group(1)} me", out)
    for pattern, replacement in _CLIENT_TEAM_SWAPS:
        out = pattern.sub(lambda m, r=replacement: _match_case(m.group(0), r), out)
    for pattern, replacement in _CLIENT_WE_SWAPS:
        out = pattern.sub(lambda m, r=replacement: _match_case(m.group(0), r), out)

    # Strip internal technical artifacts.
    out = _TEST_COUNT_PAREN_RE.sub("", out)
    out = _COMMIT_CLAUSE_RE.sub("", out)
    out = _PAREN_COMMIT_HASH_RE.sub("", out)
    out = _BARE_COMMIT_HASH_RE.sub("", out)
    out = _RAW_FILE_PATH_RE.sub("", out)
    out = re.sub(r"\b(?:to|for|on|in)\s+(?:(?:\(\s*)?(?:\[UNPROVEN\]\s*)?\b(?:Ticket|Thread)\s*#\d+\b(?:\s*\))?)", "", out, flags=re.I)
    out = _TICKET_ID_RE.sub("", out)
    out = _THREAD_ID_RE.sub("", out)
    out = _CANDIDATE_ID_RE.sub("", out)
    out = _SEVERITY_TAG_RE.sub("", out)

    # Clean up dangling prepositions left behind after stripping file paths/commits.
    out = re.sub(r"\b(?:in|at|from|on|to)\s+(?=[,.;:!?]|$)", "", out)
    out = _cleanup_punctuation(out)
    if not out:
        return ""

    # Capitalize the first letter if filler stripping left a lowercase opener.
    if out and out[0].islower():
        out = out[0].upper() + out[1:]

    if str(channel or "").strip().lower() == "whatsapp":
        out = bound_complete_sentences(out, max_chars=480)
    return out
