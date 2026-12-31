"""Plan chat real planning tools: loop, compact persisted cards, review guard, decode rules."""
import json
import sys
from types import SimpleNamespace

import pytest

from distr.core.db import Chat
from distr.core.planning import conversation as c, plan_tools, planning_tools
from tests.core.test_plan_conversation import store  # noqa: F401  (fixture)


def sequence(monkeypatch, values):
    calls = []
    values = list(values)

    def stream(provider, model, messages, settings):
        calls.append((provider, model, messages))
        value = values[min(len(calls) - 1, len(values) - 1)]
        yield value if isinstance(value, str) else json.dumps(value)

    monkeypatch.setattr(c.llm_factory, "create_stream", stream)
    return calls


def send(**kw):
    return c.send_message(1, message="Inspect the plan", provider="openai", model_name="chosen", **kw)


def raw_result():
    return {"ok": True, "summary": "3 sections read.", "items": [{"id": 1, "content": "raw item"}],
            "requirements": ["FR-1"], "board": {"id": 9}, "raw_blob": "x" * 50}


def test_tool_loop_executes_real_tool_persists_compact_card_and_keeps_it_with_follow_up_edit(store, monkeypatch):
    monkeypatch.setitem(plan_tools.DISPATCH, "plan_snapshot",
                        lambda project_folder=None, **kw: {**raw_result(), "arguments_seen": kw})
    calls = sequence(monkeypatch, [
        {"reply": "", "edits": [], "tools": [{"tool": "plan_snapshot", "arguments": {"reason": "check"}}]},
        {"reply": "Updated after reading the plan.", "edits": [{
            "tool": "update_document", "id": 1, "item_type": "prd", "title": "Requirements",
            "content": "New", "content_format": "markdown", "expected_revision": 1}]},
    ])
    result = send()
    assert result["status"] == "complete"
    assert len(calls) == 2
    assert "Planning tool results" in calls[1][2][-1]["content"] and "raw_blob" in calls[1][2][-1]["content"]
    cards = result["messages"][-1]["tool_calls"]
    assert [card.get("kind") for card in cards] == ["planning_tool", None]
    plan_card = cards[0]
    assert set(plan_card) == set(planning_tools.CARD_KEYS)
    assert plan_card["tool"] == "plan_snapshot" and plan_card["title"] == "Plan snapshot"
    assert plan_card["ok"] is True and plan_card["status"] == "ok"
    assert plan_card["summary"] == "3 sections read." and isinstance(plan_card["duration_ms"], int)
    assert plan_card["arguments"] == {"reason": "check"}
    assert cards[1]["tool"] == "update_document" and cards[1]["status"] == "applied"
    persisted = json.dumps(result)
    for leaked in ("raw_blob", '"items"', '"requirements"', '"board"'):
        assert leaked not in json.dumps(plan_card)
        assert leaked not in persisted


def test_large_raw_tool_result_is_dropped_before_size_check_and_not_persisted_on_error(store, monkeypatch):
    monkeypatch.setitem(plan_tools.DISPATCH, "plan_snapshot",
                        lambda project_folder=None, **kw: {"ok": True, "summary": "Huge", "raw_blob": "x" * 200000})
    calls = sequence(monkeypatch, [
        {"reply": "", "edits": [], "tools": [{"tool": "plan_snapshot", "arguments": {}}]},
        {"reply": "Should not be called", "edits": []},
    ])
    result = send()
    assert result["status"] == "error"
    assert "safe chat limit" in result["messages"][-1]["content"]
    assert len(calls) == 1
    card = result["messages"][-1]["tool_calls"][0]
    assert set(card) == set(planning_tools.CARD_KEYS) and "raw_blob" not in json.dumps(result)
    assert card["ok"] is True


def test_director_read_only_review_turn_never_executes_planning_tools(store, monkeypatch):
    from distr.core.planning import cutroom_director
    executed = []
    monkeypatch.setitem(plan_tools.DISPATCH, "plan_snapshot",
                        lambda **kw: executed.append(kw) or raw_result())
    monkeypatch.setattr(cutroom_director, "review_request", lambda message: True)
    monkeypatch.setattr(cutroom_director, "chat_context", lambda *args: {})
    sequence(monkeypatch, [{"reply": "Direction only.", "edits": [],
                            "tools": [{"tool": "plan_snapshot", "arguments": {}}]}])
    result = c.send_message(1, message="[Cutroom context: {}] review the pacing", provider="openai",
                            model_name="chosen")
    assert executed == []
    assert result["status"] == "complete"
    assert result["messages"][-1]["tool_calls"] == []
    assert "Review only." in result["messages"][-1]["content"]


def test_decode_rejects_tools_mixed_with_tasks_edits_or_questions(store):
    tool = {"tool": "plan_snapshot", "arguments": {}}
    assert c._decode('{"reply":"","edits":[],"tools":[{"tool":"plan_snapshot","arguments":{}}]}', {})["tools"] == [tool]
    with pytest.raises(ValueError, match="combined"):
        c._decode('{"reply":"x","edits":[{"item_type":"prd","title":"t","content":"c","content_format":"markdown"}],'
                  '"tools":[{"tool":"plan_snapshot","arguments":{}}]}', {})
    with pytest.raises(ValueError, match="combined"):
        c._decode('{"reply":"x","edits":[],"tasks":[{"key":"k"}],"tools":[{"tool":"plan_snapshot","arguments":{}}]}', {})
    with pytest.raises(ValueError, match="combined"):
        c._decode('{"reply":"x","edits":[],"questions":["Why?"],"tools":[{"tool":"plan_snapshot","arguments":{}}]}', {})
    with pytest.raises(ValueError, match="Unknown planning tool"):
        c._decode('{"reply":"x","edits":[],"tools":[{"tool":"nope","arguments":{}}]}', {})
    with pytest.raises(ValueError, match="Build"):
        c._decode('{"reply":"x","edits":[],"tools":[{"tool":"plan_snapshot","arguments":{}}]}', {}, build=True)


def test_planning_tool_cards_never_merge_raw_result_keys(store):
    card = planning_tools.run_tool("plan_snapshot", {"reason": "read"}, project_folder=None,
                                   dispatch={"plan_snapshot": lambda project_folder=None, **kw: raw_result()})
    assert "raw_blob" in card["result"]
    cards, results = planning_tools.pop_results([card])
    assert results[0]["raw_blob"] == "x" * 50
    assert set(cards[0]) == set(planning_tools.CARD_KEYS)
    assert not ({"items", "requirements", "board", "raw_blob", "result"} & set(cards[0]))
    failed = planning_tools.run_tool("plan_snapshot", {}, dispatch={})
    card = planning_tools.pop_results([failed])[0][0]
    assert card["ok"] is False and card["status"] == "error" and set(card) == set(planning_tools.CARD_KEYS)
