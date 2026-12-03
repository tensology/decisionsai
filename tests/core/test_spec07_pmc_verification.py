"""Working-source verification mocks confinement; it never launches a child or browser."""
import asyncio
import subprocess
import threading

import pytest

from scripts import enforce_3_revert_test as runner
from distr.core.workflow import pmc_verification
from distr.core.turn_runtime.project_tools import ProjectToolExecutor
from tests.core.test_spec02_closeout import preflight


def test_dirty_source_is_verified_in_scratch_with_no_secrets_metadata_or_source_writes(preflight, monkeypatch):
    root, record = preflight
    (root / "page.txt").write_text("actual dirty requested content")
    (root / ".env.local").write_text("SYNTHETIC_SECRET=not-for-copying")
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("metadata")
    (root / "db.sqlite3").write_text("synthetic database")
    (root / "node_modules").mkdir()
    (root / "node_modules" / "vendor.js").write_text("vendor")
    (root / "outside-link").symlink_to(root.parent)
    calls = []
    def confined(argv, worktree, temp, **kwargs):
        calls.append((argv, worktree))
        assert worktree != root and worktree.is_relative_to(temp)
        assert (worktree / "page.txt").read_text() == "actual dirty requested content"
        assert not any((worktree / name).exists() for name in (".env.local", ".git", "db.sqlite3", "node_modules", "outside-link"))
        (worktree / "verification-output.txt").write_text("child produces scratch output")
        return subprocess.CompletedProcess(argv, 0, "verified synthetic working source", "")
    monkeypatch.setattr(runner, "isolated_run", confined)
    process, receipt = pmc_verification.run_verification(root, "npm run build", timeout=10, cancel_event=threading.Event())
    assert process.returncode == 0 and len(calls) == 1
    assert receipt["kind"] == "uncommitted_working_snapshot" and receipt["source_unchanged"] is True
    assert receipt["snapshot_inputs_unchanged"] is True
    assert len(receipt["snapshot_sha256"]) == 64
    assert (root / "page.txt").read_text() == "actual dirty requested content"
    assert not calls[0][1].exists()


def test_native_pmc_command_uses_confined_snapshot_and_returns_honest_receipt(preflight, monkeypatch):
    root, record = preflight
    def confined(argv, worktree, temp, **kwargs):
        assert (worktree / "page.txt").read_text() == "before"
        return subprocess.CompletedProcess(argv, 0, "synthetic verified", "")
    monkeypatch.setattr(runner, "isolated_run", confined)
    tools = ProjectToolExecutor(str(root), pmc_preflight=record)
    result = asyncio.run(tools.execute("run_command", {"command": "npm run build"}))
    assert result.status == "success"
    assert result.output["verification_snapshot"]["source_unchanged"] is True
    assert "No committed, deployed or live result" in result.output["verification_snapshot"]["limitations"]


@pytest.mark.parametrize("command", ["git commit -am x", "git push", "./deploy.sh", "curl https://example.invalid", "python manage.py dumpdata", "pg_dump synthetic", "pg_dumpall", "mysqldump db", "sqlite3 site.db .dump"])
def test_forbidden_actions_never_reach_a_child(preflight, monkeypatch, command):
    monkeypatch.setattr(runner, "isolated_run", lambda *args, **kwargs: pytest.fail("No child may start"))
    with pytest.raises(ValueError, match="PMC command refused"):
        pmc_verification.run_verification(preflight[0], command, timeout=10, cancel_event=threading.Event())


def test_missing_confinement_has_no_host_fallback(preflight, monkeypatch):
    def unavailable(*args, **kwargs):
        raise OSError("No supported confinement")
    monkeypatch.setattr(runner, "isolated_run", unavailable)
    with pytest.raises(OSError, match="confinement"):
        pmc_verification.run_verification(preflight[0], "npm run build", timeout=10, cancel_event=threading.Event())


def test_source_change_during_verification_invalidates_result(preflight, monkeypatch):
    root, _ = preflight
    def concurrent_change(*args, **kwargs):
        (root / "page.txt").write_text("another developer edit")
        return subprocess.CompletedProcess([], 0, "synthetic", "")
    monkeypatch.setattr(runner, "isolated_run", concurrent_change)
    with pytest.raises(ValueError, match="source changed"):
        pmc_verification.run_verification(root, "npm run build", timeout=10, cancel_event=threading.Event())
    assert (root / "page.txt").read_text() == "another developer edit"


def test_original_mode_change_invalidates_verification(preflight, monkeypatch):
    root, _ = preflight
    page = root / "page.txt"
    page.chmod(0o644)

    def concurrent_change(*args, **kwargs):
        page.chmod(0o755)
        return subprocess.CompletedProcess([], 0, "synthetic", "")

    monkeypatch.setattr(runner, "isolated_run", concurrent_change)
    with pytest.raises(ValueError, match="source changed"):
        pmc_verification.run_verification(root, "npm run build", timeout=10, cancel_event=threading.Event())


@pytest.mark.parametrize("change", ["content", "mode", "delete"])
def test_changed_scratch_input_invalidates_verification(preflight, monkeypatch, change):
    root, _ = preflight
    (root / "page.txt").chmod(0o644)

    def altered_input(argv, worktree, temp, **kwargs):
        page = worktree / "page.txt"
        if change == "content":
            page.write_text("the command rewrote a supplied input")
        elif change == "mode":
            page.chmod(0o755)
        else:
            page.unlink()
        return subprocess.CompletedProcess(argv, 0, "synthetic", "")

    monkeypatch.setattr(runner, "isolated_run", altered_input)
    with pytest.raises(ValueError, match="snapshot input changed"):
        pmc_verification.run_verification(root, "npm run build", timeout=10, cancel_event=threading.Event())


def test_cancellation_event_reaches_confined_runner(preflight, monkeypatch):
    cancellation = threading.Event()
    def cancelled(*args, **kwargs):
        assert kwargs["cancellation_event"] is cancellation
        cancellation.set()
        raise InterruptedError("synthetic cancellation")
    monkeypatch.setattr(runner, "isolated_run", cancelled)
    with pytest.raises(InterruptedError):
        pmc_verification.run_verification(preflight[0], "npm run build", timeout=10, cancel_event=cancellation)


def test_symlink_swap_cannot_make_snapshot_read_outside_source(preflight, monkeypatch):
    root, _ = preflight
    outside = root.parent / "synthetic-outside.txt"
    outside.write_text("not source material")
    observed = pmc_verification.os.stat
    swapped = False
    def swap(name, *args, **kwargs):
        nonlocal swapped
        result = observed(name, *args, **kwargs)
        if name == "page.txt" and kwargs.get("dir_fd") is not None and not swapped:
            swapped = True
            (root / "page.txt").unlink()
            (root / "page.txt").symlink_to(outside)
        return result
    monkeypatch.setattr(pmc_verification.os, "stat", swap)
    with pytest.raises(OSError):
        pmc_verification._snapshot(root)


def test_snapshot_collection_obeys_shared_deadline(preflight):
    with pytest.raises(ValueError, match="shared time bound"):
        pmc_verification._snapshot(preflight[0], deadline=0)
