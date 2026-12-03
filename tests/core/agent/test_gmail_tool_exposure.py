"""Tests for Gmail tool exposure and request_tool Gmail routing safeguards."""

from types import SimpleNamespace

import json

from distr.core.agent.services.llm.core_mixin import LLMSharedMixin
from distr.core.agent.services.llm.mixins.ollama_response import OllamaResponseMixin
from distr.core.agent.tools.integrations.tensology_workspace import TensologyWorkspaceTool


class _CoreHarness(LLMSharedMixin):
    def __init__(self) -> None:
        self._model_name = "llama3:8b"
        self._tools = [
            SimpleNamespace(name="request_tool"),
            SimpleNamespace(name="clipboard_action"),
            SimpleNamespace(name="google_workspace"),
            SimpleNamespace(name="tensology_workspace"),
            SimpleNamespace(name="delegated_workflow"),
            SimpleNamespace(name="window_management"),
        ]
        self._tools_dict = {t.name: t for t in self._tools}
        self._sticky_tool_names = set()


class _OllamaHarness(OllamaResponseMixin):
    def __init__(self) -> None:
        self._agent_name = "DecisionsAI"
        self._username = "User"
        self._model_name = "llama3:8b"
        self._tools = []
        self._tools_dict = {
            "google_workspace": SimpleNamespace(name="google_workspace"),
            "tensology_workspace": SimpleNamespace(name="tensology_workspace"),
        }
        self.chat_manager = None
        self._default_template_raw = (
            "Agent {agent_name} for {username}. Model {model_name}.\n"
            "{tools_description}\n"
            "{dropped_files_context}\n"
            "{desktop_path} {documents_path} {downloads_path} {pictures_path} "
            "{music_path} {videos_path} {home_path}"
        )

    def _get_dropped_files_context(self, chat_id=None):
        return ""


class _MailReadTool:
    def __init__(self, name, result):
        self.name = name
        self.result = result
        self.calls = []

    def _run(self, **kwargs):
        self.calls.append(kwargs)
        return self.result


def test_get_filtered_tools_force_exposes_google_workspace_for_gmail_queries(monkeypatch):
    class _Retriever:
        def retrieve(self, _msg, _model):
            return ["request_tool"]

    monkeypatch.setattr(
        "distr.core.agent.tool_retriever.get_tool_retriever",
        lambda: _Retriever(),
    )

    h = _CoreHarness()
    out = h._get_filtered_tools("How many gmail emails do I have from northwind?")
    names = {t.name for t in out}

    assert "request_tool" in names
    assert "google_workspace" in names


def test_get_filtered_tools_routes_explicit_tensology_mail_without_google(monkeypatch):
    class _Retriever:
        def retrieve(self, _msg, _model):
            return ["request_tool"]

    monkeypatch.setattr(
        "distr.core.agent.tool_retriever.get_tool_retriever",
        lambda: _Retriever(),
    )

    h = _CoreHarness()
    out = h._get_filtered_tools("Check my Tensology mail inbox")
    names = {t.name for t in out}

    assert "tensology_workspace" in names
    assert "google_workspace" not in names


def test_mailshot_stays_available_on_a_short_draft_follow_up(monkeypatch):
    retriever = SimpleNamespace(retrieve=lambda *_: ["request_tool"])
    monkeypatch.setattr("distr.core.agent.tool_retriever.get_tool_retriever", lambda: retriever)
    h = _CoreHarness()
    h._messages = [
        {"role": "user", "content": "Can you see the email in Mailshot?"},
        {"role": "assistant", "content": "I found it. Want me to draft a reply?"},
    ]

    tools = h._get_filtered_tools("Yeah, draft polite now.")

    assert tools[0].name == "tensology_workspace"


def test_get_filtered_tools_exposes_both_connected_mailboxes_for_generic_read(monkeypatch):
    class _Retriever:
        def retrieve(self, _msg, _model):
            return ["request_tool"]

    monkeypatch.setattr(
        "distr.core.agent.tool_retriever.get_tool_retriever",
        lambda: _Retriever(),
    )

    names = {t.name for t in _CoreHarness()._get_filtered_tools("Check my mail")}
    assert {"tensology_workspace", "google_workspace"}.issubset(names)


def test_request_tool_executes_both_active_mailboxes_for_generic_read():
    request_tool = SimpleNamespace(name="request_tool")
    tensology = _MailReadTool("tensology_workspace", '{"emails": []}')
    google = _MailReadTool("google_workspace", "Gmail inbox is empty")
    h = _CoreHarness()
    h._tools = [request_tool, tensology, google]
    h._tools_dict = {tool.name: tool for tool in h._tools}
    h._messages = [{"role": "user", "content": "Check my mail"}]
    h.chat_manager = None
    h.event_queue = None

    h._wire_request_tool_callback()
    success, result, injected = request_tool._on_tool_requested("email inbox")

    assert success is True
    assert injected is False
    assert "tensology_workspace" in result
    assert "google_workspace" in result
    assert tensology.calls[0]["action"] == "list_mail"
    assert google.calls[0]["action"] == "check_inbox"


