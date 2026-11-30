"""Checker escalation consumes observed diff stats, without invoking git mutation."""
import subprocess

import pytest

from distr.core.project_cli_backends import model_policy


@pytest.mark.parametrize("diff,provider,lines,risk", [
    ("301\t0\twidget.py\0", "openai", 301, False),
    ("1\t1\tbilling/models.py\0", "openai", 2, True),
    ("-\t-\tasset.bin\0", "openai", 0, True),
    ("1\t0\twidget.py\0", "ollama", 1, False),
])
def test_actual_diff_overrides_declared_scope(tmp_path, monkeypatch, diff, provider, lines, risk):
    monkeypatch.setattr(model_policy, "_RETIRED_MODELS", set())
    monkeypatch.setenv("HOME", str(tmp_path))
    calls = []
    def run(argv, **kwargs):
        calls.append(argv)
        assert argv[3:7] == ["diff", "--no-renames", "--numstat", "-z"]
        return subprocess.CompletedProcess(argv, 0, diff, "")
    monkeypatch.setattr(model_policy.subprocess, "run", run)
    result = model_policy.select_checker_model({}, diff_lines=0, high_risk_path=False,
        worker_provider="google", repo_path="/synthetic/repo", base_commit="a" * 40, head_commit="b" * 40)
    assert result["model_provider"] == provider
    assert result["scope_evidence"]["diff_lines"] == lines
    assert result["scope_evidence"]["high_risk_path"] is risk
    assert len(calls) == 1


def test_unknown_or_missing_commits_cannot_be_classified_as_low_risk():
    with pytest.raises(ValueError, match="exact"):
        model_policy.select_checker_model({}, repo_path="/synthetic", base_commit="HEAD", head_commit=None)
