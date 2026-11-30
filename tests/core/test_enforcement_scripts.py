"""Subprocess checks for the five standalone enforcement scripts."""

import json
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


def run_script(number, args, expected):
    matches = list(SCRIPTS.glob(f"enforce_{number}_*.py"))
    assert len(matches) == 1
    result = subprocess.run([sys.executable, str(matches[0]), *map(str, args)],
                            capture_output=True, text=True, timeout=35)
    assert result.returncode == expected, (result.stdout, result.stderr)
    assert len(result.stdout.splitlines()) == 1
    assert result.stderr.strip()
    return json.loads(result.stdout)


def git(root, *args):
    result = subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True)
    return result.stdout.strip()


def synthetic_commit(root, message):
    tree = git(root, "write-tree")
    parent = subprocess.run(["git", "-C", str(root), "rev-parse", "--verify", "HEAD"], capture_output=True, text=True)
    args = ["commit-tree", tree, "-m", message]
    if parent.returncode == 0:
        args += ["-p", parent.stdout.strip()]
    sha = git(root, "-c", "user.name=Synthetic Test", "-c", "user.email=test@example.invalid", *args)
    git(root, "update-ref", "HEAD", sha)
    return sha


@pytest.fixture()
def repository(tmp_path):
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-q", "--initial-branch=main")
    git(origin, "config", "user.name", "Synthetic Test")
    git(origin, "config", "user.email", "test@example.invalid")
    (origin / "example.py").write_text("VALUE = False\n")
    git(origin, "add", "example.py")
    synthetic_commit(origin, "broken")
    base = git(origin, "rev-parse", "HEAD")
    (origin / "example.py").write_text("VALUE = True\n")
    (origin / "test_example.py").write_text("from example import VALUE\n\ndef test_fix():\n    assert VALUE\n")
    git(origin, "add", ".")
    synthetic_commit(origin, "fix")
    fixed = git(origin, "rev-parse", "HEAD")
    checkout = tmp_path / "checkout"
    git(tmp_path, "clone", "-q", str(origin), str(checkout))
    git(checkout, "config", "user.name", "Synthetic Test")
    git(checkout, "config", "user.email", "test@example.invalid")
    synthetic_commit(checkout, "local descendant")
    ahead = git(checkout, "rev-parse", "HEAD")
    git(checkout, "remote", "set-url", "origin", "../origin")
    (checkout / "example.py").write_text("VALUE = 'unsaved'\n")
    (checkout / "test_example.py").write_text("# staged\n")
    git(checkout, "add", "test_example.py")
    return checkout, base, fixed, ahead


def _repo_state(checkout):
    return (git(checkout, "status", "--porcelain"), git(checkout, "diff", "--cached"),
            git(checkout, "for-each-ref"), git(checkout, "worktree", "list", "--porcelain"),
            (checkout / "example.py").read_bytes())


def test_ancestry_leaves_the_source_repository_unchanged(repository):
    checkout, _, fixed, ahead = repository
    before = _repo_state(checkout)
    assert run_script(1, (checkout, fixed), 0)["is_ancestor"]
    assert run_script(1, (checkout, ahead), 1)["is_ancestor"] is False
    assert run_script(1, (checkout, "000000000"), 2)["result"] == "blocked"
    assert _repo_state(checkout) == before


def test_literal_matches_are_exact_and_values_do_not_leak(tmp_path):
    literals, quote, transcript = (tmp_path / name for name in ("literals", "quote", "transcript"))
    literals.write_bytes(b"must Preserve Space  \r\n")
    quote.write_bytes(b"Please: must Preserve Space  \n")
    transcript.write_bytes(b"ticket 001\n" + quote.read_bytes() + b"end")
    assert run_script(2, (literals, quote, "--transcript", transcript), 0)["quote_in_transcript"]
    literals.write_bytes(b"client-personal-data-should-not-print\n")
    result = run_script(2, (literals, quote), 1)
    assert result["missing"] == [1]
    assert "client-personal-data" not in json.dumps(result)
    assert run_script(2, (literals, tmp_path / "missing"), 2)["result"] == "blocked"


def test_revert_proof_uses_scratch_worktrees(repository):
    checkout, base, fixed, ahead = repository
    before = _repo_state(checkout)
    command = f"{sys.executable} -m pytest -p no:cacheprovider -q {{tests}}"
    options = ("--test-cmd", command, "--named-test", "test_example.py::test_fix")
    result = run_script(3, (checkout, base, fixed, *options), 0)
    assert result["suite_total"] == 1
    assert result["named_failed_when_reverted"] == ["test_example.py::test_fix"]
    assert run_script(3, (checkout, base, ahead, "--test-cmd", "/usr/bin/false {tests}",
                          "--named-test", "test_example.py::test_fix"), 2)["suite_passed"] is None
    assert run_script(3, (checkout, fixed, ahead, *options), 2)["suite_total"] == 0
    assert _repo_state(checkout) == before


