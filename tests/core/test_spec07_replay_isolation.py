"""Offline command confinement and before/after replay, no git writes or network."""
import io
import hashlib
import json
import re
import subprocess
import sys
import tarfile
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import enforce_3_revert_test as runner
from distr.core.mempalace.selfimprove import review_gates
from tests.core.test_ticket_validation import evidence


@pytest.mark.parametrize("mach_names", [(), ("synthetic.test.service",)])
def test_macos_profile_and_environment_confine_child(tmp_path, monkeypatch, mach_names):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(runner, "MACH_LOOKUP_GLOBAL_NAMES", mach_names)
    monkeypatch.setattr(runner.Path, "is_file", lambda path: str(path) == "/usr/bin/sandbox-exec")
    monkeypatch.setenv("DATABASE_URL", "synthetic-secret")
    monkeypatch.setenv("DECISIONS_DB_DIR", "/live-state")
    monkeypatch.setenv("PYTHONPATH", "/live-code")
    native_env = {"QT_QPA_PLATFORM": "offscreen", "KMP_DUPLICATE_LIB_OK": "TRUE",
                  "OMP_NUM_THREADS": "1", "KMP_INIT_AT_FORK": "FALSE"}
    for key, value in native_env.items():
        monkeypatch.setenv(key, value)
    argv, env = runner.isolated_command([sys.executable, "-c", "pass"], tmp_path)
    assert argv[0] == "/usr/bin/sandbox-exec"
    profile = argv[2]
    assert "(deny default)" in profile and "(allow network" not in profile
    assert "(allow mach-lookup)" not in profile and "(allow process*)" not in profile
    assert [line for line in profile.splitlines() if "mach-lookup" in line] == [
        '(allow mach-lookup (global-name ' + json.dumps(name) + '))' for name in mach_names]
    assert re.findall(r'\(allow file-write[^\n]*', profile) == [
        '(allow file-write* (subpath ' + json.dumps(str(tmp_path.resolve())) + ') (literal "/dev/null"))']
    assert "process-fork" not in profile
    assert '(subpath "/opt/homebrew/opt")' in profile
    assert '(subpath "/opt/homebrew/Cellar")' in profile
    assert str(tmp_path.resolve()) in profile
    assert "/live-state" not in profile and "/.decisions" not in profile
    assert "DATABASE_URL" not in env and "DECISIONS_DB_DIR" not in env and "PYTHONPATH" not in env
    assert env["HOME"] == str(tmp_path.resolve() / "home")
    assert {key: env[key] for key in native_env} == native_env


def test_no_unconfined_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "unsupported")
    with pytest.raises(OSError, match="confinement"):
        runner.isolated_command([sys.executable], tmp_path)


