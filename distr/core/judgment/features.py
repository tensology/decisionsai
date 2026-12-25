"""Hashed, PII-free feature extraction shared by the corpus and local models.

No raw prompts are stored anywhere: text is redacted, then turned into hashed word
unigrams and char 2–4 grams in a fixed bucket space.
"""

from __future__ import annotations

import hashlib
import re

WORD_BUCKETS = 256
CHAR_BUCKETS = 256
FEATURE_SPACE = WORD_BUCKETS + CHAR_BUCKETS
_STOP = {
    "the", "and", "for", "with", "that", "this", "from", "have", "will", "your", "about", "into",
    "when", "what", "which", "there", "their", "them", "then", "than", "also", "just", "like",
    "please", "using", "used", "make", "should", "would", "could", "need", "want", "some", "more",
    "are", "was", "were", "you", "our", "its", "can", "may", "not", "but", "all", "any",
}
_PII_PATTERNS = (
    re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
    re.compile(r"\+?\d[\d\s\-]{7,}\d"),
    re.compile(r"\b(?:\d[ -]*?){13,16}\b"),
    re.compile(r"/Users/[A-Za-z0-9._-]+"),
)
_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")


def redact_text(text: str) -> str:
    from distr.core.mcp_server.response import redact_secrets

    out = redact_secrets(str(text or ""))
    for pattern in _PII_PATTERNS:
        out = pattern.sub("[REDACTED_PII]", out)
    return out


def _bucket(prefix: str, value: str, space: int) -> str:
    digest = int(hashlib.sha1(value.encode("utf-8")).hexdigest()[:8], 16)
    return f"{prefix}:{digest % space}"


def extract_features(text: str) -> dict[str, int]:
    """Sparse hashed feature counts (word unigrams + char 2/3/4 grams). Never returns raw text."""
    cleaned = redact_text(text).lower()
    tokens = [t for t in _TOKEN_RE.findall(cleaned) if t and t not in _STOP]
    counts: dict[str, int] = {}
    for token in tokens:
        if len(token) < 2:
            continue
        key = _bucket("w", token, WORD_BUCKETS)
        counts[key] = counts.get(key, 0) + 1
        if len(token) >= 4:
            padded = f"^{token}$"
            for n in (2, 3, 4):
                for i in range(0, len(padded) - n + 1):
                    gram = padded[i:i + n]
                    if gram.startswith("^") and n > 2:
                        continue
                    key = _bucket("c", gram, CHAR_BUCKETS)
                    counts[key] = counts.get(key, 0) + 1
    return counts


def context_digest(kind: str, features: dict[str, int]) -> str:
    import json

    material = json.dumps({"kind": str(kind), "features": features}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def feature_keys() -> list[str]:
    return [f"w:{i}" for i in range(WORD_BUCKETS)] + [f"c:{i}" for i in range(CHAR_BUCKETS)]
