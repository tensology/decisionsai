"""Secret files and values: never shown to agents, threads or event logs.

Upgraded with Freefall's `redact.py` linear-time hardening (MIT):
- Caps single-call scan length (`MAX_REDACT_SCAN = 64 KiB`) so oversized error bodies
  never stall the runtime.
- Scrubs configured secret env values and system proxy passwords longest-first so a
  short prefix secret never exposes the tail of a longer secret.
- Scrubs `user:password@host` URL credentials in linear `O(n)` time via `find`/`rfind`
  (handling `/` or `@` inside passwords without backtracking).
- Preserves non-secret provider support/trace IDs (`req_...`, `gen-...`, `cf-ray`,
  `trace_id`) so error messages remain actionable.
"""

from __future__ import annotations

import os
from pathlib import Path
import re
from urllib.parse import unquote, urlsplit
import urllib.request

MAX_REDACT_SCAN = 64 * 1024
_MIN_SECRET_LEN = 8
_SECRET_ENV_SUFFIXES = ("_API_KEY", "_KEY", "_TOKEN", "_SECRET", "_PASSWORD")
_extra_secret_envs: set[str] = set()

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


def remember_secret_env(name: str) -> None:
    """Register an additional environment variable name whose value must always be scrubbed."""
    if name:
        _extra_secret_envs.add(name)


def is_secret_file(path: str | Path) -> bool:
    name = Path(str(path)).name
    if not name or _SAFE_ENV_TEMPLATE.search(name):
        return False
    if _ALWAYS_SECRET_CODE.match(name):
        return True
    if _CODE_SUFFIX.search(name) or name.lower().startswith("test"):
        return False
    return bool(_SECRET_FILE_NAME.match(name))


def _configured_env_secrets() -> list[str]:
    names = {k for k in os.environ if k.upper().endswith(_SECRET_ENV_SUFFIXES)} | _extra_secret_envs
    vals = {os.environ.get(n, "") for n in names}
    return [v for v in vals if len(v) >= _MIN_SECRET_LEN]


def _proxy_passwords() -> list[str]:
    try:
        proxies = urllib.request.getproxies()
    except Exception:
        return []
    out: set[str] = set()
    for url in proxies.values():
        try:
            pwd = urlsplit(url if "://" in url else f"//{url}").password
        except ValueError:
            continue
        if pwd and len(pwd) >= _MIN_SECRET_LEN:
            out.add(pwd)
            decoded = unquote(pwd)
            if len(decoded) >= _MIN_SECRET_LEN:
                out.add(decoded)
    return list(out)


_WHITESPACE_FREE_TOKEN = re.compile(r"\S+")


def _scrub_url_credentials_linear(match: re.Match[str]) -> str:
    """Linear `find`/`rfind` URL credential scrubber (`scheme://user:p@ss@host` -> `scheme://[redacted]@host`)."""
    token = match.group(0)
    # Strip trailing punctuation outside URL before locating @
    trail = ""
    while token and token[-1] in "),.;'\"":
        trail = token[-1] + trail
        token = token[:-1]
    start = token.find("://")
    if start < 0:
        return match.group(0)
    at = token.rfind("@")
    if at < start + 3:
        return match.group(0)
    creds = token[start + 3 : at]
    # Keep username when `user:pass@` form is clear and contains no extra `@`; else redact whole userinfo
    if ":" in creds and "@" not in creds and "/" not in creds:
        user = creds.split(":", 1)[0]
        return f"{token[:start]}://{user}:[redacted]{token[at:]}{trail}"
    return f"{token[:start]}://[redacted]{token[at:]}{trail}"


_AUTH_SCHEMES = (
    r"(?:Token|ApiKey|API-Key|OAuth|Digest|Negotiate|Hawk|Mutual|HOBA|MAC|HMAC|AWS4-HMAC-SHA256|SCRAM-SHA-[0-9]+)"
)
_SUPPORT_ID_RE = re.compile(r"^(?:req_[A-Za-z0-9_\-]+|gen-[A-Za-z0-9_\-]+)$", re.I)

_SECRET_ASSIGNMENT = re.compile(
    r"(?im)^(\s*(?:[\w./-]*:\d+:|\d+[:|])?\s*(?:export\s+)?[\w.-]*(?:pass(?:word|wd)?|secret|token|api[_-]?key|private[_-]?key|credential|pwd|dsn|auth)[\w.-]*\s*[:=]\s*)(\S.*)$"
)
_SECRET_JSON = re.compile(
    r"(?i)([\"'][\w.-]*(?:pass(?:word|wd)?|secret|token|api[_-]?key|credential|pwd)[\w.-]*[\"']\s*:\s*)([\"'])([^\"'\n]*)\2"
)
_QUERY_SECRET = re.compile(
    r"([?&;](?:key|api[_-]?key|apikey|access[_-]?token|token|secret|sig|signature"
    r"|x-amz-signature|x-amz-security-token|x-amz-credential|x-goog-signature|x-goog-credential)=)"
    r"[^&\s\"'<>]+",
    re.I,
)
_AUTH_HEADER = re.compile(
    r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=\-]{6,}",
    re.I,
)
_AUTH_OTHER_SCHEME = re.compile(
    r"(authorization\"?\s*[:=]\s*\"?" + _AUTH_SCHEMES + r"\s+)[^\s\"',;&}]{6,}",
    re.I,
)
_SECRET_TOKEN = re.compile(
    r"(?i)\b(?:sk-[a-z0-9_\-]{8,}|sk_(?:live|test)_[a-z0-9]{12,}|xox[bapors]-[a-z0-9\-]{8,}|gh[pousr]_[a-z0-9]{12,}|"
    r"vck_[a-z0-9_\-]{16,}|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_\-]{30,}|"
    r"eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{4,}\.[A-Za-z0-9_\-]{4,})\b|"
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"
)


