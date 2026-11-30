from types import SimpleNamespace
from distr.core.turn_runtime.verification import VerificationReceipts


def observe(subject, command, code):
    subject.observe(SimpleNamespace(kind=SimpleNamespace(value="tool_completed"), details={"command": command, "exit_code": code}))


def test_failed_then_passed_judges_final_state_retains_history():
    subject = VerificationReceipts("Run tests")
    observe(subject, "python -m pytest  tests/core/test_example.py", 1)
    observe(subject, "python -m pytest tests/core/test_example.py", 0)
    result = subject.report()
    assert result["status"] == "passed"
    assert [row["status"] for row in result["history"]] == ["failed", "passed"]
    assert result["checks"][0]["status"] == "passed"


def test_failure_without_later_pass_blocks():
    subject = VerificationReceipts("Run tests")
    observe(subject, "python -m pytest tests/core/test_example.py", 1)
    observe(subject, "python -m pytest tests/core/test_other.py", 0)
    assert subject.report()["status"] == "failed"


def test_pass_then_fail_blocks():
    subject = VerificationReceipts()
    observe(subject, "npm test", 0)
    observe(subject, "npm test", 1)
    assert subject.report()["status"] == "failed"


def test_thread_direct_rerun_passes_and_retains_failed_receipt(tmp_path, monkeypatch):
    """Exercise the Development finalizer that blocked PMC #362, with no real worker."""
    from tests.core.test_development_harness import _database
    from distr.core.workflow import development_harness as harness
    from distr.core.turn_runtime import TurnEvent, TurnEventKind, TurnResult, TurnStatus

    session, chat_id, _ = _database(tmp_path, monkeypatch)
    monkeypatch.setattr("distr.core.db.get_session", session)
    monkeypatch.setattr("distr.core.planning.prerequisites.get_session", session)
    monkeypatch.setattr("distr.core.incoming.media.get_session", session)
    monkeypatch.setattr(harness, "_route", lambda *a, **kw: ("pi", "fixture", {}, "low"))
    monkeypatch.setattr(harness, "_agent_instruction", lambda chat, prompt, *a, **kw: prompt)
    monkeypatch.setattr("distr.core.turn_runtime.build_development_context", lambda *a, **kw: [])
    monkeypatch.setattr("distr.core.turn_runtime.select_turn_runtime_id", lambda *a, **kw: "cli_harness")
    monkeypatch.setattr("distr.core.workflow.execution_mode.assess_development_request", lambda *a, **kw: {"complexity": "low"})
    monkeypatch.setattr("distr.core.project_cli_backends.catalog_probe.probe_cli_backend",
                        lambda *a, **kw: {"status": {"ready": True}})

    async def execute(request, *, on_event, **kwargs):
        on_event(TurnEvent(kind=TurnEventKind.STATUS, status=TurnStatus.WORKING,
                           runtime_id="cli_harness", summary="Fixture worker started",
                           execution_session_id=999,
                           details={"type": "execution_started", "pid": 999, "timer_running": True}))
        for index, (command, code) in enumerate([
            ("node --test frontend/tests/footer.test.mjs /tmp/x-evidence", 1),
            ("PMC_OUTPUT=/tmp/y node --test frontend/tests/footer.test.mjs", 0),
        ]):
            on_event(TurnEvent(kind=TurnEventKind.TOOL_COMPLETED, status=TurnStatus.UPDATING,
                               runtime_id="cli_harness", tool_name="bash", summary="Check finished",
                               details={"command": command, "exit_code": code, "call_id": str(index)}))
        return TurnResult(success=True, backend_id="pi", model="fixture", runtime_id="cli_harness", output="Checks passed.")

    monkeypatch.setattr("distr.core.turn_runtime.execute_turn", execute)
    result = harness.dispatch_development_prompt(chat_id, "Run the tests and report the result", dispatch_async=False)
    assert result["status"] == "completed", result.get("error")
    report = result["outcome"]["verification"]
    assert report["status"] == "passed"
    assert [row["status"] for row in report["history"]] == ["failed", "passed"]


def test_pmc_output_path_argument_and_environment_are_equivalent():
    # Spec 06 item 12 amendment: output/path arguments are equivalent.
    subject = VerificationReceipts("Run tests")
    observe(subject, "node --test frontend/footer-check.mjs /tmp/baseline-output", 1)
    observe(subject, "PMC_OUTPUT=/tmp/baseline-output node --test frontend/footer-check.mjs", 0)
    assert subject.report()["status"] == "passed"


def test_amendment_probe_output_path_supersedes_failure():
    subject = VerificationReceipts()
    observe(subject, "node footer-probe.mjs /tmp/x-evidence", 1)
    observe(subject, "PMC_OUTPUT=/tmp/y node footer-probe.mjs", 0)
    result = subject.report()
    assert result["status"] == "passed"
    assert [row["status"] for row in result["history"]] == ["failed", "passed"]


def test_amendment_removed_filter_does_not_supersede_failure():
    subject = VerificationReceipts()
    observe(subject, "pytest -k foo", 1)
    observe(subject, "pytest", 0)
    assert subject.report()["status"] == "failed"


def test_python_module_test_targets_in_temp_remain_distinct():
    subject = VerificationReceipts()
    observe(subject, "python -m pytest tests/a.py /tmp/tests/b.py", 1)
    observe(subject, "python -m pytest tests/a.py /tmp/tests/c.py", 0)
    assert subject.report()["status"] == "failed"


def test_semantic_flag_path_changes_do_not_supersede_failure():
    subject = VerificationReceipts()
    observe(subject, "node check-config.mjs --config /tmp/a.json", 1)
    observe(subject, "node check-config.mjs --config /tmp/b.json", 0)
    assert subject.report()["status"] == "failed"
