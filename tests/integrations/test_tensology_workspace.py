import json
import asyncio
import io
from urllib.error import HTTPError
from unittest.mock import MagicMock, patch

from distr.core.agent.tools.integrations.tensology_workspace import TensologyWorkspaceTool
from distr.core.tensology_client import (
    TensologyClient,
    TensologyApiError,
    _create_tensology_thread,
    _execution_skill_ids,
    process_tensology_discussion_context,
    process_tensology_discussion_assessments,
    process_tensology_approved_tickets,
    send_tensology_heartbeat,
    _remote_execution_status,
    _tensology_execution_receipt,
)
from distr.gui.web.server import _tensology_heartbeat_loop


def test_tensology_client_sends_scoped_headers_and_unwraps_data():
    response = MagicMock()
    response.__enter__.return_value = response
    response.status = 200
    response.read.return_value = json.dumps({"data": {"mail": True}, "error": None}).encode()
    client = TensologyClient("https://example.test", "tns_decisionsai_secret")

    with patch("urllib.request.urlopen", return_value=response) as urlopen:
        assert client.get("capabilities") == {"mail": True}

    request = urlopen.call_args.args[0]
    assert request.full_url == "https://example.test/api/integrations/v1/capabilities"
    assert request.get_header("Authorization") == "Bearer tns_decisionsai_secret"


def test_tensology_heartbeat_authenticates_once_before_waiting():
    project_operations = []
    with (
        patch("distr.core.tensology_client.send_tensology_heartbeat") as heartbeat,
        patch("distr.core.tensology_client.process_tensology_discussion_assessments") as assessments,
        patch("distr.core.tensology_client.process_tensology_discussion_context") as context,
        patch("distr.core.tensology_client.process_tensology_approved_tickets") as tickets,
        patch("distr.core.tensology_client.sync_tensology_execution_states") as state_sync,
        patch("distr.core.tensology_project_removals.process_project_removals", side_effect=lambda: project_operations.append('remove')) as project_removals,
        patch("distr.core.tensology_project_sync.sync_projects", side_effect=lambda: project_operations.append('sync')) as project_sync,
        patch("asyncio.sleep", side_effect=asyncio.CancelledError),
    ):
        try:
            asyncio.run(_tensology_heartbeat_loop(interval_seconds=60))
        except asyncio.CancelledError:
            pass

    heartbeat.assert_called_once_with()
    assessments.assert_called_once_with()
    context.assert_called_once_with()
    # Tickets arrive by websocket push now; the loop only mirrors local state.
    tickets.assert_not_called()
    state_sync.assert_called_once_with()
    project_sync.assert_called_once_with()
    project_removals.assert_called_once_with()
    assert project_operations == ['remove', 'sync']


def test_tensology_state_sync_still_runs_when_an_unrelated_operation_fails():
    with (
        patch(
            "distr.core.tensology_client.send_tensology_heartbeat",
            side_effect=TensologyApiError("presence unavailable", status=403),
        ) as heartbeat,
        patch("distr.core.tensology_client.process_tensology_discussion_assessments") as assessments,
        patch("distr.core.tensology_client.process_tensology_discussion_context") as context,
        patch("distr.core.tensology_client.process_tensology_approved_tickets") as tickets,
        patch("distr.core.tensology_client.sync_tensology_execution_states") as state_sync,
        patch("distr.core.tensology_project_sync.sync_projects", side_effect=TensologyApiError("project sync unavailable")) as project_sync,
        patch("distr.core.tensology_project_removals.process_project_removals", side_effect=RuntimeError("removal unavailable")) as project_removals,
        patch("asyncio.sleep", side_effect=asyncio.CancelledError),
    ):
        try:
            asyncio.run(_tensology_heartbeat_loop(interval_seconds=60))
        except asyncio.CancelledError:
            pass

    heartbeat.assert_called_once_with()
    assessments.assert_called_once_with()
    context.assert_called_once_with()
    # Tickets arrive by websocket push now; the loop only mirrors local state.
    tickets.assert_not_called()
    state_sync.assert_called_once_with()
    project_sync.assert_called_once_with()
    project_removals.assert_called_once_with()


