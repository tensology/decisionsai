import os

import pytest

from distr.core.project_cli_backends import catalog_probe


def test_resolve_prefers_path(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: "/x/bin/codex")
    assert catalog_probe.resolve_codex_binary() == "/x/bin/codex"


def test_resolve_falls_back_to_homebrew(monkeypatch, tmp_path):
    monkeypatch.setattr("shutil.which", lambda name: None)
    real_isfile = os.path.isfile
    monkeypatch.setattr(os.path, "isfile", lambda p: p == "/opt/homebrew/bin/codex" or (real_isfile(p) and False))
    monkeypatch.setattr(os, "access", lambda p, mode: p == "/opt/homebrew/bin/codex")
    assert catalog_probe.resolve_codex_binary() == "/opt/homebrew/bin/codex"


def test_missing_codex_gives_plain_message(monkeypatch):
    monkeypatch.setattr(catalog_probe, "resolve_codex_binary", lambda: None)
    models, source, message = catalog_probe.codex_models()
    assert source == "codex-unverified"
    assert message == "Codex CLI not found. Install it with: npm i -g @openai/codex"
    assert [m["id"] for m in models] == ["auto"]


@pytest.mark.parametrize(
    ("config", "source", "has_default", "expected"),
    [
        ('model = "retired"', "codex-app-server", True, "accessible"),
        ('model = "accessible"', "codex-app-server", True, ""),
        ('model = "retired"', "codex-unverified", True, ""),
        ('model = "retired"', "codex-app-server", False, ""),
        ('model = "private"\nmodel_provider = "custom"', "codex-app-server", True, ""),
        ('model = "private"\nprofile = "custom"', "codex-app-server", True, ""),
        ('', "codex-app-server", True, ""),
    ],
)
def test_codex_auto_recovers_only_an_unavailable_configured_default(
    monkeypatch, tmp_path, config, source, has_default, expected,
):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    (tmp_path / "config.toml").write_text(config)
    monkeypatch.setattr(catalog_probe, "models_for_cli_backend", lambda backend: {
        "source": source,
        "models": [{"id": "accessible", "is_default": has_default}],
    })

    assert catalog_probe.codex_automatic_model_override("") == expected


def test_codex_auto_leaves_project_configuration_in_control(monkeypatch, tmp_path):
    project = tmp_path / "project"
    (project / ".codex").mkdir(parents=True)
    (project / ".codex" / "config.toml").write_text('model = "project-default"')
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    (tmp_path / "config.toml").write_text('model = "retired"')

    def unexpected_probe(backend):
        pytest.fail("Should preserve project-specific Codex configuration.")

    monkeypatch.setattr(catalog_probe, "models_for_cli_backend", unexpected_probe)
    assert catalog_probe.codex_automatic_model_override(str(project / "nested")) == ""
