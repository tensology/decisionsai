"""Ensure the voice agent system prompt includes orchestration routing guidance."""

from pathlib import Path


def test_system_prompt_contains_orchestration_routing():
    template_path = Path(__file__).resolve().parents[2] / "distr" / "core" / "agent" / "services" / "llm" / "system_prompt.txt"
    text = template_path.read_text(encoding="utf-8")
    assert "ORCHESTRATION ROUTING" in text
    assert "create_ticket" in text
    assert "pi_agent" in text
    assert "terminal_overview" in text
    assert "codex_thread_context" in text
    assert "automatically gathers the recent conversation thread" in text
    assert "find_skill" in text
    assert "push_skill" in text
    assert "scheduled_action" in text
    assert "development_control" in text
    assert "get_project_status" in text
    for retired in (
        "list_workflows",
        "get_workflow",
        "run_workflow",
        "add_workflow_step",
        "update_workflow_step",
        "cancel_workflow_run",
        "continue_workflow",
        "reset_workflow",
    ):
        assert retired not in text, f"Retired workflow tool {retired!r} still referenced in system_prompt.txt"
    assert "MULTI-ACTION TOOL EXECUTION" in text
    assert "ordered action queue" in text
    assert "verify material tool results" in text.lower()
    assert "WORKFLOW INTERACTIONS" in text
    assert "do not re-announce the same completion" in text