def test_approved_ticket_creates_visible_project_thread_and_claims_remote_ticket():
    client = MagicMock()
    client.get.return_value = [{
        "id": 17,
        "project_id": 9,
        "project_name": "Northwind",
        "reference": "PROJ-9-001",
        "title": "Fix contact form",
        "description": "Reduce spam",
        "tasks": ["Add honeypot", "Test submission"],
        "execution_status": "awaiting_decisions",
        "decisions_thread_id": "",
        "repository_ready": True,
    }]
    with (
        patch("distr.core.tensology_client.configured_tensology_client", return_value=client),
        patch("distr.core.tensology_client._resolve_tensology_project", return_value={
            "id": 8, "name": "Northwind", "folder_location": "/tmp/northwind", "start_time_tracker": True,
        }),
        patch("distr.core.tensology_client._existing_tensology_thread", return_value=None),
        patch("distr.core.tensology_client._create_tensology_thread", return_value=(42, {
            "complexity": "medium", "backend": "pi", "provider": "ollama", "model": "qwen3.8:27b",
        })),
    ):
        assert process_tensology_approved_tickets(force=True) == 1

    client.post.assert_called_once()
    path, body = client.post.call_args.args[:2]
    assert path == "tickets/17/execution"
    assert body["thread_id"] == "42"
    assert body["status"] == "development"
    assert body["thread_url"].endswith("/development/threads/42/")


def test_existing_ticket_thread_syncs_completed_execution_to_done():
    client = MagicMock()
    client.get.return_value = [{
        "id": 17,
        "project_id": 9,
        "project_name": "Northwind",
        "reference": "PROJ-9-001",
        "title": "Fix contact form",
        "execution_status": "development",
        "decisions_thread_id": "42",
        "repository_ready": True,
    }]
    with (
        patch("distr.core.tensology_client.configured_tensology_client", return_value=client),
        patch("distr.core.tensology_client._resolve_tensology_project", return_value={
            "id": 8, "name": "Northwind", "folder_location": "/tmp/northwind", "start_time_tracker": True,
        }),
        patch("distr.core.tensology_client._existing_tensology_thread", return_value=42),
        patch("distr.core.tensology_client._tensology_thread_unavailable", return_value=False),
        patch("distr.core.workflow.development_harness.development_execution_state", return_value={
            "status": "completed",
            "summary": "Tests and final verification passed.",
            "job_id": "job-1",
            "route_receipt": {
                "complexity": "high",
                "decision_engine": "laya",
                "selected": {"backend": "codex", "provider": "openai", "model": "gpt-5.6-luna", "api_key": "never-return"},
                "actual": {"backend": "codex", "model": "gpt-5.6-luna", "runtime": "cli_harness"},
            },
            "verification": {"tests": 12, "visual": "desktop and mobile passed"},
        }),
        patch("distr.core.workflow.studio_artifacts.list_studio_artifacts", return_value=[{
            "title": "CRUD mobile screenshot", "artifact_type": "screenshot", "status": "approved", "content_format": "png", "uri": "/private/path.png",
        }]),
    ):
        assert process_tensology_approved_tickets(force=True) == 1

    client.patch.assert_called_once()
    path, body = client.patch.call_args.args[:2]
    assert path == "tickets/17/execution"
    assert body["status"] == "done"
    assert body["evidence"]["route"]["actual"]["model"] == "gpt-5.6-luna"
    assert body["evidence"]["verification"]["tests"] == 12
    assert body["evidence"]["artifacts"] == [{"title": "CRUD mobile screenshot", "type": "screenshot", "status": "approved", "format": "png"}]
    assert "api_key" not in json.dumps(body["evidence"])
    assert "/private/path.png" not in json.dumps(body["evidence"])


def test_tensology_execution_receipt_is_empty_and_safe_without_optional_evidence():
    with patch("distr.core.workflow.studio_artifacts.list_studio_artifacts", side_effect=RuntimeError("not ready")):
        receipt = _tensology_execution_receipt({"status": "running", "error": "waiting for approval"}, chat_id=42)

    assert receipt["route"] == {"complexity": "", "decision_engine": "", "selected": {}, "actual": {}}
    assert receipt["artifacts"] == []
    assert receipt["blocker"] == "waiting for approval"


