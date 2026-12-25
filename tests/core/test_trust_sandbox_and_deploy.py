"""Trust Kernel Phase 4: sandbox isolation, secret leases and reversible deploys."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from distr.core.trust.capabilities import CapabilityDenied
from distr.core.trust.contract import compile_trust_contract
from distr.core.trust.deploy import build_deploy_plan, execute_deploy, validate_deploy_plan
from distr.core.trust.gate import authorize_execution
from distr.core.trust.sandbox import (
    SandboxSpec,
    SandboxUnavailable,
    build_container_command,
    create_sandbox,
    select_sandbox_backend,
)
from distr.core.trust.secrets import issue_secret_lease


def _git(repo: Path, *args: str):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("before\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "initial")
    return repo


def test_local_worktree_sandbox_scrubs_env_captures_diff_and_cleans_up(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    monkeypatch.setenv("DECISIONS_WORKTREES_DIR", str(tmp_path / "worktrees"))
    monkeypatch.setenv("OPENAI_API_KEY", "sk-should-not-leak")
    contract = compile_trust_contract({"id": "wi-1", "goal": "Edit app", "allowed_write_paths": ["src"]})
    with create_sandbox(repo, contract=contract, backend="worktree") as sandbox:
        result = sandbox.execute('printf "%s\\n" "${OPENAI_API_KEY:-MISSING}"; printf "after\\n" > src/app.py')
        assert result.ok is True
        assert "sk-should-not-leak" not in result.output
        assert "MISSING" in result.output
        diff = sandbox.capture_diff()
        assert diff["changed_paths"] == ["src/app.py"]
        assert "after" in diff["patch"]
        worktree_path = Path(sandbox.spec.worktree_path)
        assert worktree_path.exists()
    assert not worktree_path.exists()
    assert (repo / "src" / "app.py").read_text(encoding="utf-8") == "before\n"


def test_high_risk_and_read_only_require_container_and_fail_closed(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    monkeypatch.setattr("distr.core.trust.sandbox.container_available", lambda: False)
    high_risk = compile_trust_contract({"id": "wi-hi", "goal": "Deploy production", "risk": "high"})
    with pytest.raises(SandboxUnavailable):
        select_sandbox_backend(high_risk)
    read_only = compile_trust_contract({"id": "wi-ro", "goal": "Audit", "read_only": True})
    with pytest.raises(SandboxUnavailable):
        create_sandbox(repo, contract=read_only)
    low_risk = compile_trust_contract({"id": "wi-lo", "goal": "Fix footer"})
    assert select_sandbox_backend(low_risk) == "worktree"
    with pytest.raises(SandboxUnavailable):
        select_sandbox_backend(high_risk, backend="worktree")


def test_container_command_is_hardened_and_network_fails_closed(monkeypatch):
    monkeypatch.setattr("distr.core.trust.sandbox.container_runtime", lambda: "docker")
    spec = SandboxSpec(
        backend="container", project_root="/tmp/project", worktree_path="/tmp/project",
        read_only=True, network_policy="deny",
    )
    args = build_container_command(spec, "pytest -q")
    joined = " ".join(args)
    assert args[:2] == ["docker", "run"]
    assert "--read-only" in args and "--cap-drop" in args and "ALL" in args
    assert "--security-opt" in args and "no-new-privileges" in args
    assert "--network" in args and "none" in args
    assert "dst=/workspace,ro" in joined
    assert "OPENAI_API_KEY" not in joined
    assert args[-3:] == ["sh", "-lc", "pytest -q"]

    allowlist = SandboxSpec(
        backend="container", project_root="/tmp/project", worktree_path="/tmp/project",
        network_policy="allowlist", allowed_hosts=["example.com"],
    )
    monkeypatch.delenv("DECISIONS_SANDBOX_NETWORK", raising=False)
    with pytest.raises(SandboxUnavailable):
        build_container_command(allowlist, "curl https://example.com")
    monkeypatch.setenv("DECISIONS_SANDBOX_NETWORK", "decisions-allowlist")
    assert "decisions-allowlist" in build_container_command(allowlist, "curl https://example.com")


def test_secret_lease_expires_and_revokes():
    contract = compile_trust_contract({"id": "wi-sec", "goal": "Use deploy key", "secret_refs": ["DEPLOY_KEY"]})
    token = authorize_execution(contract, action="start_turn", mode="enforce")["token"]
    lease = issue_secret_lease(
        "DEPLOY_KEY", token=token, ttl_seconds=10, loader=lambda ref: "secret-value",
        clock=lambda: 100.0,
    )
    assert lease.get(now=105.0) == "secret-value"
    with pytest.raises(CapabilityDenied, match="expired"):
        lease.get(now=111.0)
    lease2 = issue_secret_lease(
        "DEPLOY_KEY", token=token, ttl_seconds=10, loader=lambda ref: "secret-value",
        clock=lambda: 100.0,
    )
    lease2.revoke()
    with pytest.raises(CapabilityDenied, match="revoked"):
        lease2.get(now=101.0)


def _deploy_token():
    contract = compile_trust_contract({
        "id": "wi-deploy", "goal": "Deploy production release", "risk": "high",
        "allowed_write_paths": ["."],
    })
    gate = authorize_execution(contract, action="start_turn", mode="enforce")
    return gate["token"]


def test_deploy_plan_requires_rollback_and_validates_migrations():
    with pytest.raises(ValueError, match="rollback"):
        build_deploy_plan(target="prod", command="./deploy.sh")
    with pytest.raises(ValueError, match="rollback"):
        build_deploy_plan(
            target="prod", command="./deploy.sh", rollback_command="./rollback.sh",
            migrations=[{"id": "001", "command": "./migrate.sh"}],
        )
    plan = build_deploy_plan(
        target="prod", command="./deploy.sh", rollback_command="./rollback.sh",
        migrations=[{"id": "001", "command": "./migrate.sh", "rollback_command": "./migrate_down.sh"}],
    )
    assert validate_deploy_plan(plan) == []
    assert plan["plan_hash"]


def test_deploy_success_and_auto_rollback_with_signed_receipts(tmp_path, monkeypatch):
    from distr.core.trust.receipts import load_receipts, verify_receipt_chain

    monkeypatch.setenv("DECISIONS_TRUST_DIR", str(tmp_path / "trust"))
    monkeypatch.setenv("DECISIONS_TRUST_KERNEL", "enforce")
    token = _deploy_token()
    plan = build_deploy_plan(
        target="prod", command="deploy", rollback_command="rollback",
        health_check="health", canary_command="canary",
    )
    calls: list[str] = []

    def runner(command):
        calls.append(command)
        return 0, f"ok:{command}"

    success = execute_deploy(plan, token=token, approved=True, runner=runner, health_runner=runner)
    assert success["status"] == "deployed" and success["ok"] is True
    assert calls == ["deploy", "canary", "health"]
    assert all(item["passed"] for item in success["evidence"])
    assert success["trust_receipt_id"]

    calls.clear()
    def failing_health(command):
        calls.append(command)
        if command == "health":
            return 1, "unhealthy"
        return 0, f"ok:{command}"

    failed = execute_deploy(plan, token=token, approved=True, runner=runner, health_runner=failing_health)
    assert failed["status"] == "rolled_back" and failed["ok"] is False
    assert "rollback" in calls and calls[-1] == "rollback"
    assert any("rollback" in item["claim"] for item in failed["evidence"])
    assert failed["trust_receipt_id"]
    chain = verify_receipt_chain()
    assert chain["ok"] is True
    events = [row["event"] for row in load_receipts()]
    assert "deploy_completed" in events and "deploy_rolled_back" in events

    with pytest.raises(CapabilityDenied):
        execute_deploy(plan, token=None, approved=False, runner=runner)


def test_deploy_migration_failure_rolls_back_before_deploy(tmp_path, monkeypatch):
    monkeypatch.setenv("DECISIONS_TRUST_DIR", str(tmp_path / "trust"))
    token = _deploy_token()
    plan = build_deploy_plan(
        target="prod", command="deploy", rollback_command="rollback",
        migrations=[{"id": "001", "command": "migrate", "rollback_command": "migrate_down"}],
    )
    calls: list[str] = []

    def runner(command):
        calls.append(command)
        if command == "migrate":
            return 1, "migration failed"
        return 0, "ok"

    result = execute_deploy(plan, token=token, approved=True, runner=runner)
    assert result["status"] == "rolled_back" and result["ok"] is False
    assert "deploy" not in calls
    assert calls == ["migrate", "rollback", "migrate_down"]

    dry_calls: list[str] = []
    dry = execute_deploy(
        build_deploy_plan(
            target="staging", command="deploy", rollback_command="rollback",
            migrations=[{"id": "001", "command": "migrate", "rollback_command": "migrate_down", "dry_run_command": "migrate_dry"}],
        ),
        token=token, approved=True, runner=lambda command: (dry_calls.append(command) or (0, "ok")), dry_run=True,
    )
    assert dry["status"] == "dry_run" and dry["ok"] is True
    assert dry_calls == ["migrate_dry"]
