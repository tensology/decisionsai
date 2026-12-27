"""Pillar 2 (Machine B): Stateful property machine for retry handoff checkpoints."""
from __future__ import annotations

import json

from hypothesis import settings as hyp_settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, rule

from distr.core.work_kernel.checkpoints import (
    _MAX_JSON_BYTES,
    build_incomplete_checkpoint,
    format_checkpoint_resume_prompt,
)

_FAKE_SECRETS = [
    "sk-ant-" + "api03-" + ("A" * 40),
    "ghp_" + "1234567890abcdefghijklmnopqrstuvwxyzABCD",
    "xoxb-" + "1234567890-" + "123456789012-" + "abcdefghijklmnopqrstuvwx",
]


class RetryCheckpointStateMachine(RuleBasedStateMachine):
    """Fuzz multi-attempt incomplete retries and assert checkpoint continuity invariants."""

    def __init__(self):
        super().__init__()
        self.checkpoint: dict | None = None
        self.expected_attempts = 0
        self.seen_files: set[str] = set()
        self.seen_checks: set[str] = set()

    @rule(
        status=st.sampled_from(["failed", "blocked", "round_limit", "stale", "waiting_on_billing"]),
        error_kind=st.sampled_from([
            "Run INCOMPLETE (round_limit).",
            "HTTP 402 insufficient credits",
            "Run INCOMPLETE (stale).",
            "Independent verification blocked completion.",
        ]),
        files=st.lists(
            st.sampled_from([
                "app/services/mailer.py",
                "tests/test_mailer.py",
                "snuza_admin/settings.py",
                "app/api/v3/auth.py",
                "tests/test_api_v3_extras.py",
            ]),
            min_size=0,
            max_size=4,
        ),
        checks=st.lists(
            st.sampled_from([
                "pytest tests/test_mailer.py -q",
                "ruff check app/services/mailer.py",
                "pytest tests/test_website_editor.py -q",
            ]),
            min_size=0,
            max_size=3,
        ),
        inject_secret=st.booleans(),
        partial_text=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 .,:/_-", min_size=0, max_size=200),
    )
    def record_incomplete_attempt(self, status, error_kind, files, checks, inject_secret, partial_text):
        error = error_kind
        output = partial_text
        if inject_secret:
            error = f"{error} token={_FAKE_SECRETS[0]}"
            output = f"{output} key={_FAKE_SECRETS[1]}"

        verification = {
            "status": "passed" if checks else "not_run",
            "checks": [{"check": c, "status": "passed"} for c in checks],
        }
        stop_report = {"run_status": status, "round_count": {"used": 40, "max": 40}} if status == "round_limit" else None

        cp = build_incomplete_checkpoint(
            status=status,
            error=error,
            output_text=output,
            files_changed=files,
            verification=verification,
            stop_report=stop_report,
            prior_checkpoint=self.checkpoint,
        )
        self.expected_attempts += 1
        self.seen_files.update(files)
        self.seen_checks.update(checks)
        self.checkpoint = cp

        # Invariant 1: monotonic attempt counter
        assert cp["attempt_count"] == self.expected_attempts
        # Invariant 2: prior files and passed checks accumulate (not wiped on retry)
        assert self.seen_files.issubset(set(cp["files_touched"]))
        assert self.seen_checks.issubset(set(cp["checks_passed"]))
        # Invariant 3: bounded payload size
        raw_json = json.dumps(cp, ensure_ascii=False)
        assert len(raw_json.encode("utf-8")) <= _MAX_JSON_BYTES
        # Invariant 4: secrets never leak into checkpoint or resume prompt
        resume = format_checkpoint_resume_prompt(cp)
        for secret in _FAKE_SECRETS:
            assert secret not in raw_json
            assert secret not in resume
        # Invariant 5: resume prompt always carries attempt count & directive
        assert f"Previous attempts: {self.expected_attempts}" in resume
        assert "Directive:" in resume

    @rule()
    def simulate_completion_clears_state(self):
        self.checkpoint = None
        self.expected_attempts = 0
        self.seen_files.clear()
        self.seen_checks.clear()


TestRetryCheckpointStateMachine = RetryCheckpointStateMachine.TestCase
TestRetryCheckpointStateMachine.settings = hyp_settings(max_examples=40, stateful_step_count=12, deadline=None)