def test_execution_stage_markers_drive_visible_lifecycle_and_gate_done():
    assert _remote_execution_status("running", {"streamed_output": "[DECISIONS_STAGE: testing]"}) == "testing"
    assert _remote_execution_status("running", {"streamed_output": "[DECISIONS_STAGE: refinement]"}) == "refinement"
    assert _remote_execution_status("completed", {"summary": "Implementation completed."}) == "failed"
    assert _remote_execution_status("completed", {"summary": "[DECISIONS_STAGE: done]"}) == "done"
    assert _remote_execution_status("completed", {"verification": {"final_verdict": "pass"}}) == "done"


def test_ui_ticket_inherits_completion_and_ui_quality_skills():
    skills, use_playwright = _execution_skill_ids({
        "title": "Improve the responsive customer settings screen",
        "description": "Polish the form, table, notification states, and mobile layout.",
        "tasks": ["Verify keyboard focus and empty, loading, error, and success states"],
    })

    assert skills == ["completion-protocol", "ui-ux-principles", "ui-crud-discipline"]
    assert use_playwright is True


def test_non_ui_ticket_uses_completion_protocol_without_browser_requirement():
    skills, use_playwright = _execution_skill_ids({
        "title": "Rotate the background cache index",
        "description": "Update the deterministic maintenance command.",
    })

    assert skills == ["completion-protocol"]
    assert use_playwright is False


def test_tensology_thread_uses_shared_scope_routing_and_quality_contract():
    ticket = {
        "id": 17,
        "project_id": 9,
        "reference": "TEST-001",
        "title": "Improve the responsive settings form",
        "description": "Verify the UI states on desktop and mobile.",
        "tasks": ["Implement the form", "Run browser tests"],
        "success_criteria": ["Desktop and mobile evidence passes"],
        "execution_complexity": "auto",
        "project_domain": "settings.example.com",
        "source": {"channel": "whatsapp", "conversation_id": "relay-thread"},
        "attachments": [{"name": "brief.pdf", "url": "/media/brief.pdf"}],
        "discussion": [{"author_name": "Requester", "content": "Keep the compact layout.", "attachments": []}],
    }
    project = {"id": 11, "name": "Local Model Smoke", "coding_backend": "cursor", "coding_backend_model": "grok-4.7-medium"}
    local_response = {"task": {"id": 42}}

    # Complexity comes from the real assessment of the ticket scope (no
    # hard-coded "low"); pin the assessment so the test stays deterministic.
    with (
        patch("distr.core.tensology_client._ensure_tensology_kanban_ticket", return_value=91),
        patch("distr.core.tensology_client._local_api_post", return_value=local_response) as post,
        patch("distr.core.workflow.execution_mode.assess_development_request", return_value={"complexity": "medium"}),
    ):
        chat_id, route = _create_tensology_thread(ticket, project)

    assert chat_id == 42
    assert route == {
        "complexity": "medium",
        "backend": "cursor",
        "provider": "cursor",
        "model": "grok-4.7-medium",
    }
    path, body = post.call_args.args
    assert path == "workflows/studio/tasks"
    assert body["title"] == "Local Model Smoke TEST-001 - Improve the responsive settings form"
    assert body["workflow_id"] is None
    assert body["routing_assessment"]["proposal_scope"]["title"] == ticket["title"]
    assert body["ticket_id"] == 91
    assert body["skill_ids"] == ["completion-protocol", "ui-ux-principles", "ui-crud-discipline"]
    assert body["use_playwright"] is True
    assert '"channel": "whatsapp"' in body["prompt"]
    assert '"name": "brief.pdf"' in body["prompt"]
    assert "Keep the compact layout." in body["prompt"]
    # The pre-run briefing is skipped because the founder already approved this
    # ticket in Tensology. Risk gates still come from the routed class policy.
    assert body["skip_human_checkpoints"] is True
    assert (body["backend"], body["provider"], body["model_name"]) == ("cursor", "cursor", "grok-4.7-medium")


