"""Synthetic runner and cross-surface privacy regressions, no live services."""
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from distr.core.secret_redaction import redact_stop_report
from distr.core.mempalace.selfimprove.redact import redact

HELPERS = Path(__file__).with_name("test_enforcement_scripts.py")
spec = importlib.util.spec_from_file_location("enforce_fixture_helpers", HELPERS)
helpers = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helpers)
repository = helpers.repository


def test_substring_sanitizer_is_shared_and_deliberately_overredacts():
    data = {"monkey": "harmless", "authHeader": "private-one", "signature": "private-two",
            "url": "https://example.invalid/?signature=private-three&item=safe"}
    rendered = json.dumps(redact_stop_report(data))
    assert all(value not in rendered for value in ("harmless", "private-one", "private-two", "private-three"))
    for text in ("monkey=harmless", "authHeader=private-one", "signature=private-two", data["url"]):
        assert redact(text) == redact_stop_report(text)
        assert "[REDACTED]" in redact(text)


def test_revert_runner_reports_actual_count_and_replayable_names(repository):
    root, base, fix, _ = repository
    result = helpers.run_script(3, (root, base, fix, "--test-cmd",
        f"{sys.executable} -m pytest -p no:cacheprovider -q {{tests}}",
        "--named-test", "test_example.py::test_fix"), 0)
    assert result["suite_total"] == result["suite_passed_count"] == 1
    assert len(result["suite_test_names"]) == 1
    assert result["suite_test_names"] == ["test_example.py::test_fix"]


def test_probe_failure_falls_back_to_scrubbed_scratch_and_emits_receipt(repository, monkeypatch, capsys):
    root, base, fix, _ = repository
    spec = importlib.util.spec_from_file_location("fallback_revert_script", helpers.SCRIPTS / "enforce_3_revert_test.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    before = helpers._repo_state(root)
    monkeypatch.setattr(script, "confinement_probe", lambda temp: "Confinement probe exited 134")
    monkeypatch.setattr(script, "isolated_command", lambda *_: pytest.fail("Failed confinement must not be retried"))
    monkeypatch.setenv("HTTPS_PROXY", "https://proxy.invalid")
    monkeypatch.setenv("API_TOKEN", "private-value")
    original_environment = script.scratch_environment
    environments = []

    def environment(temp):
        env = original_environment(temp)
        assert Path(env["HOME"]).parent == Path(temp).resolve()
        assert env["TMPDIR"] == str(Path(temp).resolve())
        assert env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] == "1"
        assert "HTTPS_PROXY" not in env and "API_TOKEN" not in env
        environments.append(env)
        return env

    monkeypatch.setattr(script, "scratch_environment", environment)
    monkeypatch.setattr(sys, "argv", [str(helpers.SCRIPTS / "enforce_3_revert_test.py"), str(root), base, fix,
        "--test-cmd", f"{sys.executable} -m pytest -q {{tests}}", "--named-test", "test_example.py::test_fix"])
    assert script.main() == 0
    result = json.loads(capsys.readouterr().out)
    assert result["result"] == "pass"
    assert result["confinement"] == "fallback-scratch"
    assert result["confinement_probe_reason"] == "Confinement probe exited 134"
    assert result["suite_total"] == 1
    assert result["named_failed_when_reverted"] == ["test_example.py::test_fix"]
    assert len(environments) == 3
    assert helpers._repo_state(root) == before
    assert all(not Path(env["TMPDIR"]).exists() for env in environments)


@pytest.mark.parametrize("mode,code", [("assertion", 1), ("setup", 2), ("runner", 2), ("unrelated", 1)])
def test_revert_runner_distinguishes_proof_from_setup(repository, mode, code):
    root, base, fix, _ = repository
    source = root.parent / "origin"
    if mode in {"assertion", "setup"}:
        body = "from example import VALUE\n" + ("def test_fix():\n    assert False\n" if mode == "assertion"
            else "import pytest\n@pytest.fixture(autouse=True)\ndef broken():\n    raise RuntimeError()\ndef test_fix(): pass\n")
        (source / "test_example.py").write_text(body)
        helpers.git(source, "add", ".")
        fix = helpers.synthetic_commit(source, "synthetic test failure")
        helpers.git(root, "fetch", "origin")
    command = "/usr/bin/false {tests}" if mode == "runner" else f"{sys.executable} -m pytest -q {{tests}}"
    named = "test_other.py::test_fix" if mode == "unrelated" else "test_example.py::test_fix"
    result = helpers.run_script(3, (root, base, fix, "--test-cmd", command, "--named-test", named), code)
    assert result["result"] == ("fail" if code == 1 else "blocked")


