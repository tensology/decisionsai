import json
from pathlib import Path
import subprocess
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest

from distr.core import antigravity_cli_setup
from distr.core.project_cli_backends import catalog_probe, installed

ROOT = Path(__file__).resolve().parents[2]
OUTPUT = (
    "gemini-4-neon-medium\tGemini Neon (Medium)\n"
    "gemini-future-high\tGemini Future (High)\n"
    "claude-opus-5-5-high\tClaude Opus 5.5 (High)\n"
    "gemini-4-neon-medium\tGemini Neon (Medium)\n"
)


@pytest.fixture(autouse=True)
def clear_cache():
    with catalog_probe._MODEL_RESULT_CACHE_LOCK:
        catalog_probe._MODEL_RESULT_CACHE.clear()
    yield
    with catalog_probe._MODEL_RESULT_CACHE_LOCK:
        catalog_probe._MODEL_RESULT_CACHE.clear()


def test_antigravity_models_are_read_dynamically(monkeypatch):
    monkeypatch.setattr(antigravity_cli_setup, "find_antigravity_cli", lambda: "/bin/agy")
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        return SimpleNamespace(returncode=0, stdout=OUTPUT, stderr="Fetching available models...\n")

    monkeypatch.setattr(catalog_probe.subprocess, "run", run)
    result = catalog_probe.models_for_cli_backend("antigravity", {})
    assert calls == [["/bin/agy", "models"]]
    assert result["source"] == "antigravity-cli"
    assert [(m["id"], m["provider"]) for m in result["models"]] == [
        ("auto", "antigravity"),
        ("gemini-4-neon-medium", "google"),
        ("gemini-future-high", "google"),
        ("claude-opus-5-5-high", "anthropic"),
    ]
    assert result["models"][1]["name"] == "Gemini Neon (Medium)"
    assert all(m["backend_id"] == "antigravity" for m in result["models"])
    assert result["message"] == ""
    status = SimpleNamespace(installed=True, ready=True, state="ready", message="", setup_instructions="")
    assert catalog_probe.backend_truth_contract(status, result)["catalog_verified"] is True
    assert catalog_probe.models_for_cli_backend("agy", {}) == result
    assert len(calls) == 1


@pytest.mark.parametrize("failure", ["missing", "exit", "timeout", "empty"])
def test_antigravity_models_fall_back_to_known_models(monkeypatch, failure):
    monkeypatch.setattr(
        antigravity_cli_setup, "find_antigravity_cli",
        lambda: None if failure == "missing" else "/bin/agy",
    )

    def run(argv, **kwargs):
        assert failure != "missing"
        if failure == "timeout":
            raise subprocess.TimeoutExpired(argv, 25)
        return SimpleNamespace(
            returncode=1 if failure == "exit" else 0,
            stdout="Fetching available models...\n" if failure == "empty" else "",
            stderr="",
        )

    monkeypatch.setattr(catalog_probe.subprocess, "run", run)
    result = catalog_probe.models_for_cli_backend("antigravity", {})
    assert result["source"] == "antigravity-defaults"
    assert result["message"]
    models = {m["id"]: m for m in result["models"]}
    assert models["gemini-4-neon-medium"]["provider"] == "google"
    assert "gemini-4-neon" not in models
    assert "gemini-4-carbon" not in models


@pytest.mark.parametrize("is_installed", [True, False])
def test_antigravity_detection_is_opt_in(monkeypatch, is_installed):
    monkeypatch.setattr(installed, "resolve_harness_binary", lambda harness_id: None)
    monkeypatch.setattr(
        antigravity_cli_setup, "find_antigravity_cli",
        lambda: "/bin/agy" if is_installed else None,
    )
    assert "antigravity" not in {row["id"] for row in installed.detect_harnesses()}
    rows = {row["id"]: row for row in installed.detect_harnesses(include_antigravity=True)}
    assert rows["antigravity"]["installed"] is is_installed