def test_tensology_heartbeat_reports_machine_account_and_development_defaults():
    client = MagicMock()
    with (
        patch("distr.core.tensology_client.configured_tensology_client", return_value=client),
        patch("distr.core.settings.load_settings_from_db", return_value={
            "project_cli_medium_backend": "codex",
            "project_cli_medium_model": "auto",
        }),
        patch("distr.core.tensology_client.platform.node", return_value="the owner-MacBook"),
        patch("distr.core.tensology_client.getpass.getuser", return_value="paul"),
    ):
        send_tensology_heartbeat()

    client._request.assert_called_once_with(
        "POST",
        "presence",
        body={
            "machine_name": "the owner-MacBook",
            "account_username": "paul",
            "default_provider": "codex",
            "default_model": "auto",
        },
    )


def test_tensology_heartbeat_applies_remote_development_defaults():
    client = MagicMock()
    client._request.return_value = {
        "default_provider": "cursor",
        "default_model": "auto",
    }
    settings = {
        "project_cli_medium_backend": "codex",
        "project_cli_medium_model": "auto",
    }
    with (
        patch("distr.core.tensology_client.configured_tensology_client", return_value=client),
        patch("distr.core.settings.load_settings_from_db", return_value=settings),
        patch("distr.core.settings.save_settings_to_db") as save,
    ):
        send_tensology_heartbeat()

    # An unpinned (auto) local medium route may be seeded from Tensology.
    save.assert_called_once_with({
        "project_cli_medium_backend": "cursor",
        "project_cli_medium_model": "auto",
    })


def test_tensology_heartbeat_never_overwrites_a_pinned_local_medium_route():
    client = MagicMock()
    client._request.return_value = {
        "default_provider": "cursor",
        "default_model": "grok-4.7-medium",
    }
    settings = {
        "project_cli_medium_backend": "pi",
        "project_cli_medium_model_provider": "openrouter",
        "project_cli_medium_model": "nvidia/nemotron-3.5-super-vl:free",
    }
    with (
        patch("distr.core.tensology_client.configured_tensology_client", return_value=client),
        patch("distr.core.settings.load_settings_from_db", return_value=settings),
        patch("distr.core.settings.save_settings_to_db") as save,
    ):
        send_tensology_heartbeat()

    save.assert_not_called()
    assert settings["project_cli_medium_backend"] == "pi"


def test_send_mail_stops_before_api_without_explicit_approval():
    fake_client = MagicMock()
    with patch(
        "distr.core.agent.tools.integrations.tensology_workspace.configured_tensology_client",
        return_value=fake_client,
    ):
        result = TensologyWorkspaceTool()._run(
            action="send_mail",
            params={"to": ["person@example.com"], "subject": "Hello", "text": "Body"},
            approved=False,
        )
    assert "Approval required" in result
    fake_client.post.assert_not_called()


def test_draft_is_written_without_send_approval():
    fake_client = MagicMock()
    fake_client.post.return_value = {"id": "draft-1"}
    with patch(
        "distr.core.agent.tools.integrations.tensology_workspace.configured_tensology_client",
        return_value=fake_client,
    ):
        result = TensologyWorkspaceTool()._run(
            action="save_draft",
            params={"to": ["person@example.com"], "subject": "Hello", "text": "Body"},
            idempotency_key="draft-test",
        )
    assert json.loads(result)["id"] == "draft-1"
    fake_client.post.assert_called_once_with(
        "mail/drafts",
        {"to": ["person@example.com"], "subject": "Hello", "text": "Body"},
        idempotency_key="draft-test",
    )


