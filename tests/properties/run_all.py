#!/usr/bin/env python3
"""Run the Decisions property tests, and optionally the mutation harness."""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

GIT_LOCAL_ENV = (
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_CONFIG",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
    "GIT_OBJECT_DIRECTORY",
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_IMPLICIT_WORK_TREE",
    "GIT_GRAFT_FILE",
    "GIT_INDEX_FILE",
    "GIT_NO_REPLACE_OBJECTS",
    "GIT_REPLACE_REF_BASE",
    "GIT_PREFIX",
    "GIT_SHALLOW_FILE",
    "GIT_COMMON_DIR",
)


def choose_python(explicit: str | None) -> str:
    if explicit:
        return explicit
    if os.environ.get("DECISIONS_PYTHON"):
        return os.environ["DECISIONS_PYTHON"]
    if sys.prefix != sys.base_prefix:
        return sys.executable
    for candidate in (
        ROOT / ".venv" / "bin" / "python",
        ROOT / "venv" / "bin" / "python",
        Path.home() / ".virtualenvs" / "decisions" / "bin" / "python",
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return sys.executable


def run_step(title: str, command: list[str], env: dict[str, str]) -> tuple[str, float]:
    print(f"\n=== {title} ===", flush=True)
    start = time.monotonic()
    try:
        result = subprocess.run(command, cwd=ROOT, env=env, stdin=subprocess.DEVNULL)
        status = "PASS" if result.returncode == 0 else "FAIL"
        if result.returncode != 0:
            print(f"{title} exited with code {result.returncode}.", file=sys.stderr, flush=True)
    except OSError as exc:
        print(f"Could not start {title}: {exc}", file=sys.stderr, flush=True)
        status = "FAIL"
    elapsed = time.monotonic() - start
    print(f"=== {title}: {status} ({elapsed:.2f}s) ===", flush=True)
    return status, elapsed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--mutations",
        action="store_true",
        help="Also run the mutation harness after the property tests pass.",
    )
    parser.add_argument("--python", help="Python interpreter to use (default: Decisions virtualenv).")
    args = parser.parse_args()

    python = choose_python(args.python)
    env = os.environ.copy()
    # Tests create their own temporary Git repositories. Do not pass through
    # repository-specific variables that Git sets when it runs a hook.
    for name in GIT_LOCAL_ENV:
        env.pop(name, None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUNBUFFERED"] = "1"

    results: list[tuple[str, str, float | None]] = []
    started = time.monotonic()
    interrupted = False
    try:
        status, elapsed = run_step(
            "Property tests",
            [python, "-m", "pytest", "tests/properties", "-q", "--tb=short", "-p", "no:cacheprovider"],
            env,
        )
        results.append(("Property tests", status, elapsed))
        if args.mutations:
            if status == "PASS":
                mstatus, melapsed = run_step(
                    "Mutation harness",
                    [python, "-u", str(ROOT / "tests" / "properties" / "mutation" / "run_mutations.py"), "--python", python],
                    env,
                )
                results.append(("Mutation harness", mstatus, melapsed))
            else:
                results.append(("Mutation harness", "SKIPPED", None))
    except KeyboardInterrupt:
        interrupted = True
        print("\nInterrupted.", file=sys.stderr, flush=True)

    print("\n=== Summary ===")
    for title, status, elapsed in results:
        timing = f" ({elapsed:.2f}s)" if elapsed is not None else ""
        print(f"{status:7}  {title}{timing}")
    ok = not interrupted and bool(results) and all(status == "PASS" for _, status, _ in results)
    print(f"Overall: {'PASS' if ok else 'FAIL'} ({time.monotonic() - started:.2f}s)", flush=True)
    if interrupted:
        return 130
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