@pytest.mark.parametrize("program", ["node", "npm", "/opt/homebrew/bin/npx"])
def test_macos_node_does_not_read_host_openssl_configuration(tmp_path, monkeypatch, program):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(runner.Path, "is_file", lambda path: str(path) == "/usr/bin/sandbox-exec")
    monkeypatch.setenv("OPENSSL_CONF", "/live-state/openssl.cnf")
    args, env = runner.isolated_command([program, "--version"], tmp_path)
    assert args[3:] == [program, "--version"]
    assert env["OPENSSL_CONF"] == "/dev/null"
    assert "/live-state" not in args[2]
    assert ('(subpath "/opt/homebrew/lib/node_modules/npm")' in args[2]) == (program != "node")
    assert '(subpath "/opt/homebrew/lib/node_modules")' not in args[2]
    assert "process-fork" not in args[2] and "(allow network" not in args[2]


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS framework Python launcher")
def test_framework_python_bypasses_wrapper_and_preserves_venv(tmp_path):
    framework = Path(sys.base_prefix) / "Resources/Python.app/Contents/MacOS/Python"
    if not framework.is_file():
        pytest.skip("Python is not a framework build")
    code = "import sys,pytest,json; print(json.dumps([sys.executable,sys.prefix,pytest.__version__]))"
    argv, env = runner.isolated_command([sys.executable, "-c", code], tmp_path)
    assert argv[3:] == [str(framework), "-c", code]
    assert env["__PYVENV_LAUNCHER__"] == sys.executable
    assert "process-fork" not in argv[2] and "(deny default)" in argv[2]
    # Only this fixed trusted startup probe bypasses the outer sandbox-exec.
    result = subprocess.run(argv[3:], env=env, cwd=tmp_path, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [sys.executable, sys.prefix, pytest.__version__]
    other, other_env = runner.isolated_command(["/usr/bin/true"], tmp_path)
    assert other[3:] == ["/usr/bin/true"] and "__PYVENV_LAUNCHER__" not in other_env


def test_no_confinement_is_incomplete_not_false_gate_failure(tmp_path, monkeypatch):
    def unavailable(*args):
        raise OSError("OS confinement unavailable")
    assert review_gates._evaluate(unavailable, tmp_path, {}, {}) == "blocked"


def test_worker_replay_repository_cannot_replace_execution_scope(evidence, monkeypatch):
    from tests.core.test_spec03_closeout import _canonical_commands
    directory, packet, _, _ = evidence
    _canonical_commands(directory, packet)
    monkeypatch.setattr(review_gates, "_trusted_repository", lambda packet: "/trusted/execution")
    assert review_gates._replay_config(directory, packet)["repo"] == "/trusted/execution"


def test_reproduction_cannot_substitute_a_different_criterion_command(tmp_path, monkeypatch):
    packet = {"contract": {"criteria": {"1": {"command": "verify requested behavior"}}}, "proof": {
        "before_reproduction": {"command": "verify unrelated behavior"},
        "after_reproduction": {"command": "verify unrelated behavior"}}}
    monkeypatch.setattr(review_gates.subprocess, "run", lambda *args, **kwargs: pytest.fail("must not execute"))
    assert review_gates._reproduce(tmp_path, packet, {}) == "fail"


def test_untrusted_output_is_bounded_and_owned_child_is_stopped(tmp_path, monkeypatch):
    process = SimpleNamespace(pid=987654, returncode=0, stdout=io.BytesIO(b"x" * (1024 * 1024 + 1)),
                              stderr=io.BytesIO(b""), wait=lambda **kwargs: 0)
    monkeypatch.setattr(runner, "isolated_command", lambda argv, temp: (argv, {}))
    monkeypatch.setattr(runner.subprocess, "Popen", lambda *args, **kwargs: process)
    stopped = []
    monkeypatch.setattr(runner.os, "killpg", lambda pid, sig: stopped.append(pid))
    with pytest.raises(OSError, match="bounded"):
        runner.isolated_run(["synthetic-runner"], tmp_path, tmp_path, capture=True)
    assert stopped and set(stopped) == {process.pid}


def test_confined_verification_cancellation_stops_only_its_owned_process(tmp_path, monkeypatch):
    cancelled = threading.Event()
    waited, stopped = [], []
    def wait(**kwargs):
        waited.append(kwargs)
        if kwargs:
            cancelled.set()
            raise subprocess.TimeoutExpired("synthetic", .2)
        return 0
    process = SimpleNamespace(pid=987654, returncode=0, wait=wait)
    monkeypatch.setattr(runner, "isolated_command", lambda argv, temp: (argv, {}))
    monkeypatch.setattr(runner.subprocess, "Popen", lambda *args, **kwargs: process)
    monkeypatch.setattr(runner.os, "killpg", lambda pid, sig: stopped.append(pid))
    with pytest.raises(InterruptedError, match="cancelled"):
        runner.isolated_run(["synthetic-runner"], tmp_path, tmp_path, cancellation_event=cancelled)
    assert waited == [{"timeout": .2}, {}] and stopped == [process.pid]
    monkeypatch.setattr(runner.subprocess, "Popen", lambda *args, **kwargs: pytest.fail("must not launch"))
    with pytest.raises(InterruptedError, match="before launch"):
        runner.isolated_run(["synthetic-runner"], tmp_path, tmp_path, cancellation_event=cancelled)


@pytest.mark.parametrize("codes,expected", [([1, 0], "pass"), ([0, 0], "fail"), ([1, 1], "fail"), ([2, 0], "blocked")])
def test_reproduction_runs_archived_base_and_fix_with_same_command(tmp_path, monkeypatch, codes, expected):
    for label in ("before", "after"):
        (tmp_path / f"reproduction-{label}.json").write_text("original artifact")
    packet = {"base_commit": "a" * 40, "head_commit": "b" * 40, "proof": {},
              "contract": {"criteria": {"1": {"command": "verify widget"}}}}
    for label in ("before", "after"):
        assert (tmp_path / f"reproduction-{label}.json").read_text() == "original artifact"
        packet["proof"][label + "_reproduction"] = {
            "command": "verify widget", "environment": "dev", "environment_kind": "dev"}
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        data = b"synthetic fixture"
        info = tarfile.TarInfo("fixture")
        info.size = len(data)
        archive.addfile(info, io.BytesIO(data))
    archived, executions = [], []
    def archive(argv, **kwargs):
        archived.append(argv)
        kwargs["stdout"].write(buffer.getvalue())
        return subprocess.CompletedProcess(argv, 0, buffer.getvalue(), b"")
    def execute(argv, root, temp, **kwargs):
        executions.append((argv, root.parent.name))
        assert temp == root.parent
        assert (root / "fixture").read_bytes() == data
        return subprocess.CompletedProcess(argv, codes[len(executions) - 1], "password=synthetic-secret", "")
    monkeypatch.setattr(review_gates.subprocess, "run", archive)
    monkeypatch.setattr(runner, "isolated_run", execute)
    assert review_gates._reproduce(tmp_path, packet, {"repo": "/synthetic/repo"}) == expected
    assert [argv[-1] for argv in archived] == [packet["base_commit"], packet["head_commit"]]
    assert executions == [(["verify", "widget"], "before"), (["verify", "widget"], "after")]
    for label in ("before", "after"):
        text = next(tmp_path.glob(f"replay-reproduction-{label}-*.json")).read_text()
        assert "synthetic-secret" not in text
        assert json.loads(text)["environment"] == "dev"
        receipt = packet["proof"]["reproduction_replay"][label]
        assert review_gates.validation._artifact(tmp_path, receipt).read_text() == text


@pytest.mark.parametrize("code,expected", [(0, "pass"), (1, "fail"), (2, "blocked")])
def test_each_captured_criterion_has_independent_bounded_process_evidence(tmp_path, monkeypatch, code, expected):
    packet = {"head_commit": "b" * 40, "proof": {}, "contract": {
        "environments": ["dev"], "criteria": {"1": {"command": "verify widget"},
                                                "2": {"command": "verify empty state"}}}}
    calls = []
    def execute(repo, commit, command, root, temp, deadline, environment, kind):
        calls.append((repo, commit, command, root, deadline))
        assert environment == kind == "dev" and root.is_dir()
        return {"command": command, "head_commit": commit, "completed_at_utc": "2026-11-30T08:00:00+00:00",
                "exit_code": code, "result": expected, "stdout": "password=synthetic-secret"}
    monkeypatch.setattr(review_gates, "_run_archived", execute)
    assert review_gates._criteria(tmp_path, packet, {"repo": "/trusted/repo"}) == expected
    assert [row[2] for row in calls] == ["verify widget", "verify empty state"]
    assert calls[0][3] != calls[1][3] and calls[0][4] == calls[1][4]
    for key, reference in packet["proof"]["criteria_replay"].items():
        raw = review_gates.validation._artifact(tmp_path, reference).read_text()
        assert "synthetic-secret" not in raw
        receipt = json.loads(raw)
        assert receipt["criterion_id"] == key and receipt["check"] == "criterion"


@pytest.mark.parametrize("subdirectory", ["frontend", "../outside", "linked", "/"])
def test_archived_replay_resolves_only_contained_working_directories(tmp_path, monkeypatch, subdirectory):
    root = tmp_path / "archive"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    archive_bytes = io.BytesIO()
    with tarfile.open(fileobj=archive_bytes, mode="w") as archive:
        frontend = tarfile.TarInfo("frontend")
        frontend.type = tarfile.DIRTYPE
        archive.addfile(frontend)
    (root / "linked").symlink_to(outside, target_is_directory=True)

    def archive(_argv, **kwargs):
        kwargs["stdout"].write(archive_bytes.getvalue())

    executions = []

    def execute(argv, cwd, temp, **_kwargs):
        executions.append((argv, cwd, temp))
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(review_gates.subprocess, "run", archive)
    monkeypatch.setattr(runner, "isolated_run", execute)
    command = f"cd {subdirectory} && npm run build"

    def replay():
        return review_gates._run_archived("/repo", "a" * 40, command, root, tmp_path,
                                          review_gates.time.monotonic() + 10, "dev", "dev")

    if subdirectory == "frontend":
        receipt = replay()
        assert executions == [(["npm", "run", "build"], root / "frontend", tmp_path)]
        assert receipt["command"] == command and receipt["working_directory"] == "frontend"
    else:
        with pytest.raises(OSError, match="working directory"):
            replay()
        assert executions == []


@pytest.mark.parametrize("drift", [None, "content", "mode", "symlink"])
def test_archived_replay_overlays_only_authenticated_working_files(tmp_path, monkeypatch, drift):
    live = tmp_path / "working"
    live.mkdir()
    target = live / "approved.py"
    target.write_bytes(b"verified candidate")
    (live / "unrelated.py").write_bytes(b"outside ticket scope")
    files = {
        "approved.py": {"sha256": hashlib.sha256(target.read_bytes()).hexdigest(), "mode": target.stat().st_mode},
        "removed.py": {"sha256": None, "mode": None},
    }
    if drift == "content":
        target.write_bytes(b"replacement candidate")
    elif drift == "mode":
        target.chmod(0o700)
    elif drift == "symlink":
        target.unlink()
        target.symlink_to(live / "unrelated.py")

    archived = io.BytesIO()
    with tarfile.open(fileobj=archived, mode="w") as archive:
        for name in ("approved.py", "removed.py"):
            baseline = b"baseline"
            info = tarfile.TarInfo(name)
            info.size = len(baseline)
            archive.addfile(info, io.BytesIO(baseline))
    monkeypatch.setattr(review_gates.subprocess, "run",
                        lambda argv, **kwargs: kwargs["stdout"].write(archived.getvalue()))
    observed = []

    def execute(argv, cwd, temp, **_kwargs):
        observed.append(argv)
        assert (cwd / "approved.py").read_bytes() == b"verified candidate"
        assert not (cwd / "removed.py").exists()
        assert not (cwd / "unrelated.py").exists()
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(runner, "isolated_run", execute)
    checkout = tmp_path / "archive"
    checkout.mkdir()

    def replay():
        return review_gates._run_archived(str(live), "a" * 40, "verify candidate", checkout, tmp_path,
                                          review_gates.time.monotonic() + 10, "dev", "dev",
                                          working_files=files)

    if drift:
        with pytest.raises(OSError, match="working candidate"):
            replay()
        assert observed == []
    else:
        assert replay()["result"] == "pass"
        assert observed == [["verify", "candidate"]]
        assert target.read_bytes() == b"verified candidate"


def test_landing_read_endpoint_must_match_captured_contract(tmp_path, monkeypatch):
    packet = {"head_commit": "b" * 40, "contract": {"read_only": False, "land_on": ["production"],
              "environment_read_urls": {"production": "https://synthetic.invalid/deploy-id"}}}
    monkeypatch.setattr(review_gates.validation, "_g3", lambda *args: None)
    calls = []
    monkeypatch.setattr(review_gates, "_script", lambda script, *args, **kwargs: calls.append(script) or "pass")
    assert review_gates._g3(tmp_path, packet, {"repo": "/trusted/repo", "read_urls": {
        "production": "http://127.0.0.1/fabricated"}}) == "blocked"
    assert calls == ["enforce_1_ancestry.py"]
