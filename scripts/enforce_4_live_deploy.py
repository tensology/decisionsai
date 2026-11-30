#!/usr/bin/env python3
"""Compare a remote deployed commit read with the current remote main."""

import argparse
import json
import re
import shlex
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

from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, build_opener


class Parser(argparse.ArgumentParser):
    def print_help(self, file=None):
        super().print_help(file=sys.stderr)

    def exit(self, status=0, message=None):
        raise ValueError

    def error(self, message):
        raise ValueError


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", repo, *args], check=True, capture_output=True, text=True, timeout=90,
    ).stdout.strip()


def is_ancestor(scratch, ancestor, commit):
    result = subprocess.run(
        ["git", "-C", scratch, "merge-base", "--is-ancestor", ancestor, commit],
        capture_output=True, timeout=30,
    ).returncode
    return result == 0 if result in (0, 1) else None


def deployed_commit(args):
    if args.ssh:
        if not args.deployed_path or not re.fullmatch(r"[\w][\w.@:\[\]-]*", args.ssh, flags=re.ASCII):
            raise ValueError
        remote_command = shlex.join(("git", "-C", args.deployed_path, "rev-parse", "HEAD"))
        commit = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
             "-o", "UpdateHostKeys=no", "-o", "ClearAllForwardings=yes",
             "--", args.ssh, remote_command],
            check=True, capture_output=True, text=True, timeout=30,
        ).stdout.strip()
    else:
        if args.deployed_path:
            raise ValueError
        url = urlsplit(args.url)
        if url.scheme not in {"http", "https"} or not url.hostname or url.username is not None:
            raise ValueError
        with build_opener(NoRedirect()).open(args.url, timeout=20) as response:
            info = json.loads(response.read(65537))
        commit = info.get("commit") if isinstance(info, dict) else None
    if not isinstance(commit, str) or not re.fullmatch(r"(?:[a-fA-F0-9]{40}|[a-fA-F0-9]{64})", commit):
        raise ValueError
    return commit.lower()


def check(args):
    if args.accept_descendant and not args.fix_commit:
        raise ValueError
    if args.fix_commit and not re.fullmatch(r"[0-9a-fA-F]{7,64}", args.fix_commit):
        raise ValueError
    if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_.-]{0,63}", args.env_name):
        raise ValueError
    origin = git(args.repo_path, "remote", "get-url", "origin")
    if ":" not in origin:
        origin = str((Path(args.repo_path).resolve() / Path(origin).expanduser()).resolve())
    objects = git(args.repo_path, "rev-parse", "--path-format=absolute", "--git-path", "objects")
    object_format = git(args.repo_path, "rev-parse", "--show-object-format")
    fix = git(args.repo_path, "rev-parse", "--verify", args.fix_commit + "^{commit}") if args.fix_commit else None
    with tempfile.TemporaryDirectory(prefix="enforce-live-") as scratch:
        git(scratch, "init", "--quiet", "--object-format=" + object_format)
        alternates = Path(scratch) / ".git" / "objects" / "info" / "alternates"
        alternates.write_text(objects + "\n", encoding="utf-8")
        git(scratch, "fetch", "--no-tags", "--", origin, "refs/heads/main")
        head = git(scratch, "rev-parse", "--verify", "FETCH_HEAD")
        deployed = deployed_commit(args)
        read_at = datetime.now(timezone.utc).isoformat()
        contains_fix = is_ancestor(scratch, fix, deployed) if fix else None
        descendant = bool(args.accept_descendant and deployed != head and contains_fix
                          and is_ancestor(scratch, head, deployed))
    match = deployed == head or descendant
    fields = {"env": args.env_name, "deployed_commit": deployed, "main_head": head,
              "read_at_utc": read_at, "match": match, "contains_fix": contains_fix}
    if descendant:
        fields["descendant"] = True
    return int(not match), fields


def main():
    parser = Parser(description=__doc__)
    parser.add_argument("repo_path")
    parser.add_argument("env_name")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--ssh")
    mode.add_argument("--url")
    parser.add_argument("--deployed-path")
    parser.add_argument("--fix-commit")
    parser.add_argument("--accept-descendant", action="store_true")
    try:
        code, fields = check(parser.parse_args())
    except (OSError, ValueError, subprocess.SubprocessError, URLError):
        code, fields = 2, dict.fromkeys(("env", "deployed_commit", "main_head", "read_at_utc", "match", "contains_fix"))
    print(("Deployed commit meets the check.", "Deployed commit differs from the required state.",
           "Could not perform the configured read or resolve its Git evidence.")[code], file=sys.stderr)
    print(json.dumps(redact_stop_report({"check": "live_deploy", "result": ("pass", "fail", "blocked")[code],
                      "timestamp_utc": datetime.now(timezone.utc).isoformat(), **fields})))
    return code


if __name__ == "__main__":
    sys.exit(main())
