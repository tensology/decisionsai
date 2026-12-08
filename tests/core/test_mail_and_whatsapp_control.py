"""Tests for Gmail, Mailshot, WhatsApp, spam-learning, and cross-surface routing."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, PropertyMock, patch

from distr.core.agent.services.integrations.google_workspace import GoogleWorkspaceConnector
from distr.core.agent.tool_intents import forced_tool_names_for_text, is_workflow_follow_up
from distr.core.agent.tool_relevance import intent_tool_names
from distr.core.agent.tools.integrations.google_workspace_tool import GoogleWorkspaceTool
from distr.core.agent.tools.integrations.tensology_workspace import TensologyWorkspaceTool
from distr.core.agent.tools.integrations.whatsapp_toolkit import WhatsAppToolkitTool, _approval_is_explicit
from distr.core.agent.tools.system.initiative_attention_tool import InitiativeAttentionTool


def _mock_gws() -> GoogleWorkspaceConnector:
    gws = GoogleWorkspaceConnector.__new__(GoogleWorkspaceConnector)
    gws.access_token = "tok"
    gws.refresh_token = "ref"
    gws.token_expires_at = None
    gws.last_error = None
    gws._ensure_valid_token = lambda: True
    return gws


def test_gmail_delete_uses_trash_endpoint_and_spam_listing_includes_spam_trash():
    gws = _mock_gws()
    calls = []

    def fake_request(method, url, **kwargs):
        calls.append((method, url, kwargs))
        if url.endswith("/trash"):
            return {"id": "msg_1", "labelIds": ["TRASH"]}
        if "q=in:spam" in url:
            return {"messages": [{"id": "spam_1"}]}
        if url.endswith("/messages/spam_1"):
            return {"id": "spam_1", "payload": {"headers": [{"name": "Subject", "value": "Win a prize"}]}}
        return {}

    gws._make_request = fake_request
    assert gws.delete_email("msg_1") is True
    assert calls[0][0] == "POST"
    assert calls[0][1].endswith("/users/me/messages/msg_1/trash")

    spam = gws.list_emails_by_type("spam", max_results=5)
    assert len(spam) == 1
    assert "includeSpamTrash=true" in calls[1][1]


def test_gmail_tool_bulk_trash_spam_archive_read_and_spam_summary():
    gws = _mock_gws()
    gws.delete_email = MagicMock(side_effect=[True, False, True])
    gws.mark_as_spam = MagicMock(return_value=True)
    gws.archive_email = MagicMock(return_value=True)
    gws.mark_as_read = MagicMock(return_value=True)
    gws.get_label_counts = MagicMock(return_value={"INBOX": {"messages_total": 12, "messages_unread": 3}, "SPAM": {"messages_total": 7, "messages_unread": 7}})
    gws.list_emails_by_type = MagicMock(return_value=[{"id": "sp1", "from": "promo@spam.test", "subject": "Buy now"}])

    gws.is_connected = lambda: True
    with patch("distr.core.agent.tools.integrations.google_workspace_tool.GoogleWorkspaceConnector", return_value=gws):
        tool = GoogleWorkspaceTool()
        bulk = tool._run(action="trash_emails", params={"message_ids": ["m1", "m2", "m3"]})
        assert "Moved 2 email(s) to Trash" in bulk
        assert "failed on 1 (m2)" in bulk

        assert "Marked 2/2 email(s) as Spam." == tool._run(action="mark_as_spam", params={"message_ids": ["s1", "s2"]})
        assert "Archived 1/1 email(s)." == tool._run(action="archive_email", params={"message_id": "a1"})
        assert "Marked 1/1 email(s) as read." == tool._run(action="mark_as_read", params={"message_id": "r1"})

        summary = json.loads(tool._run(action="spam_summary", params={"max_results": 5}))
        assert summary["label_counts"]["SPAM"]["messages_total"] == 7
        assert summary["recent_spam"][0]["id"] == "sp1"


def test_mailshot_bulk_delete_and_threaded_reply():
    client = MagicMock()
    client.delete.side_effect = [
        {"id": "ms_1", "bin": True},
        {"id": "ms_2", "bin": False},
    ]
    client.get.return_value = {
        "email": {
            "_id": "ms_10",
            "from": "client@example.com",
            "subject": "Invoice question",
            "messageId": "<abc@example.com>",
        }
    }
    client.post.return_value = {"ok": True, "id": "draft_1"}

    tool = TensologyWorkspaceTool()
    with patch("distr.core.agent.tools.integrations.tensology_workspace.configured_tensology_client", return_value=client):
        blocked = tool._run(action="delete_mails", params={"message_ids": ["ms_1"]}, approved=False)
        assert "Blocked:" in blocked

        bulk = json.loads(tool._run(action="delete_mails", params={"message_ids": ["ms_1", "ms_2"]}, approved=True))
        assert bulk["moved_to_bin"] == ["ms_1"]
        assert bulk["failed"] == [{"id": "ms_2", "error": "bin_not_confirmed"}]
        assert bulk["count"] == 1

        drafted = json.loads(tool._run(action="reply_mail", params={"message_id": "ms_10", "body": "On it."}, approved=False))
        assert drafted["mode"] == "draft"
        assert drafted["to"] == "client@example.com"
        assert drafted["subject"] == "Re: Invoice question"
        assert client.post.call_args.args[0] == "mail/drafts"
        assert client.post.call_args.args[1]["inReplyTo"] == "<abc@example.com>"

        sent = json.loads(tool._run(action="reply_mail", params={"message_id": "ms_10", "body": "On it."}, approved=True))
        assert sent["mode"] == "sent"
        assert client.post.call_args.args[0] == "mail/send"


def test_initiative_attention_learns_spam_and_important_senders(monkeypatch):
    ignore_calls = []
    unignore_calls = []
    focus_calls = []
    monkeypatch.setattr(
        "distr.core.initiative.attention.ignore_client",
        lambda client, label="", note="", whole_domain=False: ignore_calls.append((client, note, whole_domain)) or {"label": client},
    )
    monkeypatch.setattr("distr.core.initiative.attention.waiting_tensions", lambda: [])
    monkeypatch.setattr(
        "distr.core.initiative.attention.unignore_client",
        lambda client: unignore_calls.append(client) or True,
    )
    monkeypatch.setattr(
        "distr.core.initiative.attention.set_focus",
        lambda target, note="": focus_calls.append((target, note)) or {"target": target},
    )

    tool = InitiativeAttentionTool()
    tool._run(action="mark_spam", email="promo@spammer.io", whole_domain=True)
    tool._run(action="unmark_spam", email="sarah@client.io")
    tool._run(action="mark_important", client="Sarah")

    assert ignore_calls == [("promo@spammer.io", "spam", True)]
    assert unignore_calls == ["sarah@client.io"]
    assert focus_calls == [("Sarah", "")]


def test_whatsapp_reply_alias_and_natural_approval_phrases(monkeypatch):
    assert _approval_is_explicit("send the reply")
    assert _approval_is_explicit("go ahead and send")
    assert _approval_is_explicit("ok send")
    assert not _approval_is_explicit("maybe later")

    monkeypatch.setattr(
        "distr.core.agent.tools.integrations.whatsapp_toolkit._resolve_contact",
        lambda query, jid_phone="": ("27821234567", "27821234567@s.whatsapp.net", "John"),
    )
    monkeypatch.setattr(
        "distr.core.kanban.whatsapp_compose_drafts.save_compose_draft",
        lambda **kwargs: {"jid_phone": kwargs["jid_phone"], "text": kwargs["text"]},
    )
    out = json.loads(WhatsAppToolkitTool()._run(action="reply", query="John", text="Be there at 3"))
    assert out["action"] == "draft"
    assert out["approval_token"]


def test_mail_spam_attention_and_whatsapp_routing():
    pressing = intent_tool_names("Is there anything that is pressing that I need to attend to?")
    assert "google_workspace" in pressing
    assert "tensology_workspace" in pressing
    assert "initiative_attention" in pressing
    assert "development_control" in pressing

    spam_q = intent_tool_names("How much spam do I have? Clean up my email.")
    assert "google_workspace" in spam_q
    assert "tensology_workspace" in spam_q
    assert "initiative_attention" in spam_q

    assert "initiative_attention" in forced_tool_names_for_text("What should be ignored and what should not be ignored?")
    assert "initiative_attention" in forced_tool_names_for_text("Mark promo@spam.com as spam")
    assert "whatsapp_toolkit" in forced_tool_names_for_text("Respond to John on WhatsApp")

    for follow_up in ("Delete those", "Trash it", "Mark them as spam", "Send the reply", "Ignore them"):
        assert is_workflow_follow_up(follow_up), follow_up
