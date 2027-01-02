#!/usr/bin/env python3
"""Flag thin handover implementations before they land.

Checks a git diff (default: working tree + index vs HEAD) for:
- new functions with no non-test caller
- new environment flags or CLI hooks that nothing in production reads
- tests that only assert existence (source text, hasattr, or import)

Exit 0 when clean, 1 when findings exist, 2 on usage/git errors.
"""

from __future__ import annotations

import argparse
import ast
import os
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
ENV_RE = re.compile(
    r"""(?:os\.environ(?:\.get)?|os\.getenv)\(\s*['"]([A-Z][A-Z0-9_]+)['"]"""
)
ADD_ARGUMENT_RE = re.compile(r"""add_argument\(\s*['"](-{1,2}[A-Za-z0-9][\w-]*)['"]""")
EXISTENCE_TEST_RE = re.compile(
    r"""(?x)
    \.read_text\(
    | \bhasattr\(
    | \bassert\s+hasattr\(
    | Path\([^)]+\)\.read_text\(
    | inspect\.getsource
    """
)
BEHAVIOR_CALL_RE = re.compile(
    r"""(?x)
    \b(?:complete_run|ingest|start_workflow_run|continue_waiting_step
    |_cleanup_orphaned_runs_on_startup|finalize_automation_subagent_from_agent
    |check_worker_heartbeats|classify)\s*\(
    """
)


def _git(args: list[str]) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or "git failed")
    return proc.stdout


def changed_python_files(base: str) -> list[Path]:
    names = set()
    for args in (
        ["diff", "--name-only", base],
        ["diff", "--name-only", "--cached", base],
        ["ls-files", "--others", "--exclude-standard"],
    ):
        try:
            names.update(line.strip() for line in _git(args).splitlines() if line.strip())
        except RuntimeError:
            continue
    return [REPO_ROOT / name for name in sorted(names) if name.endswith(".py")]


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def new_functions(path: Path, base: str) -> list[str]:
    """Return function names added in ``path`` relative to ``base``."""
    rel = str(path.relative_to(REPO_ROOT))
    try:
        old = _git(["show", f"{base}:{rel}"])
    except RuntimeError:
        old = ""
    new = _read(path)
    def names(src: str) -> set[str]:
        try:
            tree = ast.parse(src)
        except SyntaxError:
            return set()
        found: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                found.add(node.name)
        return found
    return sorted(names(new) - names(old))


def production_callers(symbol: str, defining: Path) -> list[str]:
    hits: list[str] = []
    for root in (REPO_ROOT / "distr", REPO_ROOT / "scripts"):
        if not root.exists():
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in {"__pycache__", ".git"}]
            for filename in filenames:
                if not filename.endswith(".py"):
                    continue
                candidate = Path(dirpath) / filename
                if candidate.resolve() == defining.resolve():
                    continue
                text = _read(candidate)
                if re.search(rf"\b{re.escape(symbol)}\s*\(", text):
                    hits.append(str(candidate.relative_to(REPO_ROOT)))
    return hits


def env_or_cli_unused(path: Path, base: str) -> list[str]:
    rel = str(path.relative_to(REPO_ROOT))
    try:
        old = _git(["show", f"{base}:{rel}"])
    except RuntimeError:
        old = ""
    new = _read(path)
    findings: list[str] = []
    old_flags = set(ENV_RE.findall(old)) | set(ADD_ARGUMENT_RE.findall(old))
    new_flags = set(ENV_RE.findall(new)) | set(ADD_ARGUMENT_RE.findall(new))
    for flag in sorted(new_flags - old_flags):
        readers = []
        needle = flag.lstrip("-")
        for root in (REPO_ROOT / "distr", REPO_ROOT / "scripts"):
            if not root.exists():
                continue
            for dirpath, _, filenames in os.walk(root):
                for filename in filenames:
                    if not filename.endswith(".py"):
                        continue
                    candidate = Path(dirpath) / filename
                    if candidate.resolve() == path.resolve():
                        continue
                    if needle in _read(candidate) or flag in _read(candidate):
                        readers.append(str(candidate.relative_to(REPO_ROOT)))
        if not readers:
            findings.append(f"{rel}: new flag/hook {flag} has no non-defining production reader")
    return findings


def existence_only_tests(path: Path) -> list[str]:
    if "tests/" not in str(path).replace("\\", "/"):
        return []
    text = _read(path)
    if not EXISTENCE_TEST_RE.search(text):
        return []
    if BEHAVIOR_CALL_RE.search(text):
        return []
    # Source-string or hasattr asserts with no product entry-point call.
    if "assert" in text and ("read_text(" in text or "hasattr(" in text):
        try:
            label = str(path.relative_to(REPO_ROOT))
        except ValueError:
            label = str(path)
        return [f"{label}: existence-only asserts without a behavior entry point"]
    return []


def collect_findings(base: str) -> list[str]:
    findings: list[str] = []
    for path in changed_python_files(base):
        if not path.is_file():
            continue
        rel = str(path.relative_to(REPO_ROOT)).replace("\\", "/")
        if rel.startswith("distr/") or rel.startswith("scripts/"):
            for name in new_functions(path, base):
                if name.startswith("_"):
                    continue
                if not production_callers(name, path):
                    findings.append(f"{rel}: new function {name}() has no non-test caller")
            findings.extend(env_or_cli_unused(path, base))
        findings.extend(existence_only_tests(path))
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="HEAD", help="Git revision to diff against")
    args = parser.parse_args(argv)
    try:
        findings = collect_findings(args.base)
    except Exception as exc:
        print(f"handover checker failed: {exc}", file=sys.stderr)
        return 2
    if not findings:
        print("handover checker: no thin-implementation findings")
        return 0
    print("handover checker findings:")
    for item in findings:
        print(f"- {item}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