def test_delete_mail_uses_scoped_bin_endpoint_via_normal_agent_schema():
    from distr.core.agent.services.llm.base_service import BaseLLMService

    tool = TensologyWorkspaceTool()
    receipt = {"id": "email-example", "bin": True, "deleted": False}
    response = MagicMock()
    response.__enter__.return_value = response
    response.read.return_value = json.dumps({"data": receipt}).encode()
    args = BaseLLMService._normalize_tool_kwargs(tool, {
        "action": "delete_mail",
        "params": {"message_id": "email-example"},
        "approved": True,
        "idempotency_key": "bin-test",
    })

    with (
        patch("distr.core.agent.tools.integrations.tensology_workspace.configured_tensology_client",
              return_value=TensologyClient("https://example.test", "test-credential")),
        patch("urllib.request.urlopen", return_value=response) as network,
    ):
        assert json.loads(tool.invoke(args)) == receipt

    request = network.call_args.args[0]
    assert request.get_method() == "DELETE"
    assert request.full_url == "https://example.test/api/integrations/v1/mail/messages/email-example"
    assert request.data is None
    assert request.get_header("Idempotency-key") == "bin-test"


def test_delete_mail_rejects_unapproved_ambiguous_and_permanent_requests():
    fake_client = MagicMock()
    with patch("distr.core.agent.tools.integrations.tensology_workspace.configured_tensology_client",
               return_value=fake_client):
        tool = TensologyWorkspaceTool()
        assert tool.invoke({
            "action": "delete_mail", "params": {"message_id": "email-example"},
        }).startswith("Blocked:")
        for params in (
            {}, {"message_id": ["first", "second"]}, {"message_id": "one/two"},
            {"message_id": "one?permanent=true"}, {"message_id": "one", "permanent": True},
        ):
            assert tool.invoke({
                "action": "delete_mail", "params": params, "approved": True,
            }).startswith("Error:")

    fake_client.delete.assert_not_called()


def test_delete_mail_surfaces_scope_failure_and_requires_matching_receipt():
    tool = TensologyWorkspaceTool()
    args = {"action": "delete_mail", "params": {"message_id": "email-example"}, "approved": True}
    client = TensologyClient("https://example.test", "test-credential")
    error = HTTPError(
        "https://example.test/api/integrations/v1/mail/messages/email-example",
        403, "Forbidden", {},
        io.BytesIO(b'{"error":{"code":"insufficient_scope","message":"Deleting mail requires mail.manage."}}'),
    )
    with (
        patch("distr.core.agent.tools.integrations.tensology_workspace.configured_tensology_client",
              return_value=client),
        patch("urllib.request.urlopen", side_effect=error),
    ):
        assert tool.invoke(args).startswith("Error: Could not move Mailshot email to Bin (insufficient_scope)")

    fake_client = MagicMock()
    fake_client.delete.return_value = {"id": "different-message", "bin": True}
    with patch("distr.core.agent.tools.integrations.tensology_workspace.configured_tensology_client",
               return_value=fake_client):
        assert tool.invoke(args).startswith("Error: Mailshot did not confirm")


def test_invoice_creation_stops_before_api_without_explicit_approval():
    fake_client = MagicMock()
    with patch(
        "distr.core.agent.tools.integrations.tensology_workspace.configured_tensology_client",
        return_value=fake_client,
    ):
        result = TensologyWorkspaceTool()._run(
            action="create_invoice",
            params={"invoice_number": "TEST-001", "customer_id": 1},
            approved=False,
        )
    assert "Approval required" in result
    fake_client.post.assert_not_called()


def test_mail_aliases_use_canonical_gateway_actions():
    fake_client = MagicMock()
    fake_client.get.return_value = {"emails": []}
    with patch(
        "distr.core.agent.tools.integrations.tensology_workspace.configured_tensology_client",
        return_value=fake_client,
    ):
        result = TensologyWorkspaceTool()._run(action="check_inbox", params={"limit": 3})

    assert json.loads(result) == {"emails": []}
    fake_client.get.assert_called_once_with("mail/messages", {"limit": 3})


def test_repository_read_is_limited_to_registered_root(tmp_path):
    repository = tmp_path / "site"
    repository.mkdir()
    (repository / "app.py").write_text("def checkout():\n    return 'safe'\n", encoding="utf-8")
    outside = tmp_path / "secret.txt"
    outside.write_text("secret", encoding="utf-8")
    fake_client = MagicMock()
    fake_client.get.return_value = [{"id": 7, "project_id": 2, "local_path_hint": str(repository)}]

    with patch(
        "distr.core.agent.tools.integrations.tensology_workspace.configured_tensology_client",
        return_value=fake_client,
    ):
        tool = TensologyWorkspaceTool()
        allowed = tool._run(
            action="repository_read_file",
            params={"project_id": 2, "repository_id": 7, "path": "app.py", "context_token": "signed"},
        )
        denied = tool._run(
            action="repository_read_file",
            params={"project_id": 2, "repository_id": 7, "path": "../secret.txt", "context_token": "signed-2"},
        )

    assert json.loads(allowed)["content"].startswith("def checkout")
    assert "Only relative paths" in denied


