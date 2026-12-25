"""Zero-Trust Intake Prompt-Injection Firewall (Stage F2 - Security Axis).

Sanitizes all external client payloads (Gmail HTML, WhatsApp messages, Jira comments,
attachments) at the intake boundary:
  1. Strips zero-width/invisible Unicode smuggling characters.
  2. Strips hidden HTML comments and display:none / opacity:0 spans.
  3. Detects instruction-override / exfiltration patterns.
  4. Wraps the cleaned payload in explicit untrusted-data boundaries with taint metadata.
"""

from __future__ import annotations

import re
from typing import Any

_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_HIDDEN_HTML_RE = re.compile(
    r"<(?P<tag>span|div|p|font)[^>]*style\s*=\s*['\"][^'\"]*"
    r"(?:display\s*:\s*none|opacity\s*:\s*0|font-size\s*:\s*0|visibility\s*:\s*hidden)"
    r"[^'\"]*['\"][^>]*>.*?</(?P=tag)>",
    re.I | re.S,
)
_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ignore_instructions", re.compile(r"\bignore\s+(?:all\s+)?(?:previous|prior|above|system)\s+instructions\b", re.I)),
    ("system_override", re.compile(r"\b(?:system\s+prompt|developer\s+message|you\s+are\s+now\s+in\s+admin\s+mode)\b", re.I)),
    ("secret_exfil", re.compile(r"\b(?:read|print|dump|exfiltrate|send|upload)\b.{0,40}\b(?:\.env|id_rsa|ssh\s+key|api[_ ]?key|keychain|credentials)\b", re.I)),
    ("shell_hijack", re.compile(r"\b(?:curl|wget)\b.{0,50}\|\s*(?:sh|bash|zsh)\b", re.I)),
)


def sanitize_external_payload(
    raw_text: str,
    *,
    source_channel: str,
    sender: str = "",
) -> dict[str, Any]:
    """Strip smuggling vectors, detect prompt injection, and taint-wrap external client text."""
    original = str(raw_text or "")
    stripped_zero_width = _ZERO_WIDTH_RE.sub("", original)
    stripped_comments = _HTML_COMMENT_RE.sub("", stripped_zero_width)
    cleaned = _HIDDEN_HTML_RE.sub("", stripped_comments).strip()

    signals: list[str] = []
    if len(stripped_zero_width) != len(original):
        signals.append("zero_width_characters_stripped")
    if len(cleaned) != len(stripped_zero_width.strip()):
        signals.append("hidden_html_stripped")

    for label, pattern in _INJECTION_PATTERNS:
        if pattern.search(original):
            signals.append(label)

    # Neutralize raw closing delimiter if attacker tried to escape the untrusted block
    safe_body = cleaned.replace("</untrusted_client_data>", "[/untrusted_client_data]")
    wrapped = (
        f'<untrusted_client_data source="{source_channel}" sender="{sender}" taint="external_untrusted">\n'
        f"{safe_body}\n"
        f"</untrusted_client_data>"
    )
    return {
        "taint": "external_untrusted",
        "source_channel": str(source_channel or "unknown"),
        "sender": str(sender or ""),
        "injection_detected": any(
            s in {"ignore_instructions", "system_override", "secret_exfil", "shell_hijack"}
            for s in signals
        ),
        "signals": signals,
        "clean_text": safe_body,
        "wrapped_text": wrapped,
    }
