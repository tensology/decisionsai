"""Offline script contracts without Git mutations or client execution."""

import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from xml.etree.ElementTree import fromstring

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


def load(number):
    path = next(SCRIPTS.glob(f"enforce_{number}_*.py"))
    spec = importlib.util.spec_from_file_location(f"chunk6_script_{number}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("number", range(1, 6))
@pytest.mark.parametrize("arguments", [[], ["--help"], ["--not-a-real-option"]])
def test_copied_script_is_standalone_and_always_emits_one_json(tmp_path, number, arguments):
    path = next(SCRIPTS.glob(f"enforce_{number}_*.py"))
    copied = tmp_path / path.name
    shutil.copyfile(path, copied)
    result = subprocess.run([sys.executable, "-I", "-S", str(copied), *arguments], cwd=tmp_path,
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 2
    assert len(result.stdout.splitlines()) == 1
    assert json.loads(result.stdout)["result"] == "blocked"
    assert result.stderr.strip()


@pytest.mark.parametrize("number", range(1, 6))
def test_standalone_redaction_matches_platform_field_rule(number):
    from distr.core.secret_redaction import redact_stop_report
    sample = {"authHeader": "private-value", "monkey": "private-value",
              "text": "test_module.py::test_case[password=private-value]",
              "url": "https://example.invalid/?signature=private-value&item=safe"}
    assert load(number).redact_stop_report(sample) == redact_stop_report(sample)
    assert "private-value" not in json.dumps(load(number).redact_stop_report(sample))


@pytest.mark.parametrize(("classname", "name", "expected"), [
    ("tests.test_one", "test_case", "tests/test_one.py::test_case"),
    ("tests.test_one.TestGroup", "test_case[a.b]", "tests/test_one.py::TestGroup::test_case[a.b]"),
])
def test_junit_ids_can_be_replayed(classname, name, expected):
    script = load(3)
    case = fromstring(f'<testcase classname="{classname}" name="{name}"/>')
    assert script.test_id(case, ["tests/test_one.py"]) == expected
    with pytest.raises(ValueError):
        script.test_id(case, ["unrelated.py"])


def test_revert_receipt_preserves_raw_suite_and_witness_ids(tmp_path, monkeypatch):
    script = load(3)
    base, fix = "a" * 40, "b" * 40
    node = "tests/test_example.py::TestExample::test_fix"

    def fake_git(root, *args):
        if args[0] == "rev-parse":
            return base if args[-1].startswith(base) else fix
        if args[0] == "diff":
            return "example.py\0tests/test_example.py\0"
        if args[0] == "ls-tree":
            return "example.py\0"
        return ""

    monkeypatch.setattr(script, "git", fake_git)
    monkeypatch.setattr(script, "suite_for", lambda *_: ["tests/test_example.py"])
    calls = []
    clock, timeouts = [0], []
    monkeypatch.setattr(script.time, "monotonic", lambda: clock[0])

    def runner(worktree, command, tests, temp, *, timeout, fallback):
        assert 0 < timeout <= 900
        timeouts.append(timeout)
        clock[0] += 100
        calls.append((worktree.name, tests))
        failed = worktree.name == "reverted"
        return int(failed), [(node, "failed" if failed else "passed")]

    monkeypatch.setattr(script, "test_exit", runner)
    fields = {"named_failed_when_reverted": []}
    args = SimpleNamespace(repo_path=str(tmp_path), base_commit=base, fix_commit=fix,
                           test_cmd="python -m pytest {tests}", named_test=[node], import_regex=None)
    assert script.check(args, fields) == 0
    assert fields["touched_modules"] == ["example.py"]
    assert fields["relevant_test_files"] == ["tests/test_example.py"]
    assert fields["suite_test_names"] == fields["named_failed_when_reverted"] == [node]
    assert timeouts == [900, 800, 700]
    assert fields["suite_total"] == fields["suite_passed_count"] == 1
    assert [name for name, _ in calls] == ["fixed", "fixed", "reverted"]


def test_darwin_profile_has_python_startup_permissions_without_fork(tmp_path, monkeypatch):
    script = load(3)
    monkeypatch.setattr(script.sys, "platform", "darwin")
    monkeypatch.setattr(script.Path, "is_file", lambda path: str(path) == "/usr/bin/sandbox-exec")
    argv, _ = script.isolated_command([sys.executable, "-c", "pass"], tmp_path)
    assert argv[:2] == ["/usr/bin/sandbox-exec", "-p"]
    profile = argv[2]
    assert ('(allow file-read* (literal "/") (literal "/private") '
            '(subpath "/private/var/db/dyld") (subpath "/dev"))') in profile
    assert script.MACH_LOOKUP_GLOBAL_NAMES == ()
    assert "(deny default)" in profile and "(allow network" not in profile
    assert "(allow mach-lookup" not in profile
    assert [line for line in profile.splitlines() if "file-write" in line] == [
        '(allow file-write* (subpath ' + json.dumps(str(tmp_path.resolve())) + ') (literal "/dev/null"))']
    assert "process-fork" not in profile
    assert '(subpath ' + json.dumps(str(tmp_path.resolve())) + ')' in profile


@pytest.mark.parametrize("failure", [None, 134, OSError("private diagnostic")])
def test_confinement_probe_reports_only_safe_startup_reason(tmp_path, monkeypatch, failure):
    script = load(3)

    def probe(argv, worktree, temp, **kwargs):
        assert argv == [sys.executable, "-c", "pass"]
        assert worktree == temp == tmp_path
        if isinstance(failure, OSError):
            raise failure
        return subprocess.CompletedProcess(argv, failure or 0, "", "private diagnostic")

    monkeypatch.setattr(script, "isolated_run", probe)
    reason = script.confinement_probe(tmp_path)
    assert reason == ("Confinement probe failed: OSError" if isinstance(failure, OSError)
                      else f"Confinement probe exited {failure}" if failure else None)


def test_actual_pytest_junit_preserves_replayable_class_and_parameter_ids(tmp_path, monkeypatch):
    script = load(3)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    # The child exits itself; this test never signals a process.
    monkeypatch.setattr(script.os, "killpg", lambda *_: None)
    source = tmp_path / "test_example.py"
    source.write_text("import pytest\nclass TestExample:\n"
                      "    @pytest.mark.parametrize('value', [1, 2])\n"
                      "    def test_fix(self, value): assert value > 0\n")
    command = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", "{tests}"]
    code, cases = script.test_exit(tmp_path, command, [source.name], tmp_path)
    assert code == 0
    assert cases == [("test_example.py::TestExample::test_fix[1]", "passed"),
                     ("test_example.py::TestExample::test_fix[2]", "passed")]
    code, rerun = script.test_exit(tmp_path, command, [cases[0][0]], tmp_path)
    assert code == 0 and rerun == [cases[0]]


def test_runner_startup_failure_keeps_safe_diagnostics(tmp_path, monkeypatch, capsys):
    script = load(3)
    def blocked(*args, **kwargs):
        assert kwargs["capture"] is True
        return subprocess.CompletedProcess(args[0], 71, "", "sandbox_apply: Operation not permitted; token=private-value; Synthetic Person")
    monkeypatch.setattr(script, "isolated_run", blocked)
    with pytest.raises(ValueError, match="exited 71.*sandbox_apply: Operation not permitted") as error:
        script.test_exit(tmp_path, [sys.executable, "{tests}"], ["test_example.py"], tmp_path)
    assert "private-value" not in str(error.value)
    output = capsys.readouterr().err
    assert output.strip() == str(error.value)
    assert "private-value" not in output and "Synthetic Person" not in output
