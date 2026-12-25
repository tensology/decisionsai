"""Trust Kernel tool-boundary enforcement for files, shell, network and secrets."""

from __future__ import annotations

import pytest

from distr.core.trust.capabilities import CapabilityDenied
from distr.core.trust.context import capability_context, enforce_active_capability
from distr.core.trust.contract import compile_trust_contract
from distr.core.trust.gate import authorize_execution


def _token(**overrides):
    item = {
        "id": "wi-boundary",
        "goal": "Update project files",
        "project_id": 7,
        "allowed_read_paths": ["."],
        "allowed_write_paths": ["src"],
    }
    item.update(overrides)
    contract = compile_trust_contract(item, read_only=bool(item.get("read_only")))
    gate = authorize_execution(contract, action="start_turn", mode="enforce")
    return gate["token"]


def test_project_tool_executor_enforces_read_write_and_command_capabilities(tmp_path, monkeypatch):
    from distr.core.turn_runtime.project_tools import ProjectToolExecutor

    monkeypatch.setenv("DECISIONS_TRUST_KERNEL", "enforce")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("before\n", encoding="utf-8")
    (tmp_path / "other.py").write_text("other\n", encoding="utf-8")
    executor = ProjectToolExecutor(str(tmp_path), trust_token=_token(allowed_read_paths=["src"]))

    allowed = executor._write_file({"path": "src/app.py", "content": "after\n", "overwrite": True})
    assert allowed.status == "success"
    assert (tmp_path / "src" / "app.py").read_text(encoding="utf-8") == "after\n"

    denied = executor._write_file({"path": "other.py", "content": "nope\n", "overwrite": True})
    assert denied.status == "error" and "trust_gate_denied" in denied.error
    assert (tmp_path / "other.py").read_text(encoding="utf-8") == "other\n"

    outside_read = executor._read_file({"path": "other.py"})
    assert outside_read.status == "error" and "trust_gate_denied" in outside_read.error
    allowed_read = executor._read_file({"path": "src/app.py"})
    assert allowed_read.status == "success" and "after" in allowed_read.output

    command = executor._run_command({"command": "echo hello"})
    assert command.status == "success"

    no_token = ProjectToolExecutor(str(tmp_path))
    refused = no_token._write_file({"path": "src/app.py", "content": "x", "overwrite": True})
    assert refused.status == "error" and "Trust Gate" in refused.summary


def test_read_only_token_blocks_project_writes_and_mutating_commands(tmp_path, monkeypatch):
    from distr.core.turn_runtime.project_tools import ProjectToolExecutor

    monkeypatch.setenv("DECISIONS_TRUST_KERNEL", "enforce")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("before\n", encoding="utf-8")
    token = _token(read_only=True, allowed_read_paths=["."], allowed_write_paths=[])
    executor = ProjectToolExecutor(str(tmp_path), trust_token=token, read_only=False)

    write = executor._write_file({"path": "src/app.py", "content": "after\n", "overwrite": True})
    assert write.status == "error" and "read-only" in write.summary.lower()
    command = executor._run_command({"command": "rm src/app.py"})
    assert command.status == "error" and "read-only" in command.summary.lower()
    assert (tmp_path / "src" / "app.py").read_text(encoding="utf-8") == "before\n"


def test_file_operations_wrapper_enforces_capabilities(tmp_path, monkeypatch):
    from distr.core.agent.tools.files.file_operations import FileOperationsTool

    monkeypatch.setenv("DECISIONS_TRUST_KERNEL", "enforce")
    token = _token(allowed_read_paths=["."], allowed_write_paths=["src"])
    reads = []
    monkeypatch.setattr(
        FileOperationsTool, "_read_file",
        lambda self, path: reads.append(path) or "hello",
    )

    with capability_context(token):
        assert FileOperationsTool()._run(operation="read", path="a.txt") == "hello"
        assert reads == ["a.txt"]
        denied = FileOperationsTool()._run(operation="create", path="b.txt", content="x")
        assert "Trust Gate refused" in denied
        assert reads == ["a.txt"]

    without_token = FileOperationsTool()._run(operation="read", path="a.txt")
    assert "Trust Gate refused" in without_token


def test_web_fetch_wrapper_enforces_network_capability(monkeypatch):
    from distr.core.agent.tools.web import web_fetch

    monkeypatch.setenv("DECISIONS_TRUST_KERNEL", "enforce")
    calls = []

    def fake_fetch(url, timeout=15):
        calls.append(url)
        return "<html><body><p>Hello world</p></body></html>", "text/html"

    monkeypatch.setattr(web_fetch, "fetch_url", fake_fetch)
    denied_token = _token()
    with capability_context(denied_token):
        denied = web_fetch.WebFetchTool()._run(url="https://example.com")
    assert "Trust Gate refused network access" in denied
    assert calls == []

    allow_item = {
        "id": "wi-network",
        "goal": "Fetch docs",
        "project_id": 7,
        "network_policy": "allowlist",
        "allowed_hosts": ["example.com"],
    }
    allow_contract = compile_trust_contract(allow_item)
    allow_token = authorize_execution(allow_contract, action="start_turn", mode="enforce")["token"]
    with capability_context(allow_token):
        allowed = web_fetch.WebFetchTool()._run(url="https://example.com")
    assert "Hello world" in allowed
    assert calls == ["https://example.com"]


def test_secret_broker_requires_declared_capability():
    from distr.core.trust.secrets import get_secret

    token = _token(secret_refs=["DEPLOY_KEY"])
    assert get_secret("DEPLOY_KEY", token=token, loader=lambda ref: f"value:{ref}") == "value:DEPLOY_KEY"
    with pytest.raises(CapabilityDenied):
        get_secret("OTHER_KEY", token=token, loader=lambda ref: "never")
    with pytest.raises(CapabilityDenied):
        get_secret("DEPLOY_KEY", token=None, loader=lambda ref: "never")


def test_capability_context_is_reset_after_scope():
    token = _token()
    with capability_context(token):
        assert enforce_active_capability("read", path="src/app.py") == ""
    # Outside the context there is no ambient token; enforce mode is still active.
    import os

    os.environ["DECISIONS_TRUST_KERNEL"] = "enforce"
    try:
        assert "no capability token" in enforce_active_capability("write", path="src/app.py").lower()
    finally:
        os.environ.pop("DECISIONS_TRUST_KERNEL", None)
