"""Regression tests for Gmail query normalization, provider negation routing, and short follow-up tool retention."""

from __future__ import annotations

from types import SimpleNamespace

from distr.core.agent.services.integrations.google_workspace import GoogleWorkspaceConnector
from distr.core.agent.services.llm.core_mixin import LLMSharedMixin
from distr.core.agent.tool_relevance import explicit_mail_providers, intent_tool_names
from distr.core.agent.tools.integrations.google_workspace_tool import (
    GoogleWorkspaceTool,
    _clean_sender_hint,
    _normalize_gmail_query,
)


def test_gmail_sender_hint_ignores_relationships_and_preserves_explicit_query():
    tool = GoogleWorkspaceTool()

    # Relationship phrase ("my father") must NOT inject from:"my father".
    norm_father = tool.normalize_tool_args({
        "action": "check_inbox",
        "params": {},
        "last_user_message": "There's an email in my Gmail account from my father. Can you go pick it up?",
    })
    assert "query" not in norm_father["params"]

    # Explicit query passed by the model must NEVER be overwritten with a sender hint.
    norm_explicit = tool.normalize_tool_args({
        "action": "check_inbox",
        "params": {"query": "in:inbox"},
        "last_user_message": "Find the email from Roland",
    })
    assert norm_explicit["params"]["query"] == "in:inbox"

    # Real person name with blank query still builds a clean sender filter.
    norm_person = tool.normalize_tool_args({
        "action": "check_inbox",
        "params": {},
        "last_user_message": "Check the latest email from Roland please",
    })
    assert norm_person["params"]["query"] == 'in:inbox from:"Roland"'
    assert norm_person["params"]["max_results"] == 1

    assert _clean_sender_hint("my dad") == ""
    assert _clean_sender_hint("my father") == ""
    assert _clean_sender_hint("Roland") == "Roland"


def test_gmail_query_normalization_preserves_operators_and_newer_than():
    # Substring 'new' inside 'newer_than:7d' or 'newsletter' must NOT become is:unread.
    assert _normalize_gmail_query("newer_than:7d") == ("newer_than:7d", None)
    assert _normalize_gmail_query("newsletter") == ("in:inbox newsletter", "newsletter")
    assert _normalize_gmail_query("from:roland@themagicdragon.co.za") == ("from:roland@themagicdragon.co.za", None)
    assert _normalize_gmail_query("") == ("in:inbox", None)
    assert _normalize_gmail_query(None) == ("in:inbox", None)
    assert _normalize_gmail_query("unread") == ("is:unread", None)
    assert _normalize_gmail_query("Roland") == ("in:inbox Roland", "Roland")


def test_gmail_check_inbox_uses_encoded_params_and_falls_back_to_all_mail(monkeypatch):
    calls: list[tuple[str, dict]] = []

    class FakeConnector:
        last_error = None

        def is_connected(self):
            return True

        def check_inbox(self, max_results=10, query="in:inbox"):
            calls.append((query, {"max_results": max_results}))
            if query == "in:inbox Roland":
                return []
            if query == "Roland":
                return [{
                    "id": "msg_archived_1",
                    "from": "Roland <roland@example.com>",
                    "subject": "Archived note",
                    "snippet": "Hello Paul",
                    "date": "Fri, 4 Dec 2026",
                }]
            return []

    tool = GoogleWorkspaceTool()
    monkeypatch.setattr(tool, "_ensure_initialized", lambda: None)
    object.__setattr__(tool, "connector", FakeConnector())

    out = tool._run(action="check_inbox", params={"query": "Roland", "max_results": 5})
    assert "Found 1 email(s):" in out
    assert "Archived note" in out
    assert [q for q, _ in calls] == ["in:inbox Roland", "Roland"]


def test_connector_check_inbox_passes_params_dict(monkeypatch):
    captured: list[dict] = []
    connector = GoogleWorkspaceConnector.__new__(GoogleWorkspaceConnector)
    monkeypatch.setattr(connector, "_ensure_valid_token", lambda: True)
    monkeypatch.setattr(
        connector,
        "_make_request",
        lambda method, url, **kwargs: (captured.append({"method": method, "url": url, "kwargs": kwargs}) or {"messages": []}),
    )

    connector.check_inbox(max_results=7, query='from:"Roland" newer_than:7d')
    assert len(captured) == 1
    assert captured[0]["url"] == "https://gmail.googleapis.com/gmail/v1/users/me/messages"
    assert captured[0]["kwargs"]["params"] == {"maxResults": 7, "q": 'from:"Roland" newer_than:7d'}


def test_mail_intent_routing_honors_gmail_and_negations():
    assert explicit_mail_providers("I'm talking about my Gmail, not my email in MailShot.") == (False, True)
    assert explicit_mail_providers("Check MailShot, not Gmail.") == (True, False)
    assert intent_tool_names("I'm talking about my Gmail, not my email in MailShot.") == ["google_workspace"]
    assert intent_tool_names("check my Gmail inbox") == ["google_workspace"]
    assert intent_tool_names("There's an email in my Gmail account from my father. Can you go pick it up?") == ["google_workspace"]
    assert intent_tool_names("Check my MailShot inbox, not Gmail") == ["tensology_workspace"]


def test_short_followup_retains_google_workspace_tool(monkeypatch):
    class FakeTool:
        def __init__(self, name: str):
            self.name = name

    class FakeRetriever:
        def retrieve(self, query, model_name):
            return ["execute_code"]

    monkeypatch.setattr("distr.core.agent.tool_retriever.get_tool_retriever", lambda: FakeRetriever())

    gw = FakeTool("google_workspace")
    ex = FakeTool("execute_code")

    class DummyOwner(LLMSharedMixin):
        pass

    owner = DummyOwner()
    owner._model_name = "deepseek/deepseek-v4.1-flash"
    owner._tools = [gw, ex]
    owner._tools_dict = {"google_workspace": gw, "execute_code": ex}
    owner._sticky_tool_names = set()
    owner._messages = [
        {"role": "user", "content": "I'm talking about my Gmail, not my email in MailShot."},
        {"role": "assistant", "content": "Give me his name or email address."},
        {"role": "user", "content": "It's Roland."},
    ]

    # Turn 1 pins google_workspace
    tools_turn1 = owner._get_filtered_tools("I'm talking about my Gmail, not my email in MailShot.")
    assert "google_workspace" in [t.name for t in tools_turn1]

    # Short follow-up "It's Roland." retains google_workspace so the model doesn't fall back to execute_code
    tools_turn2 = owner._get_filtered_tools("It's Roland.")
    assert "google_workspace" in [t.name for t in tools_turn2]
