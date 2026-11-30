#!/usr/bin/env python3
"""Compare exact literals and the source quote without echoing their contents."""

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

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



def redact_stop_report(value):
    """Standalone copy of the stop-report field rule; no application imports."""
    if isinstance(value, dict):
        return {key: "[REDACTED]" if _STOP_SECRET_FIELD.search(str(key)) or key in {"args", "arguments"}
                else redact_stop_report(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_stop_report(item) for item in value]
    if not isinstance(value, str):
        return value
    value = _STOP_CONNECTION.sub("[REDACTED]", value)
    value = _STOP_AUTH_VALUE.sub("[REDACTED]", value)
    value = _STOP_QUERY.sub(lambda match: f"{match[1]}{match[2]}=[REDACTED]"
                            if _STOP_SECRET_FIELD.search(match[2]) else match[0], value)
    value = _STOP_INLINE_SECRET.sub(lambda match: f"{match[1]}[REDACTED]", value)
    return redact_secrets(value).replace("[redacted]", "[REDACTED]")



class Parser(argparse.ArgumentParser):
    def print_help(self, file=None):
        super().print_help(file=sys.stderr)

    def exit(self, status=0, message=None):
        raise ValueError

    def error(self, message):
        raise ValueError


def check(args):
    literals = Path(args.literals_file).read_bytes().splitlines()
    quote = Path(args.quote_file).read_bytes()
    if not literals or any(not literal for literal in literals) or not quote.strip():
        raise ValueError
    missing = [line for line, literal in enumerate(literals, 1) if literal not in quote]
    result = {"literals_total": len(literals), "missing": missing, "quote_sha256": hashlib.sha256(quote).hexdigest()}
    in_transcript = True
    if args.transcript is not None:
        transcript = Path(args.transcript).read_bytes()
        in_transcript = quote in transcript
        result["quote_in_transcript"] = in_transcript
        result["transcript_sha256"] = hashlib.sha256(transcript).hexdigest()
    return int(bool(missing) or not in_transcript), result


def main():
    parser = Parser(description=__doc__, epilog="Missing literals are identified by 1-based input line number.")
    parser.add_argument("literals_file")
    parser.add_argument("quote_file")
    parser.add_argument("--transcript")
    try:
        code, fields = check(parser.parse_args())
    except (OSError, ValueError):
        code, fields = 2, {"literals_total": None, "missing": []}
    print(("All exact matches found.", "A literal or the quote did not match.", "A required input is missing, empty or unreadable.")[code], file=sys.stderr)
    print(json.dumps(redact_stop_report({"check": "literals", "result": ("pass", "fail", "blocked")[code],
                      "timestamp_utc": datetime.now(timezone.utc).isoformat(), **fields})))
    return code


if __name__ == "__main__":
    sys.exit(main())
