"""Pillar 2 (Machine D): Budget, billing-wall failover, and ProgressWatch invariants."""
from __future__ import annotations

from types import SimpleNamespace

from hypothesis import example, given, settings as hyp_settings
from hypothesis import strategies as st

from distr.core.project_cli_backends.progress_watch import ProgressWatch
from distr.core.workflow.billing_guard import is_billing_wall_error, resolve_billing_failover

_KNOWN_PROVIDERS = ["openrouter", "openai", "anthropic", "ollama", "google"]

_PROVIDER_STRATEGY = st.one_of(
    st.sampled_from(_KNOWN_PROVIDERS),
    st.text(alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-", min_size=3, max_size=16),
)

_NOISE_TEXT = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 _-.:/", min_size=0, max_size=30)

_BILLING_ERROR_STRATEGY = st.one_of(
    st.builds(
        lambda pre, tokens, post: f"{pre} 402: This request requires more credits; can only afford {tokens} tokens. {post}",
        _NOISE_TEXT,
        st.integers(min_value=1, max_value=100_000),
        _NOISE_TEXT,
    ),
    st.builds(
        lambda pre, phrase, post: f"{pre} {phrase} {post}",
        _NOISE_TEXT,
        st.sampled_from([
            "HTTP 402 Payment Required",
            "credit balance is too low",
            "insufficient_quota",
            "exceeded your current quota",
            "out of credits",
            "not enough credits",
            '"code": 402',
            "status 402",
        ]),
        _NOISE_TEXT,
    ),
)

_NON_BILLING_ERROR_STRATEGY = st.builds(
    lambda exc_name, path, code, detail: f"{exc_name}: {detail} in {path} (HTTP {code})",
    st.sampled_from(["SyntaxError", "AssertionError", "ValueError", "KeyError", "FileNotFoundError", "RuntimeError"]),
    st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_/.", min_size=3, max_size=24),
    st.sampled_from([400, 401, 403, 404, 429, 500, 502, 503]),
    st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 _-/", min_size=1, max_size=32).filter(
        lambda s: not any(w in s.lower() for w in ("402", "credit", "quota", "billing", "payment", "afford"))
    ),
)


@hyp_settings(max_examples=80, deadline=None)
@given(
    error=_BILLING_ERROR_STRATEGY,
    failed_provider=_PROVIDER_STRATEGY,
    candidates=st.lists(
        st.fixed_dictionaries({
            "provider": _PROVIDER_STRATEGY,
            "model": st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789.-_/", min_size=3, max_size=28),
        }),
        min_size=0,
        max_size=5,
    ),
    allow_fallback=st.booleans(),
)
@example(
    error="402: This request requires more credits, or fewer max_tokens. You requested up to 32768 tokens, but can only afford 4985.",
    failed_provider="openrouter",
    candidates=[{"provider": "ollama", "model": "muse-glimmer"}],
    allow_fallback=True,
)
@example(
    error="HTTP 402 Payment Required",
    failed_provider="openai",
    candidates=[{"provider": "OPENAI", "model": "gpt-5.2"}],
    allow_fallback=True,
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

    has_other = any(c["provider"].strip().lower() != failed_provider.strip().lower() for c in candidates if c["provider"].strip())
    if allow_fallback and has_other:
        assert result["action"] == "failover"
        assert result["target_state"] == "running"
        assert result["next_candidate"]["provider"].strip().lower() != failed_provider.strip().lower()
    else:
        assert result["action"] == "pause_waiting_billing"
        assert result["target_state"] == "waiting_on_billing"
        assert result["next_candidate"] is None


@hyp_settings(max_examples=60, deadline=None)
@given(
    error=_NON_BILLING_ERROR_STRATEGY,
    failed_provider=_PROVIDER_STRATEGY,
)
@example(error="SyntaxError: invalid syntax in app/services/mailer.py", failed_provider="openrouter")
@example(error="AssertionError: expected 200 got 500", failed_provider="openai")
@example(error="Run INCOMPLETE (round_limit).", failed_provider="anthropic")
@example(error="Connection reset by peer", failed_provider="google")
@example(error="FileNotFoundError: missing config.json", failed_provider="ollama")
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
