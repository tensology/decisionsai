"""Secret files and values: never shown to agents, threads or event logs."""

from __future__ import annotations

import re
from pathlib import Path

# Secret files never reach the model: .env*, password files, credentials, keys.
_SAFE_ENV_TEMPLATE = re.compile(r"(?i)\.(?:example|sample|template|dist|defaults?)$")
_SECRET_FILE_NAME = re.compile(
    r"(?i)^(?:\.env(?:[.-][\w.-]*)?|\.?(?:pg)?pass(?:word)?s?(?:[.-][\w.-]*)?|\.netrc|\.pgpass|"
    r"id_(?:rsa|dsa|ecdsa|ed25519)(?:\.\w+)?|[\w.-]*\.(?:pem|key|p12|pfx|keystore|jks)|"
    r"[\w.-]*credentials?[\w.-]*|[\w.-]*(?:secret|passw(?:or)?d|-pass|_pass)[\w.-]*\.(?:txt|env|json|ya?ml|ini|cfg|conf)|"
    r"[\w.-]*(?:secret|passw(?:or)?d|-pass|_pass)[\w-]*)$"
)
_CODE_SUFFIX = re.compile(r"(?i)\.(?:py|js|jsx|ts|tsx|html?|css|scss|md|rst|go|rb|php|java|kt|swift|sql|sh)$")
_ALWAYS_SECRET_CODE = re.compile(r"(?!)")


def is_secret_file(path: str | Path) -> bool:
    name = Path(str(path)).name
    if not name or _SAFE_ENV_TEMPLATE.search(name):
        return False
    if _ALWAYS_SECRET_CODE.match(name):
        return True
    if _CODE_SUFFIX.search(name) or name.lower().startswith("test"):
        return False
    return bool(_SECRET_FILE_NAME.match(name))


_SECRET_ASSIGNMENT = re.compile(
    r"(?im)^(\s*(?:[\w./-]*:\d+:|\d+[:|])?\s*(?:export\s+)?[\w.-]*(?:pass(?:word|wd)?|secret|token|api[_-]?key|private[_-]?key|credential|pwd|dsn|auth)[\w.-]*\s*[:=]\s*)(\S.*)$"
)
_SECRET_JSON = re.compile(
    r"(?i)([\"'][\w.-]*(?:pass(?:word|wd)?|secret|token|api[_-]?key|credential|pwd)[\w.-]*[\"']\s*:\s*)([\"'])[^\"'\n]*\2"
)
_SECRET_URL = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://[^\s:/@]+:)[^\s@/]+@")
_SECRET_TOKEN = re.compile(
    r"(?i)\b(?:sk-[a-z0-9_-]{12,}|sk_(?:live|test)_[a-z0-9]{12,}|xox[baprs]-[a-z0-9-]{12,}|gh[pousr]_[a-z0-9]{12,}|"
    r"AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{30,})\b|-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"
)


def redact_secrets(text: str) -> str:
    """Mask secret values in tool output and logs; keep the key names readable."""
    value = str(text or "")
    if not value:
        return value
    value = _SECRET_TOKEN.sub("[redacted]", value)
    value = _SECRET_URL.sub(r"\1[redacted]@", value)
    value = _SECRET_JSON.sub(lambda m: f"{m.group(1)}{m.group(2)}[redacted]{m.group(2)}", value)
    return _SECRET_ASSIGNMENT.sub(lambda m: m.group(1) + "[redacted]", value)


_STOP_SECRET_FIELD = re.compile(r"(?i)key|token|secret|password|auth|sig|cookie|dsn|connection_string")
_STOP_QUERY = re.compile(r"([?&])([^=&#\s]+)=([^&#\s\"']*)")
_STOP_INLINE_SECRET = re.compile(
    r"""(?ix)(["']?\b[\w.-]*(?:key|token|secret|password|auth|sig|dsn|connection_string)[\w.-]*["']?\s*[:=]\s*)"""
    r"""(?:"[^"\r\n]*"|'[^'\r\n]*'|[^\s&#,;]+)"""
)
_STOP_AUTH_VALUE = re.compile(r"(?i)\bbearer\s+[^\s,;\"']+|\b(?:set-)?cookie\s*[:=][^\r\n]*")
_STOP_CONNECTION = re.compile(r"(?i)\b(?:postgres(?:ql)?|mysql|mssql|mongodb(?:\+srv)?|redis(?:s)?)(?:\+[\w.-]+)?://[^\s\"'<>]+")


_RULES: list[tuple[re.Pattern, str]] = [
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S), "[REDACTED:private-key]"),
    (re.compile(r"\b(sk|rk|pk)-(?:proj-|live-|test-|ant-)?[A-Za-z0-9_\-]{16,}\b"), "[REDACTED:api-key]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"), "[REDACTED:github-token]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), "[REDACTED:github-token]"),
    (re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}\b"), "[REDACTED:slack-token]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED:aws-key]"),
    (re.compile(r"\bAIza[0-9A-Za-z\-_]{30,}\b"), "[REDACTED:google-key]"),
    (re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\b"), "[REDACTED:jwt]"),
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._\-~+/=]{12,}"), r"\1 [REDACTED]"),
    (re.compile(r"(?i)\b(password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|client[_-]?secret|auth)\b(\s*[:=]\s*|\s+is\s+)(['\"]?)[^\s'\"]{4,}\3"),
     r"\1\2\3[REDACTED]\3"),
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^\s:/@]+:[^\s@/]+@"), r"\1[REDACTED]@"),
    (re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "[REDACTED:email]"),
    (re.compile(r"\b(?:\d[ -]?){13,19}\b"), "[REDACTED:number]"),
    (re.compile(r"(?<!\w)\+?\d{1,3}[ -]?\(?\d{2,3}\)?[ -]?\d{3}[ -]?\d{4}\b"), "[REDACTED:phone]"),
    (re.compile(r"\b[A-Fa-f0-9]{40,}\b"), "[REDACTED:hex]"),
    (re.compile(r"\b[A-Za-z0-9+/_\-]{48,}={0,2}(?![A-Za-z0-9])"), "[REDACTED:blob]"),
]


def redact_stop_report(value, *, personal_data=False):
    """Apply the stop report's field rule at the source, before storage or delivery."""
    if isinstance(value, dict):
        return {
            key: "[REDACTED]" if _STOP_SECRET_FIELD.search(str(key)) or key in {"args", "arguments"}
            else redact_stop_report(item, personal_data=personal_data)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact_stop_report(item, personal_data=personal_data) for item in value]
    if not isinstance(value, str):
        return value
    if personal_data:
        for pattern, replacement in _RULES:
            value = pattern.sub(replacement, value)
    value = _STOP_CONNECTION.sub("[REDACTED]", value)
    value = _STOP_AUTH_VALUE.sub("[REDACTED]", value)
    value = _STOP_QUERY.sub(
        lambda match: f"{match[1]}{match[2]}=[REDACTED]" if _STOP_SECRET_FIELD.search(match[2]) else match[0],
        value,
    )
    value = _STOP_INLINE_SECRET.sub(lambda match: f"{match[1]}[REDACTED]", value)
    return redact_secrets(value).replace("[redacted]", "[REDACTED]")
