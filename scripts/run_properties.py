#!/usr/bin/env python3
"""Single entry point for the Decisions property/pipeline/ratchet test run.

Runs pytest against tests/properties/, the Plan 30 pipeline modules, and the
live anti-bloat ratchet check. Pass --mutate to follow a passing property run
with the existing mutation harness. Exits non-zero on any failure, empty
selection, or collection error.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PYTHON = "/Users/paul/.virtualenvs/decisions/bin/python"

PROPERTIES_DIR = "tests/properties"
PIPELINE_MODULES = (
    "tests/properties/test_dev_pipeline_plan_to_tickets.py",
    "tests/properties/test_dev_pipeline_chunking_and_lanes_machine.py",
    "tests/properties/test_dev_pipeline_threads_swarms_e2e_machine.py",
    "tests/properties/test_swarm_execution_strategy.py",
)
RATCHET_TEST = "tests/core/test_anti_bloat_ratchet_live.py"
REQUIRED_TARGETS = (PROPERTIES_DIR, *PIPELINE_MODULES, RATCHET_TEST)
PYTEST_TARGETS = (PROPERTIES_DIR, RATCHET_TEST)
PYTEST_RUN_GROUPS = (
    ("Property and pipeline tests", (PROPERTIES_DIR,)),
    ("Live anti-bloat ratchet", (RATCHET_TEST,)),
)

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
LIVE_PROVIDER_ENV = (
    "DECISIONS_TESTS_ALLOW_LIVE_APP",
    "OPENAI_API_KEY",
    "OPENROUTER_API_KEY",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "DEEPSEEK_API_KEY",
    "MISTRAL_API_KEY",
    "GROQ_API_KEY",
    "TOGETHER_API_KEY",
    "FIREWORKS_API_KEY",
    "ELEVENLABS_API_KEY",
    "KIE_API_KEY",
    "DECISIONSAI_INTERNAL_API_TOKEN",
)


def choose_python(explicit: str | None) -> str:
    if explicit:
        return explicit
    configured = os.environ.get("DECISIONS_PYTHON")
    if configured:
        return configured
    if os.path.isfile(DEFAULT_PYTHON) and os.access(DEFAULT_PYTHON, os.X_OK):
        return DEFAULT_PYTHON
    return sys.executable


def offline_env() -> dict[str, str]:
    env = os.environ.copy()
    for name in GIT_LOCAL_ENV:
        env.pop(name, None)
    for name in LIVE_PROVIDER_ENV:
        env.pop(name, None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    env["DECISIONS_TEST_MODE"] = "1"
    env["DECISIONS_OFFLINE"] = "1"
    # Refuse connections to any API server; conftest also points here by default.
    env["DECISIONS_API_BASE"] = "http://127.0.0.1:9"
    env["DECISIONS_AI_SKIP_MODEL_PREFETCH"] = "1"
    return env


def pytest_exit_reason(code: int) -> str:
    return {
        1: "tests failed",
        2: "interrupted / collection error",
        3: "internal pytest error",
        4: "pytest usage error",
        5: "no tests collected (empty selection)",
    }.get(code, f"pytest exited with code {code}")


def collect_and_verify(python: str, env: dict[str, str]) -> int:
    command = [
        python,
        "-m",
        "pytest",
        "--collect-only",
        "-q",
        "-p",
        "no:cacheprovider",
        *PYTEST_TARGETS,
    ]
    result = subprocess.run(command, cwd=ROOT, env=env, stdin=subprocess.DEVNULL, text=True, capture_output=True)
    if result.returncode != 0:
        print(f"Collection failed: {pytest_exit_reason(result.returncode)}.", file=sys.stderr)
        print(result.stdout, file=sys.stderr)
        print(result.stderr, file=sys.stderr)
        return result.returncode if result.returncode != 0 else 1

    node_ids = [line.strip() for line in result.stdout.splitlines() if "::" in line]
    if not node_ids:
        print("Collection returned no tests (empty selection).", file=sys.stderr)
        print(result.stdout, file=sys.stderr)
        return 5
    print(f"Collected {len(node_ids)} test node ids.")
    for target in REQUIRED_TARGETS:
        count = sum(1 for node_id in node_ids if node_id.startswith(target + "::") or node_id.startswith(target + "/"))
        if count == 0:
            print(f"Missing required tests for {target}; refusing to run an empty selection.", file=sys.stderr)
            return 5
        print(f"  {target}: {count} collected")
    return 0


def run_property_tests(python: str, env: dict[str, str]) -> int:
    collected = collect_and_verify(python, env)
    if collected != 0:
        return collected

    # Run the property suite and the live ratchet in separate pytest processes;
    # together they trigger a native interpreter-teardown crash after all tests pass.
    for title, targets in PYTEST_RUN_GROUPS:
        print(f"\n=== {title} ===", flush=True)
        started = time.monotonic()
        result = subprocess.run(
            [
                python,
                "-m",
                "pytest",
                *targets,
                "-q",
                "--tb=short",
                "-p",
                "no:cacheprovider",
            ],
            cwd=ROOT,
            env=env,
            stdin=subprocess.DEVNULL,
        )
        elapsed = time.monotonic() - started
        print(f"=== {title}: exited {result.returncode} ({elapsed:.2f}s) ===", flush=True)
        if result.returncode != 0:
            print(f"{title} failed: {pytest_exit_reason(result.returncode)}.", file=sys.stderr)
            return result.returncode if result.returncode > 0 else 1
    return 0


def run_mutations(python: str, env: dict[str, str]) -> int:
    runner = ROOT / "tests" / "properties" / "mutation" / "run_mutations.py"
    if not runner.is_file():
        print(f"Missing mutation runner: {runner}", file=sys.stderr)
        return 1
    print("\n=== Mutation harness ===", flush=True)
    started = time.monotonic()
    result = subprocess.run(
        [python, "-u", str(runner), "--python", python],
        cwd=ROOT,
        env=env,
        stdin=subprocess.DEVNULL,
    )
    elapsed = time.monotonic() - started
    print(f"=== Mutation harness: exited {result.returncode} ({elapsed:.2f}s) ===", flush=True)
    if result.returncode != 0:
        return result.returncode if result.returncode > 0 else 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--mutate",
        action="store_true",
        help="After the property tests pass, run tests/properties/mutation/run_mutations.py.",
    )
    parser.add_argument("--python", help="Python interpreter to use (default: Decisions virtualenv).")
    args = parser.parse_args()

    python = choose_python(args.python)
    env = offline_env()
    print(f"Runner interpreter: {python}", flush=True)

    code = run_property_tests(python, env)
    if code != 0:
        print(f"Overall: FAIL (property tests exited {code})", flush=True)
        return code

    if args.mutate:
        code = run_mutations(python, env)
        if code != 0:
            print(f"Overall: FAIL (mutation harness exited {code})", flush=True)
            return code

    print("Overall: PASS", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())