def test_package_and_relative_imports_are_discovered(tmp_path):
    spec = importlib.util.spec_from_file_location("revert_script", helpers.SCRIPTS / "enforce_3_revert_test.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    helpers.git(tmp_path, "init", "-q")
    (tmp_path / "pkg").mkdir()
    for name, text in {"pkg/test_one.py": "from . import VALUE", "test_two.py": "from pkg import VALUE",
                       "test_three.py": "import pkg", "test_child.py": "import pkg.child",
                       "test_other.py": "import unrelated"}.items():
        (tmp_path / name).write_text(text)
    helpers.git(tmp_path, "add", ".")
    assert script.suite_for(tmp_path, ["pkg/__init__.py"], None) == ["pkg/test_one.py", "test_child.py", "test_three.py", "test_two.py"]


@pytest.mark.parametrize("added", [True, False])
def test_added_and_deleted_modules_are_reverted_without_setup_failure(tmp_path, added):
    root = tmp_path / "repo"
    root.mkdir()
    helpers.git(root, "init", "-q", "--initial-branch=main")
    helpers.git(root, "config", "user.name", "Synthetic")
    helpers.git(root, "config", "user.email", "test@example.invalid")
    (root / "anchor").write_text("fixture")
    if not added:
        (root / "example.py").write_text("VALUE = True")
    helpers.git(root, "add", ".")
    base = helpers.synthetic_commit(root, "base")
    if added:
        (root / "example.py").write_text("VALUE = True")
    else:
        (root / "example.py").unlink()
    (root / "test_example.py").write_text("def test_change():\n    try:\n        import example\n        present = True\n    except ImportError:\n        present = False\n    assert present is " + str(added) + "\n")
    helpers.git(root, "add", ".")
    fix = helpers.synthetic_commit(root, "change")
    result = helpers.run_script(3, (root, base, fix, "--test-cmd", f"{sys.executable} -m pytest -q {{tests}}",
                                    "--named-test", "test_example.py::test_change"), 0)
    assert len(result["named_failed_when_reverted"]) == 1


def test_suite_counts_tests_instead_of_files(repository):
    root, base, _, _ = repository
    source = root.parent / "origin"
    (source / "test_example.py").write_text("from example import VALUE\ndef test_fix(): assert VALUE\ndef test_second(): assert VALUE\n")
    helpers.git(source, "add", ".")
    fix = helpers.synthetic_commit(source, "two tests")
    helpers.git(root, "fetch", "origin")
    result = helpers.run_script(3, (root, base, fix, "--test-cmd", f"{sys.executable} -m pytest -q {{tests}}",
                                    "--named-test", "test_example.py::test_fix"), 0)
    assert result["suite_total"] == result["suite_passed_count"] == len(result["suite_test_names"]) == 2
    assert len(result["relevant_test_files"]) == 1


def test_packet_summary_outputs_apply_shared_field_rule():
    from distr.core.kanban.result_packet import format_result_packet_note, summarize_packet_for_step_context
    packet = {"summary": "authHeader=private-value", "changes": {"change_summary": ["signature=private-value"]}}
    for output in (format_result_packet_note(packet, title="fixture"), summarize_packet_for_step_context(packet)):
        assert "private-value" not in output
        assert "[REDACTED]" in output


def test_review_files_apply_shared_field_rule(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from distr.core.mempalace.selfimprove import review
    monkeypatch.setattr(review.config, "root", lambda: tmp_path)
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    paths = review.write_outputs("2026-01-01", (now, now), {}, [],
        [{"rank": 1, "idea": "authHeader=private-value", "why": "signature=private-value"}], "heuristic", dry_run=True)
    for path in paths:
        assert "private-value" not in path.read_text()
        assert "[REDACTED]" in path.read_text()