def test_request_tool_reads_complete_latest_mailshot_body():
    request_tool = SimpleNamespace(name="request_tool")
    tensology = _MailReadTool("tensology_workspace", '{"body": "the complete body"}')
    h = _CoreHarness()
    h._tools = [request_tool, tensology]
    h._tools_dict = {tool.name: tool for tool in h._tools}
    h._messages = [{"role": "user", "content": "Fetch the whole body of my latest Mailshot email"}]
    h.chat_manager = None
    h.event_queue = None

    h._wire_request_tool_callback()
    success, result, injected = request_tool._on_tool_requested("Mailshot email body")

    assert success is True
    assert injected is False
    assert "the complete body" in result
    assert tensology.calls == [{
        "action": "read_latest_mail",
        "params": {"folder": "inbox", "include_thread": False},
    }]


def test_request_tool_reads_complete_latest_mailshot_thread():
    request_tool = SimpleNamespace(name="request_tool")
    tensology = _MailReadTool("tensology_workspace", '[{"body": "first"}, {"body": "second"}]')
    h = _CoreHarness()
    h._tools = [request_tool, tensology]
    h._tools_dict = {tool.name: tool for tool in h._tools}
    h._messages = [{"role": "user", "content": "Get the entire latest Mailshot thread"}]
    h.chat_manager = None
    h.event_queue = None

    h._wire_request_tool_callback()
    success, result, _ = request_tool._on_tool_requested("latest Mailshot thread")

    assert success is True
    assert "second" in result
    assert tensology.calls == [{
        "action": "read_latest_mail",
        "params": {"folder": "inbox", "include_thread": True},
    }]


def test_tensology_workspace_read_latest_mail_follows_summary_id(monkeypatch):
    calls = []

    class _Client:
        def get(self, path, params=None):
            calls.append((path, params))
            if path == "mail/messages":
                return {"emails": [{"_id": "mail-2", "subject": "Latest"}], "total": 1}
            return [{"_id": "mail-1", "body": "first"}, {"_id": "mail-2", "body": "second"}]

    monkeypatch.setattr(
        "distr.core.agent.tools.integrations.tensology_workspace.configured_tensology_client",
        lambda source: _Client(),
    )

    result = json.loads(TensologyWorkspaceTool()._run(
        action="read_latest_mail",
        params={"folder": "inbox", "include_thread": True},
    ))

    assert [message["body"] for message in result] == ["first", "second"]
    assert calls == [
        ("mail/messages", {"folder": "inbox", "limit": 1, "page": 1}),
        ("mail/messages/mail-2", {"include_thread": "true"}),
    ]


def test_get_filtered_tools_force_exposes_delegated_workflow_for_remote_email_document_handoff(monkeypatch):
    class _Retriever:
        def retrieve(self, _msg, _model):
            return ["request_tool", "google_workspace"]

    monkeypatch.setattr(
        "distr.core.agent.tool_retriever.get_tool_retriever",
        lambda: _Retriever(),
    )

    h = _CoreHarness()
    out = h._get_filtered_tools(
        "From Telegram, access my email, fetch Julie's latest PDF, scope the changes, and prep it for Codex."
    )
    names = {t.name for t in out}

    assert "google_workspace" in names
    assert "delegated_workflow" in names


def test_get_filtered_tools_force_exposes_delegated_workflow_for_remote_browser_tasks(monkeypatch):
    class _Retriever:
        def retrieve(self, _msg, _model):
            return ["request_tool"]

    monkeypatch.setattr(
        "distr.core.agent.tool_retriever.get_tool_retriever",
        lambda: _Retriever(),
    )

    h = _CoreHarness()
    out = h._get_filtered_tools(
        "From Telegram, open https://example.com in the browser, click the docs link, take a screenshot, and report back."
    )
    names = {t.name for t in out}

    assert "delegated_workflow" in names


def test_get_filtered_tools_preserves_sticky_injected_google_workspace(monkeypatch):
    class _Retriever:
        def retrieve(self, _msg, _model):
            return ["request_tool"]

    monkeypatch.setattr(
        "distr.core.agent.tool_retriever.get_tool_retriever",
        lambda: _Retriever(),
    )

    h = _CoreHarness()
    h._sticky_tool_names.add("google_workspace")

    out = h._get_filtered_tools("hello")
    names = {t.name for t in out}

    assert "request_tool" in names
    assert "google_workspace" in names