def test_revert_proof_preserves_named_evidence_when_the_suite_is_red(repository):
    checkout, base, _, _ = repository
    origin = checkout.parent / "origin"
    document = origin / "test_unrelated.py"
    document.write_text("from example import VALUE\n\ndef test_unrelated():\n    assert False\n")
    git(origin, "add", document.name)
    synthetic_commit(origin, "pre-existing suite failure")
    git(checkout, "fetch", "origin")
    fix = git(checkout, "rev-parse", "origin/main")
    before = _repo_state(checkout)
    result = run_script(3, (checkout, base, fix, "--test-cmd", f"{sys.executable} -m pytest -q {{tests}}",
                            "--named-test", "test_example.py::test_fix"), 1)
    assert result["suite_passed"] is False
    assert result["named_failed_when_reverted"] == ["test_example.py::test_fix"]
    assert _repo_state(checkout) == before


def test_revert_proof_does_not_run_python_support_modules_directly(repository):
    checkout, base, _, _ = repository
    origin = checkout.parent / "origin"
    tests = origin / "tests"
    tests.mkdir()
    (tests / "urls.py").write_text("from example import VALUE\nraise AssertionError('URL fixture loaded directly')\n")
    (tests / "tests.py").write_text("from example import VALUE\n\ndef test_current():\n    assert VALUE\n")
    git(origin, "add", "tests")
    synthetic_commit(origin, "add test support")
    git(checkout, "fetch", "origin")
    fix = git(checkout, "rev-parse", "origin/main")

    result = run_script(3, (
        checkout, base, fix, "--test-cmd", f"{sys.executable} -m pytest -q {{tests}}",
        "--named-test", "tests/tests.py::test_current",
    ), 0)

    assert result["relevant_test_files"] == ["test_example.py", "tests/tests.py"]
    assert result["named_failed_when_reverted"] == ["tests/tests.py::test_current"]


def test_deployment_check_reads_loopback_and_refuses_redirects(repository):
    checkout, base, fixed, ahead = repository
    base_state = _repo_state(checkout)
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            calls.append(self.path)
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "/head")
                self.end_headers()
                return
            commit = {"/head": fixed, "/base": base, "/ahead": ahead}[self.path]
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({"commit": commit}).encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever)
        worker.start()
        url = f"http://127.0.0.1:{server.server_port}"
        try:
            assert run_script(4, (checkout, "synthetic", "--url", url + "/head"), 0)["match"]
            assert run_script(4, (checkout, "synthetic", "--url", url + "/base"), 1)["match"] is False
            assert run_script(4, (checkout, "synthetic", "--url", url + "/ahead", "--fix-commit", fixed,
                                  "--accept-descendant"), 0)["descendant"]
            assert run_script(4, (checkout, "synthetic", "--url", url + "/redirect"), 2)["result"] == "blocked"
        finally:
            server.shutdown()
            worker.join(timeout=5)
    assert calls == ["/head", "/base", "/ahead", "/redirect"]
    assert _repo_state(checkout) == base_state


def test_claims_reject_false_completion_and_stop_honestly(tmp_path):
    def put(name, payload):
        path = tmp_path / (name + ".json")
        path.write_text(json.dumps(payload))
        return path

    head = "1" * 40
    receipt = {"result": "pass", "timestamp_utc": "2026-01-01T00:00:00+00:00", "main_head": head}
    ancestry = put("ancestry", {**receipt, "check": "ancestry", "is_ancestor": True, "fix_commit": head})
    deploy = put("deploy", {**receipt, "check": "live_deploy", "match": True, "deployed_commit": head})
    stopped = put("stopped", {"run_status": "round_limit"})
    complete = put("completed", {"run_status": "completed"})
    report = put("report", {"status": "complete", "items": [{"id": "test", "state": "done", "live": True}]})
    assert run_script(5, (report, ancestry, deploy, complete), 0)["result"] == "pass"
    local_report = put("local-report", {"status": "complete", "items": [{"id": "test", "state": "done", "live": False}]})
    assert run_script(5, (local_report, ancestry, "-", complete), 0)["input_sha256"]["deploy"] is None
    assert run_script(5, (report, ancestry, "-", complete), 1)["contradictions"] == [
        {"id": 1, "rule": "live_requires_deploy_read"},
    ]
    ancestry_failed = put("outside-main", {**receipt, "check": "ancestry", "result": "fail",
                                           "is_ancestor": False, "fix_commit": head})
    assert run_script(5, (local_report, ancestry_failed, "-", complete), 1)["contradictions"] == [
        {"id": 1, "rule": "done_requires_ancestry"},
    ]
    assert run_script(5, (report, ancestry, deploy, stopped), 1)["contradictions"]
    incomplete = put("partial", {"status": "INCOMPLETE", "items": [{"id": "test", "state": "not-done", "live": False}]})
    assert run_script(5, (incomplete, ancestry, deploy, stopped), 2)["result"] == "incomplete"
    assert run_script(5, (incomplete, ancestry, deploy, complete), 2)["result"] == "incomplete"
    for state in ("paused", "cancelled", "crashed"):
        ended = put("ended", {"run_status": state})
        assert run_script(5, (report, ancestry, deploy, ended), 1)["contradictions"]
        assert run_script(5, (incomplete, ancestry, deploy, ended), 2)["run_status"] == state
    assert run_script(5, (incomplete, ancestry, tmp_path / "missing", stopped), 2)["result"] == "blocked"
    invalid_deploy = put("invalid-deploy", {**receipt, "check": "live_deploy", "match": False, "deployed_commit": head})
    assert run_script(5, (report, ancestry, invalid_deploy, complete), 2)["result"] == "blocked"