def test_repository_search_skips_dependency_and_git_directories(tmp_path):
    repository = tmp_path / "site"
    repository.mkdir()
    (repository / "checkout.py").write_text("datapost voucher balance update", encoding="utf-8")
    (repository / "notes.txt").write_text("update", encoding="utf-8")
    (repository / "image.jpg").write_bytes(b"update\0datapost voucher balance")
    dependency = repository / "node_modules"
    dependency.mkdir()
    (dependency / "checkout.js").write_text("datapost voucher balance update", encoding="utf-8")
    fake_client = MagicMock()
    fake_client.get.return_value = [{"id": 7, "project_id": 2, "local_path_hint": str(repository)}]

    with patch(
        "distr.core.agent.tools.integrations.tensology_workspace.configured_tensology_client",
        return_value=fake_client,
    ):
        result = TensologyWorkspaceTool()._run(
            action="repository_search",
            params={
                "project_id": 2,
                "repository_id": 7,
                "query": "Which files handle the datapost voucher balance update?",
                "context_token": "signed",
            },
        )

    assert [item["path"] for item in json.loads(result)["matches"]] == ["checkout.py", "notes.txt"]


def test_repository_content_requires_signed_ticket_context(tmp_path):
    repository = tmp_path / "site"
    repository.mkdir()
    (repository / "app.py").write_text("safe", encoding="utf-8")
    fake_client = MagicMock()
    fake_client.get.return_value = [{"id": 7, "project_id": 2, "local_path_hint": str(repository)}]
    with patch(
        "distr.core.agent.tools.integrations.tensology_workspace.configured_tensology_client",
        return_value=fake_client,
    ):
        result = TensologyWorkspaceTool()._run(
            action="repository_read_file",
            params={"project_id": 2, "repository_id": 7, "path": "app.py"},
        )

    assert "signed ticket context token is required" in result


def test_laya_discussion_assessment_is_advisory():
    fake_client = MagicMock()
    with (
        patch(
            "distr.core.agent.tools.integrations.tensology_workspace.configured_tensology_client",
            return_value=fake_client,
        ),
        patch(
            "distr.core.laya_runtime.assess_request",
            return_value={"complexity": "low", "confidence": 0.92},
        ),
    ):
        result = TensologyWorkspaceTool()._run(
            action="laya_assess_discussion",
            params={
                "message": "Update checkout payment validation",
                "ticket_context": "Fix checkout payment validation errors",
            },
        )

    payload = json.loads(result)
    assert payload["scope_signal"] == "related"
    assert payload["laya"]["confidence"] == 0.92
    assert "advisory" in payload["note"]


def test_discussion_shadow_poller_posts_laya_result_without_approval():
    client = MagicMock()
    client.get.return_value = [{"id": 41, "message": {"content": "Add subscription billing"}}]
    with (
        patch("distr.core.tensology_client.configured_tensology_client", return_value=client),
        patch("distr.core.laya_runtime.assess_discussion", return_value={
            "status": "complete", "version": "0.3.23", "scope": "new_ticket",
        }),
    ):
        count = process_tensology_discussion_assessments(force=True)

    assert count == 1
    client.post.assert_called_once_with(
        "discussion-assessments/41",
        {"status": "complete", "version": "0.3.23", "scope": "new_ticket"},
        idempotency_key="laya-shadow-41",
    )


