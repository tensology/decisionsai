#!/usr/bin/env python3
"""Check whether a fix is on the remote branch without updating the source repo."""

import argparse
import json
import re
import subprocess
import sys
import tempfile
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



def git(repo, *args):
    return subprocess.run(
        ["git", "-C", repo, *args], check=True, capture_output=True, text=True, timeout=90,
    ).stdout.strip()


def check(args):
    if not re.fullmatch(r"[0-9a-fA-F]{7,64}", args.fix_commit):
        raise ValueError
    fix = git(args.repo_path, "rev-parse", "--verify", args.fix_commit + "^{commit}")
    origin = git(args.repo_path, "remote", "get-url", "origin")
    if ":" not in origin:
        origin = str((Path(args.repo_path).resolve() / Path(origin).expanduser()).resolve())
    object_format = git(args.repo_path, "rev-parse", "--show-object-format")
    git(args.repo_path, "check-ref-format", f"refs/heads/{args.branch}")
    with tempfile.TemporaryDirectory(prefix="enforce-ancestry-") as scratch:
        git(scratch, "init", "--quiet", "--object-format=" + object_format)
        objects = git(args.repo_path, "rev-parse", "--path-format=absolute", "--git-path", "objects")
        alternates = Path(scratch) / ".git" / "objects" / "info" / "alternates"
        alternates.write_text(objects + "\n", encoding="utf-8")
        git(scratch, "fetch", "--no-tags", "--", origin, f"refs/heads/{args.branch}")
        head = git(scratch, "rev-parse", "--verify", "FETCH_HEAD")
        result = subprocess.run(
            ["git", "-C", scratch, "merge-base", "--is-ancestor", fix, head],
            capture_output=True, timeout=30,
        ).returncode
    if result not in (0, 1):
        raise ValueError
    return result, {"fix_commit": fix, "main_head": head, "is_ancestor": result == 0}


class Parser(argparse.ArgumentParser):
    def print_help(self, file=None):
        super().print_help(file=sys.stderr)

    def exit(self, status=0, message=None):
        raise ValueError

    def error(self, message):
        raise ValueError


def main():
    parser = Parser(description=__doc__)
    parser.add_argument("repo_path")
    parser.add_argument("fix_commit")
    parser.add_argument("--branch", default="main")
    try:
        code, fields = check(parser.parse_args())
    except (OSError, ValueError, subprocess.SubprocessError):
        code, fields = 2, {"fix_commit": None, "main_head": None, "is_ancestor": None}
    print(("Fix is on the remote branch.", "Fix is outside remote branch ancestry.", "Could not verify repository, commit or fetch.")[code], file=sys.stderr)
    print(json.dumps(redact_stop_report({"check": "ancestry", "result": ("pass", "fail", "blocked")[code],
                      "timestamp_utc": datetime.now(timezone.utc).isoformat(), **fields})))
    return code


if __name__ == "__main__":
    sys.exit(main())
