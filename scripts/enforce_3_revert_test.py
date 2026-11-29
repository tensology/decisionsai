#!/usr/bin/env python3
"""Run the relevant suite and a reverted-fix check in isolated Git worktrees."""

import argparse
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, timeout=90,
    ).stdout


def is_test(path):
    parts = PurePosixPath(path).parts
    name = parts[-1]
    return name.startswith("test_") or name.endswith("_test.py") or any(
        marker in name for marker in (".test.", ".spec.")
    ) or any(part in {"test", "tests", "__tests__"} for part in parts[:-1])


def is_test_entry_point(path):
    name = PurePosixPath(path).name
    if name.endswith(".py"):
        # Django and pytest discover test modules by name. Support code such
        # as URL fixtures remains part of the checkout but is not run directly.
        return name.startswith("test") or name.endswith("_test.py")
    return is_test(path)


def suite_for(root, touched, pattern):
    if pattern and "{module}" not in pattern:
        raise ValueError
    test_files = [
        path for path in git(root, "ls-files", "-z").split("\0")
        if path and is_test_entry_point(path) and (root / path).is_file()
    ]
    patterns = []
    for item in touched:
        module = PurePosixPath(item).stem
        if pattern:
            patterns.append(re.compile(pattern.replace("{module}", re.escape(module)), re.MULTILINE))
        elif item.endswith(".py") and module != "__init__":
            name = re.escape(module)
            prefix = r"(?:[a-zA-Z_]\w*\.)*"
            patterns.append(re.compile(
                rf"(?:^\s*from\s+\.*{prefix}{name}(?:\.|\s+import\b)|"
                rf"^\s*import[ \t]+[^\n#]*?\b{prefix}{name}\b|"
                rf"^\s*from\s+[^\n]+?\s+import\s+[^\n#]*?\b{name}\b)",
                re.MULTILINE,
            ))
    relevant = []
    for path in test_files:
        text = (root / path).read_text(encoding="utf-8", errors="replace")
        if any(regex.search(text) for regex in patterns):
            relevant.append(path)
    return relevant


def test_exit(worktree, command, tests, temp):
    argv = [arg for token in command for arg in (tests if token == "{tests}" else (token,))]
    env = {**os.environ, "TMPDIR": str(temp), "TEMP": str(temp), "TMP": str(temp)}
    process = subprocess.Popen(
        argv, cwd=worktree, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, start_new_session=True,
    )
    try:
        return process.wait(timeout=900)
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()


def check(args, fields):
    command = shlex.split(args.test_cmd)
    if command.count("{tests}") != 1 or command[0] == "{tests}":
        raise ValueError
    if any(test.startswith("-") for test in args.named_test):
        raise ValueError
    if any(not re.fullmatch(r"[0-9a-fA-F]{7,64}", sha) for sha in (args.base_commit, args.fix_commit)):
        raise ValueError
    repo = Path(args.repo_path).resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="enforce-revert-") as directory:
        temp = Path(directory)
        isolated, fixed, reverted = (temp / name for name in ("repo", "fixed", "reverted"))
        git(temp, "clone", "--quiet", "--shared", "--no-checkout", "--", str(repo), str(isolated))
        base = git(isolated, "rev-parse", "--verify", args.base_commit + "^{commit}").strip()
        fix = git(isolated, "rev-parse", "--verify", args.fix_commit + "^{commit}").strip()
        fields.update(base_commit=base, fix_commit=fix)
        changed = git(isolated, "diff", "--name-only", "--no-renames", "-z", base, fix).split("\0")
        touched = [path for path in changed if path and not is_test(path)]
        fields["touched_modules"] = touched
        git(isolated, "worktree", "add", "--quiet", "--detach", str(fixed), fix)
        relevant = suite_for(fixed, touched, args.import_regex)
        fields.update(relevant_test_files=relevant, suite_total=len(relevant))
        if not relevant:
            return 2
        result = test_exit(fixed, command, relevant, temp)
        if result not in (0, 1):
            return 2
        fields["suite_passed"] = result == 0
        git(isolated, "worktree", "add", "--quiet", "--detach", str(reverted), fix)
        git(reverted, "restore", "--source=" + base, "--staged", "--worktree", "--", *touched)
        for test in dict.fromkeys(args.named_test):
            fixed_result = test_exit(fixed, command, [test], temp)
            if fixed_result not in (0, 1):
                return 2
            if fixed_result == 1:
                continue
            result = test_exit(reverted, command, [test], temp)
            if result not in (0, 1):
                return 2
            if result == 1:
                fields["named_failed_when_reverted"].append(test)
    return int(not (fields["suite_passed"] and fields["named_failed_when_reverted"]))


def main():
    parser = Parser(description=__doc__)
    for arg in ("repo_path", "base_commit", "fix_commit"):
        parser.add_argument(arg)
    parser.add_argument("--test-cmd", required=True)
    parser.add_argument("--named-test", required=True, action="append")
    parser.add_argument("--import-regex")
    fields = {"base_commit": None, "fix_commit": None, "touched_modules": [], "relevant_test_files": [], "suite_passed": None,
              "suite_total": None, "named_failed_when_reverted": []}
    try:
        code = check(parser.parse_args(), fields)
    except (OSError, ValueError, re.error, subprocess.SubprocessError):
        code = 2
    print(("Suite passed and a named test failed on revert.", "The suite or negative-control test failed verification.",
           "Required test evidence was unavailable.")[code], file=sys.stderr)
    print(json.dumps({"check": "revert_test", "result": ("pass", "fail", "blocked")[code],
                      "timestamp_utc": datetime.now(timezone.utc).isoformat(), **fields}))
    return code


if __name__ == "__main__":
    sys.exit(main())