def test_discussion_context_poller_uses_signed_search_and_posts_bounded_evidence():
    client = MagicMock()
    client.get.return_value = [{
        "assessment_id": 42,
        "project_id": 3,
        "tasks": [{
            "repository_id": 7,
            "repository_name": "API",
            "query": "webhook signature validation",
            "context_token": "signed-context",
        }],
    }]
    tool = MagicMock()
    tool._run.return_value = json.dumps({
        "matches": [{"path": "webhooks/verify.py", "snippets": [{"line": 12, "text": "verify_signature()"}]}],
    })
    with (
        patch("distr.core.tensology_client.configured_tensology_client", return_value=client),
        patch("distr.core.agent.tools.integrations.tensology_workspace.TensologyWorkspaceTool", return_value=tool),
    ):
        count = process_tensology_discussion_context(force=True)

    assert count == 1
    tool._run.assert_called_once()
    assert tool._run.call_args.kwargs["params"]["context_token"] == "signed-context"
    body = client.post.call_args.args[1]
    assert body["status"] == "complete"
    assert body["evidence"][0]["path"] == "webhooks/verify.py"


def _unmatched_ticket(**extra):
    ticket = {
        "id": 1149, "project_id": 178, "project_name": "Orbit", "reference": "PROJ-178-001",
        "execution_status": "awaiting_decisions", "execution_status_detail": "",
        "decisions_thread_id": "", "decisions_project_id": "", "repository_ready": True,
    }
    ticket.update(extra)
    return ticket


def test_unmatched_project_warns_and_reports_blocked(caplog):
    import logging
    client = MagicMock()
    client.get.return_value = [_unmatched_ticket()]
    with (
        caplog.at_level(logging.WARNING, logger="distr.core.tensology_client"),
        patch("distr.core.tensology_client.configured_tensology_client", return_value=client),
        patch("distr.core.tensology_client._resolve_tensology_project", return_value=None),
        patch("distr.core.tensology_client._create_tensology_thread") as create,
    ):
        process_tensology_approved_tickets(force=True)
    create.assert_not_called()
    client.post.assert_not_called()
    client.patch.assert_called_once()
    path, body = client.patch.call_args.args[:2]
    assert path == "tickets/1149/execution"
    assert body["status"] == "blocked" and "Orbit" in body["detail"]
    assert any("PROJ-178-001" in r.getMessage() for r in caplog.records)


def test_unmatched_project_block_is_reported_once():
    from distr.core.tensology_client import _report_tensology_unmatched_project
    client = MagicMock()
    _report_tensology_unmatched_project(client, _unmatched_ticket())
    detail = client.patch.call_args.args[1]["detail"]
    client.reset_mock()
    _report_tensology_unmatched_project(client, _unmatched_ticket(execution_status="blocked", execution_status_detail=detail))
    _report_tensology_unmatched_project(client, _unmatched_ticket(decisions_thread_id="55"))
    client.patch.assert_not_called()


def test_claimed_ticket_thread_is_reused_never_recreated():
    from distr.core.tensology_client import _existing_tensology_thread
    assert _existing_tensology_thread(_unmatched_ticket(decisions_thread_id="77")) == 77


def test_attachment_restore_streams_large_original_to_its_scoped_source(tmp_path):
    import hashlib
    path=tmp_path/'source.mp4'
    with path.open('wb') as f:
        f.write(b'\x00\x00\x00\x18ftypisom')
        f.truncate(17*1024*1024)
    with path.open('rb') as f: expected=hashlib.file_digest(f,'sha256').hexdigest()
    captured={}
    response=MagicMock();response.__enter__.return_value=response
    response.read.return_value=json.dumps({'data':{'success':True,'sha256':expected,'size':path.stat().st_size},'error':None}).encode()
    def accept(request,**kwargs):
        parts=iter(request.data)
        prefix=next(parts)
        assert b'name="sha256"' in prefix and expected.encode() in prefix
        assert b'name="file"' in prefix and b'video/mp4' in prefix
        total=len(prefix);bodyhash=hashlib.sha256()
        for chunk in parts:
            assert len(chunk)<=65536
            total+=len(chunk)
            if not chunk.startswith(b'\r\n--decisions-'): bodyhash.update(chunk)
        assert bodyhash.hexdigest()==expected
        assert total==int(request.get_header('Content-length'))
        captured['url']=request.full_url
        captured['authorization']=request.get_header('Authorization')
        return response
    with patch('urllib.request.urlopen',side_effect=accept):
        result=TensologyClient('https://example.test','test-credential').restore_attachment(
            'work-requests/45/attachment?snapshot_id=8&attachment_index=1',path,sha256=expected,mime_type='video/mp4')
    assert result['sha256']==expected
    assert captured['url']=='https://example.test/api/integrations/v1/work-requests/45/attachment?snapshot_id=8&attachment_index=1'
    assert captured['authorization']=='Bearer test-credential'