def test_get_filtered_tools_retains_multistep_tools_for_terse_follow_ups(monkeypatch):
    class _Retriever:
        def retrieve(self, _msg, _model):
            return ["request_tool"]

    monkeypatch.setattr(
        "distr.core.agent.tool_retriever.get_tool_retriever",
        lambda: _Retriever(),
    )

    h = _CoreHarness()
    first = h._get_filtered_tools(
        "Ingest my clipboard and create the event in Google Calendar."
    )
    retried = h._get_filtered_tools("Try again.")
    insisted = h._get_filtered_tools("Create the fucking event.")

    expected = {"clipboard_action", "google_workspace"}
    assert expected.issubset({tool.name for tool in first})
    assert expected.issubset({tool.name for tool in retried})
    assert expected.issubset({tool.name for tool in insisted})


def test_get_filtered_tools_retains_single_window_tool_for_option_follow_up(monkeypatch):
    class _Retriever:
        def retrieve(self, _msg, _model):
            return ["request_tool"]

    monkeypatch.setattr(
        "distr.core.agent.tool_retriever.get_tool_retriever",
        lambda: _Retriever(),
    )

    harness = _CoreHarness()
    initial = harness._get_filtered_tools(
        "Move Terminal to the third screen at normal size"
    )
    follow_up = harness._get_filtered_tools("First option.")

    assert "window_management" in {tool.name for tool in initial}
    assert "window_management" in {tool.name for tool in follow_up}


def test_intercept_tool_calls_rewrites_gmail_request_tool_to_google_workspace():
    h = _OllamaHarness()
    tool_calls = [{"function": {"name": "request_tool", "arguments": {"text": "gmail"}}}]

    h._intercept_tool_calls(
        tool_calls,
        "count current gmail inbox emails from northwind with django error subject",
    )

    rewritten = tool_calls[0]["function"]
    assert rewritten["name"] == "google_workspace"
    assert rewritten["arguments"]["action"] == "check_inbox"
    query = rewritten["arguments"]["params"]["query"]
    assert "in:inbox" in query
    assert "from:no-reply@northwind.example.com" in query
    assert 'subject:"[Django] ERROR"' in query


def test_intercept_tool_calls_rewrites_tensology_mail_to_tensology_workspace():
    h = _OllamaHarness()
    tool_calls = [{"function": {"name": "request_tool", "arguments": {"text": "mail"}}}]

    h._intercept_tool_calls(tool_calls, "check my Tensology mail inbox")

    rewritten = tool_calls[0]["function"]
    assert rewritten["name"] == "tensology_workspace"
    assert rewritten["arguments"]["action"] == "list_mail"


def test_delete_mailshot_is_exposed_and_keeps_its_mutation_intent(monkeypatch):
    retriever = SimpleNamespace(retrieve=lambda *_: ["request_tool"])
    monkeypatch.setattr("distr.core.agent.tool_retriever.get_tool_retriever", lambda: retriever)
    core = _CoreHarness()
    explicit = core._get_filtered_tools("Delete the newsletter from Mailshot inbox")
    assert {tool.name for tool in explicit} == {"request_tool", "tensology_workspace"}
    follow_up = core._get_filtered_tools("You didn't delete that mail.")
    assert "tensology_workspace" in {tool.name for tool in follow_up}

    ollama = _OllamaHarness()
    calls = [{"function": {"name": "request_tool", "arguments": {"text": "Mailshot"}}}]
    ollama._intercept_tool_calls(calls, "Delete the newsletter from Mailshot inbox")
    assert calls[0]["function"]["name"] == "request_tool"


def test_intercept_tool_calls_checks_both_mailboxes_for_generic_read():
    h = _OllamaHarness()
    tool_calls = [{"function": {"name": "request_tool", "arguments": {"text": "mail"}}}]

    h._intercept_tool_calls(tool_calls, "check my mail")

    assert [call["function"]["name"] for call in tool_calls] == [
        "tensology_workspace",
        "google_workspace",
    ]


def test_ollama_prompt_rebuild_includes_live_developer_context(monkeypatch):
    class _Context:
        def __init__(self, text):
            self.text = text

        def to_prompt_text(self, max_chars=2200):
            return self.text

    current_text = {"value": "Developer Workflow Context\n- Active work: Cursor packet picked up"}

    monkeypatch.setattr(
        "distr.core.developer_context.build_developer_context",
        lambda chat_id=None: _Context(current_text["value"]),
    )
    h = _OllamaHarness()
    h._maybe_rebuild_system_prompt("chat-1", include_tools_description=False)

    assert "Cursor packet picked up" in h.default_template

    current_text["value"] = "Developer Workflow Context\n- Active work: Codex run completed"
    h._maybe_rebuild_system_prompt("chat-1", include_tools_description=False)

    assert "Codex run completed" in h.default_template
    assert "Cursor packet picked up" not in h.default_template
