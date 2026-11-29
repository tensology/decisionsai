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
    print(json.dumps({"check": "ancestry", "result": ("pass", "fail", "blocked")[code],
                      "timestamp_utc": datetime.now(timezone.utc).isoformat(), **fields}))
    return code


if __name__ == "__main__":
    sys.exit(main())