def test_attachment_restore_rejects_foreign_scope_and_changed_original(tmp_path):
    import hashlib,pytest
    path=tmp_path/'source.pdf';path.write_bytes(b'original')
    expected=hashlib.sha256(b'original').hexdigest()
    client=TensologyClient('https://example.test','test-credential')
    with patch('urllib.request.urlopen') as network:
        for location in ['https://other.test/work-requests/45/attachment?snapshot_id=8',
                         'tickets/45/attachment?snapshot_id=8',
                         'work-requests/45/attachment?snapshot_id=8&path=/private',
                         'work-requests/45/attachment?snapshot_id=8&snapshot_id=9']:
            with pytest.raises(TensologyApiError):client.restore_attachment(location,path,sha256=expected,mime_type='application/pdf')
        path.write_bytes(b'changed')
        with pytest.raises(TensologyApiError,match='changed'):
            client.restore_attachment('work-requests/45/attachment?snapshot_id=8',path,sha256=expected,mime_type='application/pdf')
        network.assert_not_called()


def test_list_mail_filters_locally_when_server_ignores_query():
    unrelated = {
        "_id": "email-bolt",
        "subject": "Action required: Replace your Google API key",
        "from": "support@bolt.new",
    }
    jevon = {
        "_id": "email-jevon",
        "subject": "Jevon / Siobhan handover",
        "from": "client@example.com",
    }

    class FakeClient:
        def __init__(self):
            self.calls = []

        def get(self, path, params=None):
            self.calls.append((path, dict(params or {})))
            page = (params or {}).get("page", 1)
            if page == 1 and (params or {}).get("limit", 10) == 10:
                return {"emails": [unrelated], "total": 2}
            if page == 1:
                return {"emails": [unrelated, jevon], "total": 2}
            return {"emails": [], "total": 0}

    fake = FakeClient()
    with patch(
        "distr.core.agent.tools.integrations.tensology_workspace.configured_tensology_client",
        return_value=fake,
    ):
        found = json.loads(TensologyWorkspaceTool()._run(
            action="list_mail",
            params={"query": "Jevon OR Siobhan", "limit": 10},
        ))
        empty = json.loads(TensologyWorkspaceTool()._run(
            action="list_mail",
            params={"query": "NoSuchPersonXYZ", "limit": 10},
        ))

    assert [e["_id"] for e in found["emails"]] == ["email-jevon"]
    assert found["filtered_locally"] is True
    assert empty["emails"] == []
    assert empty["total"] == 0


def test_read_latest_mail_with_query_opens_latest_matching_email():
    unrelated = {"_id": "email-new", "subject": "Unrelated news", "from": "news@example.com"}
    jevon = {"_id": "email-jevon", "subject": "Re: Jevon", "from": "siobhan@example.com"}

    class FakeClient:
        def __init__(self):
            self.calls = []

        def get(self, path, params=None):
            self.calls.append((path, dict(params or {})))
            if path == "mail/messages":
                return {"emails": [unrelated, jevon], "total": 2}
            if path == "mail/messages/email-jevon":
                return {"email": {**jevon, "body": "Full Jevon story"}}
            raise AssertionError(f"Unexpected path {path}")

    fake = FakeClient()
    with patch(
        "distr.core.agent.tools.integrations.tensology_workspace.configured_tensology_client",
        return_value=fake,
    ):
        result = json.loads(TensologyWorkspaceTool()._run(
            action="read_latest_mail",
            params={"query": "Jevon"},
        ))

    assert result["email"]["_id"] == "email-jevon"
    assert result["email"]["body"] == "Full Jevon story"