# Telegram puts credentials in both /bot... and /file/bot... paths.
_TELEGRAM_URL = re.compile(
    r"(?i)(?:https?(?::|%3a)(?:/|%2f){2}api\.telegram\.org)?"
    r"(?:/|%2f)?(?:file(?:/|%2f))?bot[0-9]{5,}(?::|%3a)[a-z0-9_-]+"
    r"(?:(?:/|%2f)[^\s'\"<>]*)?"
)
_TELEGRAM_TOKEN = re.compile(r"(?i)(?<!\d)[0-9]{5,}(?::|%3a)[a-z0-9_-]{20,}")


def redact_telegram_credentials(value: str) -> str:
    return _TELEGRAM_TOKEN.sub("[REDACTED]", _TELEGRAM_URL.sub("[REDACTED]", value))


def redact_secrets(
    text: str,
    *,
    extra: tuple[str, ...] | list[str] = (),
    max_scan: int = MAX_REDACT_SCAN,
) -> str:
    """Mask secret values in tool output and logs in bounded linear time; preserve support IDs."""
    value = str(text or "")
    if not value:
        return value
    if max_scan > 0 and len(value) > max_scan:
        value = value[:max_scan]

    value = redact_telegram_credentials(value)

    # 1. Scrub literal configured secrets + proxy passwords + caller extras, longest first
    literal_secrets = [
        s
        for s in sorted(
            {
                *_configured_env_secrets(),
                *_proxy_passwords(),
                *(s for s in extra if s and len(s) >= _MIN_SECRET_LEN),
            },
            key=len,
            reverse=True,
        )
        if not _SUPPORT_ID_RE.match(s)
    ]
    from distr.core.native_bridge import get_native

    native = get_native()
    if literal_secrets:
        if native is not None:
            value = native.scrub_literals_fast(value, literal_secrets, "[redacted]")
        else:
            for secret in literal_secrets:
                if secret in value:
                    value = value.replace(secret, "[redacted]")

    # 2. Linear URL userinfo scrubbing
    if "://" in value:
        if native is not None:
            value = native.scrub_url_credentials_fast(value)
        else:
            value = _WHITESPACE_FREE_TOKEN.sub(_scrub_url_credentials_linear, value)

    # 3. Query params, auth headers, token shapes, JSON fields, and env assignments
    value = _QUERY_SECRET.sub(r"\1[redacted]", value)
    value = _AUTH_HEADER.sub(r"\1 [redacted]", value)
    value = _AUTH_OTHER_SCHEME.sub(r"\1[redacted]", value)
    value = _SECRET_TOKEN.sub("[redacted]", value)
    value = _SECRET_JSON.sub(
        lambda m: m.group(0) if _SUPPORT_ID_RE.match(m.group(3)) else f"{m.group(1)}{m.group(2)}[redacted]{m.group(2)}",
        value,
    )
    return _SECRET_ASSIGNMENT.sub(
        lambda m: m.group(0) if _SUPPORT_ID_RE.match(m.group(2).strip()) else m.group(1) + "[redacted]",
        value,
    )


_STOP_SECRET_FIELD = re.compile(r"(?i)key|token|secret|password|auth|sig|cookie|dsn|connection_string")
_STOP_QUERY = re.compile(r"([?&])([^=&#\s]+)=([^&#\s\"']*)")
_STOP_INLINE_SECRET = re.compile(
    r"""(?ix)(["']?\b[\w.-]*(?:key|token|secret|password|auth|sig|dsn|connection_string)[\w.-]*["']?\s*[:=]\s*)"""
    r"""(?:"[^"\r\n]*"|'[^'\r\n]*'|[^\s&#,;]+)"""
)
_STOP_AUTH_VALUE = re.compile(r"(?i)\bbearer\s+[^\s,;\"']+|\b(?:set-)?cookie\s*[:=][^\r\n]*")
_STOP_CONNECTION = re.compile(
    r"(?i)\b(?:postgres(?:ql)?|mysql|mssql|mongodb(?:\+srv)?|redis(?:s)?)(?:\+[\w.-]+)?://[^\s\"'<>]+"
)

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
    (
        re.compile(
            r"(?i)\b(password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|client[_-]?secret|auth)\b(\s*[:=]\s*|\s+is\s+)(['\"]?)[^\s'\"]{4,}\3"
        ),
        r"\1\2\3[REDACTED]\3",
    ),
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
            key: "[REDACTED]"
            if _STOP_SECRET_FIELD.search(str(key)) or key in {"args", "arguments"}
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
