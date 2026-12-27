"""Pillar 2 (Machine D): Budget, billing-wall failover, and ProgressWatch invariants."""
from __future__ import annotations

from types import SimpleNamespace

from hypothesis import given, settings as hyp_settings
from hypothesis import strategies as st

from distr.core.project_cli_backends.progress_watch import ProgressWatch
from distr.core.workflow.billing_guard import is_billing_wall_error, resolve_billing_failover

_BILLING_ERRORS = [
    "402: This request requires more credits, or fewer max_tokens. You requested up to 32768 tokens, but can only afford 4985.",
    "HTTP 402 Payment Required",
    "Your credit balance is too low to access the API",
    "insufficient_quota: exceeded your current quota",
    "status 402 out of credits",
]

_NON_BILLING_ERRORS = [
    "SyntaxError: invalid syntax in app/services/mailer.py",
    "AssertionError: expected 200 got 500",
    "Run INCOMPLETE (round_limit).",
    "Connection reset by peer",
    "FileNotFoundError: missing config.json",
]

_PROVIDERS = ["openrouter", "openai", "anthropic", "ollama", "google"]


@hyp_settings(max_examples=80, deadline=None)
@given(
    error=st.sampled_from(_BILLING_ERRORS),
    failed_provider=st.sampled_from(_PROVIDERS),
    candidates=st.lists(
        st.fixed_dictionaries({
            "provider": st.sampled_from(_PROVIDERS),
            "model": st.sampled_from(["deepseek-v4.1-flash", "gpt-5.2", "claude-sonnet-5-5", "muse-glimmer"]),
        }),
        min_size=0,
        max_size=5,
    ),
    allow_fallback=st.booleans(),
)
def test_property_billing_wall_never_fails_over_to_same_provider_or_misclassifies(
    error, failed_provider, candidates, allow_fallback,
):
    assert is_billing_wall_error(error) is True
    result = resolve_billing_failover(
        error,
        failed_provider=failed_provider,
        candidates=candidates,
        allow_fallback=allow_fallback,
    )
    assert result["is_billing_wall"] is True
    assert result["action"] in {"failover", "pause_waiting_billing"}
    assert result["alert"]

    has_other = any(c["provider"].lower() != failed_provider.lower() for c in candidates)
    if allow_fallback and has_other:
        assert result["action"] == "failover"
        assert result["target_state"] == "running"
        assert result["next_candidate"]["provider"].lower() != failed_provider.lower()
    else:
        assert result["action"] == "pause_waiting_billing"
        assert result["target_state"] == "waiting_on_billing"
        assert result["next_candidate"] is None


@hyp_settings(max_examples=50, deadline=None)
@given(
    error=st.sampled_from(_NON_BILLING_ERRORS),
    failed_provider=st.sampled_from(_PROVIDERS),
)
def test_property_non_billing_errors_never_trigger_billing_failover(error, failed_provider):
    assert is_billing_wall_error(error) is False
    result = resolve_billing_failover(
        error,
        failed_provider=failed_provider,
        candidates=[{"provider": "ollama", "model": "muse-glimmer"}],
        allow_fallback=True,
    )
    assert result["is_billing_wall"] is False
    assert result["action"] == "standard_error"
    assert result["target_state"] == "failed"


@hyp_settings(max_examples=60, deadline=None)
@given(
    stale_seconds=st.integers(min_value=10, max_value=600),
    elapsed=st.integers(min_value=0, max_value=900),
)
def test_property_progress_watch_stale_timer_fires_iff_elapsed_reaches_limit(stale_seconds, elapsed):
    limits = SimpleNamespace(tool_rounds=40, stale_seconds=stale_seconds, hard_seconds=1800, sources={})
    watch = ProgressWatch(limits, started_at=0.0, snapshot={})
    report = watch.stop(float(elapsed))
    if elapsed >= stale_seconds:
        assert report is not None
        assert report["outcome"] == "INCOMPLETE"
        assert report["run_status"] == "stale"
    else:
        assert report is None