@pytest.mark.parametrize("is_installed", [True, False])
def test_development_dropdown_offers_installed_antigravity_and_saves_model(is_installed):
    playwright = pytest.importorskip("playwright.sync_api")
    catalog = [
        {"id": "auto", "name": "Auto", "provider": "antigravity", "backend_id": "antigravity"},
        *[dict(catalog_probe._antigravity_model_entry("gemini-4-neon-" + level, "Gemini Neon (" + level.title() + ")"), backend_id="antigravity")
          for level in ("low", "medium", "high")],
        dict(catalog_probe._antigravity_model_entry("claude-opus-5-5-high", "Claude Opus 5.5 (High)"), backend_id="antigravity"),
    ]
    saved = []
    requests = []

    with playwright.sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page()

            def handle(route):
                url = urlparse(route.request.url)
                if url.path == "/":
                    route.fulfill(content_type="text/html", body="<html><head></head><body><div id='root'></div></body></html>")
                elif url.path.startswith("/static/"):
                    file = ROOT / "distr/gui/web" / url.path.lstrip("/")
                    route.fulfill(content_type="application/javascript", body=file.read_text())
                elif url.path == "/api/harnesses/installed":
                    requests.append(url.query)
                    rows = [{"id": "pi", "name": "Pi"}]
                    if is_installed and parse_qs(url.query).get("include_antigravity") == ["true"]:
                        rows.append({"id": "antigravity", "name": "Antigravity"})
                    route.fulfill(content_type="application/json", body=json.dumps({"harnesses": rows}))
                else:
                    route.abort()

            page.route("**/*", handle)
            page.goto("http://decisions.test/")
            page.add_script_tag(url="http://decisions.test/static/shared/js/workflow_exec_routing.js")
            page.expose_function("record", lambda kind, value: (saved if kind == "save" else []).append(value))
            initial = page.evaluate("""() => {
                window.kit = window.WorkflowExecRoutingKit.create({
                    api: async (method, path, body) => {
                        if (method === "POST") { await window.record("save", body); return {success: true}; }
                        return {models: window.testCatalog, source: "antigravity-cli", message: ""};
                    }
                });
                document.getElementById("root").innerHTML = kit.workflowExecRouteHtml("wf-global-exec");
                kit.updateWorkflowExecBackendSelects(document.getElementById("root"), []);
                return true;
            }""")
            assert initial
            page.wait_for_function("""() => {
                const s = document.getElementById("wf-global-exec-high-backend");
                return s && Array.from(s.options).some(o => o.value === "pi")
                    && !Array.from(s.options).some(o => o.value === "codex" && !o.disabled);
            }""")
            option = page.locator("#wf-global-exec-high-backend option[value='antigravity']")
            if not is_installed:
                assert option.count() == 0
                return
            assert option.count() == 1
            assert option.text_content() == "Antigravity"
            assert option.is_enabled()
            page.evaluate("""async (catalog) => {
                window.testCatalog = catalog;
                const root = document.getElementById("root");
                const flash = {backend: "pi", model: "auto", model_provider: "openrouter", auto: false};
                await kit.populateWorkflowExecRouting({routing: {
                    low: flash, medium: flash,
                    high: {backend: "antigravity", model: "gemini-4-neon-medium", model_provider: "google", auto: false}
                }}, {}, root);
                await kit.saveWorkflowExecRouting(root, {enabled: true});
            }""", catalog)
            assert saved[-1]["routing"]["high"]["backend"] == "antigravity"
            assert saved[-1]["routing"]["high"]["model"] == "gemini-4-neon-medium"
            assert saved[-1]["routing"]["high"]["model_provider"] == "google"
            assert requests == ["include_antigravity=true"]
            rendered = page.locator("#wf-global-exec-high-model option").evaluate_all(
                "options => options.map(o => [o.value, o.textContent])"
            )
            labels = dict(rendered)
            assert [value for value, _ in rendered].count("auto") == 1
            assert labels["gemini-4-neon-low"] == "Gemini Neon (Low) - scoped, low"
            assert labels["gemini-4-neon-medium"] == "Gemini Neon (Medium) - scoped, standard"
            assert labels["gemini-4-neon-high"] == "Gemini Neon (High) - scoped, high"

        finally:
            browser.close()

