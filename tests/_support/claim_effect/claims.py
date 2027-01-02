"""Extract claimed everyday effects from tool results and the assistant reply."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable


_SUCCESS_CLAIM_RE = re.compile(
    r"(?i)\b("
    r"sent|delivered|created|saved|generated|moved|renamed|deleted|scheduled|"
    r"uploaded|wrote|updated|copied|fetched|looked up|searched"
    r")\b"
)
_FAILURE_RE = re.compile(
    r"(?i)\b("
    r"error|failed|could not|couldn't|unable|not sent|not confirmed|skipped|"
    r"refused|timeout|timed out|partial|incomplete|queued"
    r")\b"
)
_COUNT_RE = re.compile(r"(?i)\b(?:created|sent|saved|uploaded|deleted)\s+(\d+)\b")
_FILENAME_RE = re.compile(r"\b[\w .()-]+\.(?:png|jpe?g|gif|webp|pdf|txt|md|wav|mp3|ogg|csv|json)\b", re.I)
_EMAIL_RE = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.I)


@dataclass
class Claim:
    """One claimed effect extracted from a tool result or the final reply."""

    verb: str
    text: str
    source: str
    success: bool
    count: int | None = None
    artifacts: tuple[str, ...] = ()
    recipients: tuple[str, ...] = ()
    capability_hint: str = ""


@dataclass
class ClaimSet:
    claims: list[Claim] = field(default_factory=list)

    def success_claims(self) -> list[Claim]:
        return [claim for claim in self.claims if claim.success]


def _hint_capability(text: str, tool_name: str = "") -> str:
    blob = f"{tool_name} {text}".lower()
    mapping = (
        ("send_voice_note_to_telegram", "telegram_voice"),
        ("voice note", "telegram_voice"),
        ("send_file_to_telegram", "telegram_file"),
        ("found and sending", "telegram_file"),
        ("send_message_to_telegram", "telegram_text"),
        ("whatsapp", "whatsapp"),
        ("image_generator", "image"),
        ("image generated", "image"),
        ("save_audio", "audio"),
        ("audio file", "audio"),
        ("file_operations", "files"),
        ("send_email", "email"),
        ("email sent", "email"),
        ("calendar", "calendar"),
        ("drive", "drive"),
        ("gmail", "gmail_read"),
        ("web_search", "web_search"),
        ("web_fetch", "web_fetch"),
        ("clipboard", "clipboard"),
        ("execute_code", "execute_code"),
    )
    for needle, cap in mapping:
        if needle in blob:
            return cap
    return ""


def extract_claims(text: str, *, source: str, tool_name: str = "") -> list[Claim]:
    """Parse success and failure claims from one piece of user-visible text."""
    value = str(text or "").strip()
    if not value:
        return []
    failed = bool(_FAILURE_RE.search(value)) and not bool(
        re.search(r"(?i)\b(sent|created|saved|generated|uploaded|moved|deleted)\b", value)
        and not re.search(r"(?i)\b(error|failed|not sent|could not)\b", value)
    )
    # Tool results that start with Error/Not sent are failures even if they mention a verb.
    if re.match(r"(?i)^(error|not sent|skipped|trust gate)", value):
        failed = True
    success = (not failed) and bool(_SUCCESS_CLAIM_RE.search(value))
    if not success and not failed:
        return []
    count_match = _COUNT_RE.search(value)
    artifacts = tuple(dict.fromkeys(_FILENAME_RE.findall(value)))
    recipients = tuple(dict.fromkeys(_EMAIL_RE.findall(value)))
    verb_match = _SUCCESS_CLAIM_RE.search(value)
    verb = verb_match.group(1).lower() if verb_match else ("failed" if failed else "claimed")
    return [
        Claim(
            verb=verb,
            text=value,
            source=source,
            success=success and not failed,
            count=int(count_match.group(1)) if count_match else None,
            artifacts=artifacts,
            recipients=recipients,
            capability_hint=_hint_capability(value, tool_name),
        )
    ]


def collect_claims(tool_results: Iterable[dict], reply: str) -> ClaimSet:
    """Collect claims from tool results and the final assistant reply."""
    claims: list[Claim] = []
    for item in tool_results:
        name = str(item.get("name") or "")
        content = str(item.get("content") or "")
        claims.extend(extract_claims(content, source=f"tool:{name}", tool_name=name))
    claims.extend(extract_claims(reply, source="reply"))
    return ClaimSet(claims=claims)
