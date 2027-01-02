#!/usr/bin/env python3
"""Run the everyday claim-versus-effect harness.

Pre-push is the default: scripted scenarios, a short Hypothesis budget, and the
invariant checker. Nightly raises example counts and enables the slow profile.
Development-cycle tests are not part of this runner.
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

PRE_PUSH_TARGETS = (
    "tests/properties/test_claim_effect_invariants.py",
    "tests/properties/test_claim_effect_everyday.py",
    "tests/properties/test_claim_effect_metamorphic.py",
    "tests/properties/test_claim_effect_stateful.py",
    "tests/properties/test_claim_effect_coverage.py",
)
NIGHTLY_TARGETS = PRE_PUSH_TARGETS + ("tests/properties/test_claim_effect_nightly.py",)

LIVE_PROVIDER_ENV = (
    "OPENAI_API_KEY",
    "OPENROUTER_API_KEY",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "ELEVENLABS_API_KEY",
    "KIE_API_KEY",
)


def choose_python(explicit: str | None) -> str:
    if explicit:
        return explicit
    if os.environ.get("DECISIONS_PYTHON"):
        return os.environ["DECISIONS_PYTHON"]
    if os.path.isfile(DEFAULT_PYTHON) and os.access(DEFAULT_PYTHON, os.X_OK):
        return DEFAULT_PYTHON
    return sys.executable


def offline_env(profile: str) -> dict[str, str]:
    env = os.environ.copy()
    for name in LIVE_PROVIDER_ENV:
        env.pop(name, None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    env["DECISIONS_TEST_MODE"] = "1"
    env["DECISIONS_OFFLINE"] = "1"
    env["DECISIONS_API_BASE"] = "http://127.0.0.1:9"
    env["DECISIONS_AI_SKIP_MODEL_PREFETCH"] = "1"
    env["CLAIM_EFFECT_PROFILE"] = profile
    env["CLAIM_EFFECT_COVERAGE_PATH"] = str(ROOT / ".claim_effect_coverage.json")
    env.setdefault("XAUTHORITY", os.path.expanduser("~/.Xauthority"))
    return env


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=("pre-push", "nightly"), default="pre-push")
    parser.add_argument("--python", help="Python interpreter to use.")
    args = parser.parse_args()

    python = choose_python(args.python)
    env = offline_env(args.profile)
    targets = NIGHTLY_TARGETS if args.profile == "nightly" else PRE_PUSH_TARGETS
    marker = [] if args.profile == "nightly" else ["-m", "not slow"]
    command = [python, "-m", "pytest", *targets, "-q", "--tb=short", "-p", "no:cacheprovider", *marker]
    print(f"Claim-effect profile: {args.profile}", flush=True)
    print(f"Runner interpreter: {python}", flush=True)
    started = time.monotonic()
    result = subprocess.run(command, cwd=ROOT, env=env, stdin=subprocess.DEVNULL)
    elapsed = time.monotonic() - started
    coverage_path = Path(env["CLAIM_EFFECT_COVERAGE_PATH"])
    if coverage_path.is_file():
        sys.path.insert(0, str(ROOT))
        from tests._support.claim_effect.coverage import COVERAGE

        COVERAGE.load(str(coverage_path))
        print("\nEveryday capability coverage:", flush=True)
        print(COVERAGE.as_text(), flush=True)
        coverage_path.unlink(missing_ok=True)
    print(f"Claim-effect suite exited {result.returncode} in {elapsed:.2f}s", flush=True)
    return result.returncode if result.returncode != 0 else 0


if __name__ == "__main__":
    raise SystemExit(main())
