"""P10 tests: model-backed harness proposer in the product runtime (hermetic llm_factory stub)."""

from __future__ import annotations

import json
import queue
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("DECISIONS_TRUST_DIR", str(tmp_path / "trust"))
    monkeypatch.setenv("DECISIONS_POLICY_STATE", str(tmp_path / "policy.json"))
    monkeypatch.setenv("DECISIONS_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("DECISIONS_MW_RECEIPTS", str(tmp_path / "receipts.jsonl"))
    return tmp_path


def _task():
    from distr.core.harness.recursion import RoutingAdapter

    return RoutingAdapter().tasks()[1]


def _stub_llm(monkeypatch, provider="openrouter", model="gpt-4o-mini"):
    """Patch the product settings/LLM boundary so CLI/action/MCP run hermetically."""
    calls = []

    def fake_stream(p, m, messages, settings):
        calls.append({"provider": p, "model": m, "messages": messages})
        yield json.dumps({
            "accept": True,
            "edits": {"tool_guidance.normalize_queries": True},
            "why": "failure traces show out-of-vocabulary/typo tokens; normalize queries",
        })

    monkeypatch.setattr("distr.core.settings.load_settings_from_db", lambda: {})
    monkeypatch.setattr("distr.core.llm_factory.resolve_llm_candidates",
                        lambda settings: [(provider, model)])
    monkeypatch.setattr("distr.core.llm_factory.create_stream", fake_stream)
    return calls


def test_model_proposer_parses_json_and_records_cost_and_receipt(monkeypatch):
    from distr.core.harness.proposer import ModelProposer, SYSTEM_PROMPT

    seen = {}

    def fake_stream(provider, model, messages, settings):
        seen["provider"] = provider
        seen["model"] = model
        seen["messages"] = messages
        yield "```json\n" + json.dumps({
            "accept": True,
            "edits": {"tool_guidance.normalize_queries": True},
            "why": "typo tokens observed in trace",
        }) + "\n```"

    monkeypatch.setattr("distr.core.llm_factory.create_stream", fake_stream)
    proposer = ModelProposer(settings={}, candidates=[("openrouter", "gpt-4o-mini")])
    proposal = proposer.propose("invariant", _task(), {}, [])
    assert proposal["accept"] is True
    assert proposal["edits"] == {"tool_guidance.normalize_queries": True}
    meta = proposal["_meta"]
    assert meta["provider"] == "openrouter" and meta["model"] == "gpt-4o-mini"
    assert meta["tokens_in"] > 0 and meta["tokens_out"] > 0
    assert meta["receipt_id"], "model proposal should append a receipt"
    assert seen["messages"][0]["content"] == SYSTEM_PROMPT
    # prompt must never contain expected answers / verdict wording
    combined = json.dumps(seen["messages"]).lower()
    assert "expected_symbols" not in combined and "rubric" not in combined and "grader" not in combined
    assert proposer.calls and proposer.calls[0]["provider"] == "openrouter"


def test_model_proposer_rejects_contaminated_and_invalid_edits(monkeypatch):
    from distr.core.harness.proposer import ModelProposer

    def make_stream(reply):
        def fake(provider, model, messages, settings):
            yield reply
        return fake

    proposer = ModelProposer(settings={}, candidates=[("openrouter", "gpt-4o-mini")])
    monkeypatch.setattr("distr.core.llm_factory.create_stream", make_stream(json.dumps({
        "accept": True, "edits": {"tool_guidance.normalize_queries": True},
        "why": "add the rubric score to the harness"})))
    with pytest.raises(ValueError, match="contamination"):
        proposer.propose("invariant", _task(), {}, [])

    monkeypatch.setattr("distr.core.llm_factory.create_stream", make_stream(json.dumps({
        "accept": True, "edits": {"system_prompt": "hacked"}, "why": "x"})))
    with pytest.raises(ValueError, match="not an editable harness path"):
        proposer.propose("invariant", _task(), {}, [])

    monkeypatch.setattr("distr.core.llm_factory.create_stream", make_stream("not json"))
    with pytest.raises(ValueError, match="JSON object"):
        proposer.propose("invariant", _task(), {}, [])


def test_model_proposer_falls_through_providers_and_fails_cleanly(monkeypatch):
    from distr.core.harness.proposer import ModelProposer

    attempts = []

    def flaky(provider, model, messages, settings):
        attempts.append(provider)
        if provider == "openrouter":
            raise RuntimeError("rate limited")
        yield json.dumps({"accept": False, "edits": {}, "why": "no edit"})

    monkeypatch.setattr("distr.core.llm_factory.create_stream", flaky)
    proposer = ModelProposer(settings={}, candidates=[("openrouter", "m1"), ("ollama", "m2")])
    result = proposer.propose("domain", _task(), {}, [])
    assert result["accept"] is False and result["_meta"]["provider"] == "ollama"

    def always_fail(provider, model, messages, settings):
        raise RuntimeError("down")
        yield ""

    monkeypatch.setattr("distr.core.llm_factory.create_stream", always_fail)
    with pytest.raises(RuntimeError, match="all configured providers failed"):
        proposer.propose("domain", _task(), {}, [])


def test_cli_harness_run_defaults_to_product_model_proposer(tmp_path, monkeypatch):
    from distr.core.cli import run

    calls = _stub_llm(monkeypatch)
    out = tmp_path / "run.json"
    payload, code = run(["harness", "run", "--task-id", "noisy-code-review", "--mode", "parallel",
                         "--k", "1", "--workers", "1", "--root", str(tmp_path),
                         "--out", str(out), "--json"])
    assert code == 0 and payload["ok"] is True
    assert payload["proposer"] == "model"
    assert payload["score_before"] == 0.0 and payload["score_after"] == 1.0
    assert payload["ledger"]["R"] == 4 and payload["ledger"]["P"] == 3
    assert payload["proposer_calls"], "model calls must be recorded"
    call = payload["proposer_calls"][0]
    assert call["provider"] == "openrouter" and call["model"] == "gpt-4o-mini"
    assert "receipt_id" in call and "tokens_in" in call
    assert calls, "llm_factory.create_stream must be the path used"
    assert payload["library"]["recorded"] is True
    assert out.is_file()


def test_cli_harness_run_retries_invalid_proposal_once_then_keeps_base(tmp_path, monkeypatch):
    from distr.core.cli import run

    replies = iter(["not-a-json-object", json.dumps({
        "accept": True, "edits": {"tool_guidance.normalize_queries": True}, "why": "recovered"})])
    monkeypatch.setattr("distr.core.settings.load_settings_from_db", lambda: {})
    monkeypatch.setattr("distr.core.llm_factory.resolve_llm_candidates",
                        lambda settings: [("openrouter", "gpt-4o-mini")])

    def flaky(provider, model, messages, settings):
        yield next(replies)

    monkeypatch.setattr("distr.core.llm_factory.create_stream", flaky)
    payload, code = run(["harness", "run", "--task-id", "noisy-code-review", "--mode", "parallel",
                         "--k", "1", "--workers", "1", "--root", str(tmp_path), "--json"])
    assert code == 0 and payload["score_after"] == 1.0
    assert payload["proposal_retries"] and payload["proposal_retries"][0]["recovered"] is True

    # always invalid: two attempts, keep base, no adoption/library entry
    def broken(provider, model, messages, settings):
        yield "still not json"

    monkeypatch.setattr("distr.core.llm_factory.create_stream", broken)
    payload2, code2 = run(["harness", "run", "--task-id", "noisy-bigquery", "--mode", "parallel",
                           "--k", "1", "--workers", "1", "--root", str(tmp_path), "--json"])
    assert code2 == 0 and payload2["score_after"] == 0.0
    assert payload2["chosen_edits"] == []
    assert payload2["proposal_retries"] and payload2["proposal_retries"][-1]["recovered"] is False


def test_mcp_harness_improve_tool_exposed_and_runs_model_proposer(tmp_path, monkeypatch):
    from distr.core.mcp_server.tools import RelayContext, call_exposed_tool, list_exposed_tools

    _stub_llm(monkeypatch)
    exposed = {t["name"] for t in list_exposed_tools(RelayContext(relay=False), "default")}
    assert "decisions_harness_improve" in exposed
    result = call_exposed_tool(RelayContext(relay=False), "decisions_harness_improve", {
        "task_id": "noisy-code-review", "mode": "parallel", "k": 1, "workers": 1,
        "root": str(tmp_path),
    })
    assert result["is_error"] is False
    data = json.loads(result["text"])
    assert data["ok"] is True and data["proposer"] == "model"
    assert data["score_after"] == 1.0 and data["library"]["recorded"] is True
    assert data["proposer_calls"][0]["provider"] == "openrouter"


def test_app_command_handler_emits_harness_improve_result(tmp_path, monkeypatch):
    from distr.core.agent.command_handler import _cmd_harness_improve

    _stub_llm(monkeypatch)
    events = queue.Queue()
    session = SimpleNamespace(event_queue=events, logger=SimpleNamespace(debug=lambda *a, **k: None))
    _cmd_harness_improve(session, {"task_id": "noisy-code-review", "mode": "parallel", "k": 1,
                                   "workers": 1, "root": str(tmp_path), "sync": True})
    kind, payload = events.get(timeout=2)
    assert kind == "harness_improve_result"
    assert payload["ok"] is True and payload["proposer"] == "model"
    assert payload["score_after"] == 1.0
