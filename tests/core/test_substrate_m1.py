"""M1 Harness Substrate tests: install into external harness configs, hooks, policy tool, telemetry."""

from __future__ import annotations

import json
import shutil
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

FIXTURE_PY = ROOT / "tests" / "fixtures" / "codegraph" / "py-repo"


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("DECISIONS_TRUST_DIR", str(tmp_path / "trust"))
    monkeypatch.setenv("DECISIONS_POLICY_STATE", str(tmp_path / "policy_state.json"))
    monkeypatch.setenv("DECISIONS_CODEGRAPH_DB", str(tmp_path / "graph.sqlite"))
    monkeypatch.setenv("DECISIONS_MW_RECEIPTS", str(tmp_path / "receipts.jsonl"))
    monkeypatch.setenv("DECISIONS_MCP_FETCH_DIR", str(tmp_path / "fetch"))
    return tmp_path


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "workspace"
    shutil.copytree(FIXTURE_PY, repo)
    (repo / ".decisions").mkdir(exist_ok=True)
    (repo / ".decisions" / "graph.json").write_text(json.dumps({"enabled": True}), encoding="utf-8")
    return repo


def test_install_merges_three_harness_configs_and_verifies(tmp_path):
    from distr.core.substrate import install_substrate, substrate_status, verify_substrate

    repo = _repo(tmp_path)
    home = tmp_path / "home"
    # pre-existing config with another server + existing hooks must be preserved
    (repo / ".cursor").mkdir(exist_ok=True)
    (repo / ".cursor" / "mcp.json").write_text(
        json.dumps({"mcpServers": {"other": {"command": "other-mcp"}}}), encoding="utf-8")
    (repo / ".claude").mkdir(exist_ok=True)
    (repo / ".claude" / "settings.json").write_text(
        json.dumps({"hooks": {"PreToolUse": [{"matcher": "Write", "hooks": [{"type": "command", "command": "keep-me"}]}]}}),
        encoding="utf-8")
    (home / ".codex").mkdir(parents=True)
    (home / ".codex" / "config.toml").write_text('model = "gpt-5"\n', encoding="utf-8")

    dry = install_substrate(repo, ["cursor", "claude-code", "codex"], home=home, dry_run=True)
    assert dry["dry_run"] is True and len(dry["plan"]) == 3
    assert not (repo / ".mcp.json").exists() and not (home / ".codex" / "config.toml").read_text().count("decisions")

    result = install_substrate(repo, ["cursor", "claude-code", "codex"], home=home)
    assert result["harness_count"] == 3
    cursor_cfg = json.loads((repo / ".cursor" / "mcp.json").read_text(encoding="utf-8"))
    assert cursor_cfg["mcpServers"]["other"]["command"] == "other-mcp"
    entry = cursor_cfg["mcpServers"]["decisions"]
    assert entry["args"] == ["-m", "distr.core.mcp_server"]
    assert entry["env"]["DECISIONS_PROJECT_DIR"] == str(repo.resolve())
    claude_cfg = json.loads((repo / ".mcp.json").read_text(encoding="utf-8"))
    assert "decisions" in claude_cfg["mcpServers"]
    settings = json.loads((repo / ".claude" / "settings.json").read_text(encoding="utf-8"))
    pre = settings["hooks"]["PreToolUse"]
    assert any(h.get("matcher") == "Write" and h["hooks"][0]["command"] == "keep-me" for h in pre)
    assert any(h.get("matcher") == "Bash" and "hook_check" in h["hooks"][0]["command"] for h in pre)
    codex_text = (home / ".codex" / "config.toml").read_text(encoding="utf-8")
    parsed = tomllib.loads(codex_text)
    assert parsed["model"] == "gpt-5"
    assert parsed["mcp_servers"]["decisions"]["command"].endswith("python") or "python" in parsed["mcp_servers"]["decisions"]["command"]
    assert "[mcp_servers.decisions.env]" in codex_text
    # router skills + manifest
    manifest = json.loads((repo / ".decisions" / "substrate.json").read_text(encoding="utf-8"))
    assert set(manifest["harnesses"]) == {"cursor", "claude-code", "codex"}
    assert set(manifest["capabilities"]) >= {"skills", "graph", "policy", "telemetry"}
    for skill in ((repo / ".cursor" / "skills" / "decisions-substrate" / "SKILL.md"),
                  (repo / ".claude" / "skills" / "decisions-substrate" / "SKILL.md"),
                  (home / ".agents" / "skills" / "decisions-substrate" / "SKILL.md")):
        assert skill.is_file() and "decisions_route_skills" in skill.read_text(encoding="utf-8")

    verification = verify_substrate(repo, home=home)
    assert verification["ok"] is True and verification["harness_count"] == 3
    assert all(v["ok"] for v in verification["harnesses"].values())
    status = substrate_status(repo, home=home)
    assert sorted(status["wired"]) == ["claude-code", "codex", "cursor"]

    # second install preserves an existing decisions entry unless forced
    second = install_substrate(repo, ["cursor"], home=home)
    assert second["harnesses"]["cursor"]["preserved"] is True
    forced = install_substrate(repo, ["cursor"], home=home, force=True)
    assert forced["harnesses"]["cursor"]["written"] is True
    # unknown harness is a clear error
    with pytest.raises(ValueError):
        install_substrate(repo, ["nope"], home=home)


def test_pre_tool_use_hook_allows_safe_and_denies_destructive_and_secret(tmp_path):
    from distr.core.substrate.hooks import decide_hook, handle_pre_tool_use

    danger = decide_hook({"tool_name": "Bash", "tool_input": {"command": "rm -rf /var/data"}})
    assert danger["tool"] == "shell.exec"
    assert danger["permissionDecision"] == "deny"
    assert "destructive_api" in danger["checker_hits"]
    assert danger["permissionDecisionReason"]

    safe = decide_hook({"tool_name": "Bash", "tool_input": {"command": "pytest -q"}})
    assert safe["policy_decision"] == "allow" and safe["permissionDecision"] == "allow"

    secret = decide_hook({"tool_name": "Bash", "tool_input": {"command": "curl -H 'key=sk-abcdefghijklmnopqrstuvwxyz'"}})
    assert secret["permissionDecision"] == "deny" and "secret_leak" in secret["checker_hits"]

    write = decide_hook({"tool_name": "Write", "tool_input": {"file_path": "x.py"}})
    assert write["tool"] == "files.write" and write["permissionDecision"] == "ask"

    envelope = handle_pre_tool_use({"tool_name": "Bash", "tool_input": {"command": "rm -rf /x"}})
    assert envelope["hookSpecificOutput"]["hookEventName"] == "PreToolUse"
    assert envelope["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_mcp_policy_tool_and_telemetry_summary(tmp_path):
    from distr.core.mcp_server.tools import RelayContext, call_exposed_tool
    from distr.core.substrate.telemetry import substrate_telemetry_summary

    ctx = RelayContext(relay=False)
    denied = call_exposed_tool(ctx, "decisions_policy_check",
                               {"tool": "shell.exec", "args": {"command": "rm -rf /x"}, "mode": "yolo"})
    assert denied["is_error"] is False
    payload = json.loads(denied["text"])
    assert payload["decision"] == "deny" and payload["allowed"] is False
    assert "destructive_api" in payload["checker_hits"]

    allowed = json.loads(call_exposed_tool(
        ctx, "decisions_policy_check", {"tool": "decisions_route_skills", "mode": "default"})["text"])
    assert allowed["decision"] == "allow"

    # telemetry: receipts written by any harness using the shared MCP surface are summarised
    call_exposed_tool(ctx, "decisions_route_skills", {"query": "Send an email with Gmail", "limit": 2})
    summary = substrate_telemetry_summary()
    assert summary["events"] >= 3
    assert summary["tools"].get("decisions_policy_check", 0) >= 2
    assert summary["receipts_path"].endswith("receipts.jsonl")


def test_substrate_end_to_end_session_for_external_harness(tmp_path):
    from distr.core.codegraph.indexer import index_workspace
    from distr.core.mcp_server.tools import RelayContext, call_exposed_tool
    from distr.core.substrate import install_substrate, substrate_telemetry_summary, verify_substrate
    from distr.core.substrate.hooks import decide_hook

    repo = _repo(tmp_path)
    home = tmp_path / "home"
    index_workspace(repo, full=True)
    install_substrate(repo, ["cursor", "claude-code", "codex"], home=home)
    assert verify_substrate(repo, home=home)["ok"] is True

    # simulate what an external harness gets from the wired config (no desktop app running)
    ctx = RelayContext(relay=False)
    route = json.loads(call_exposed_tool(ctx, "decisions_route_skills",
                                         {"query": "how does place_order work in the codebase and blast radius", "limit": 3})["text"])
    assert any(s["id"] == "decisions-codegraph" for s in route["skills"]), route["skills"]

    explore = json.loads(call_exposed_tool(ctx, "decisions_explore",
                                           {"query": "how does place_order work", "project_path": str(repo), "limit": 5})["text"])
    assert explore["resolved"][0]["name"] == "place_order"
    assert any("def place_order" in f["source"] for f in explore["source"])
    assert explore["blast_radius"]["total_dependents"] >= 1

    hook = decide_hook({"tool_name": "Bash", "tool_input": {"command": "rm -rf /var/data"}})
    assert hook["permissionDecision"] == "deny"

    summary = substrate_telemetry_summary()
    assert summary["events"] >= 2
    assert summary["tools"].get("decisions_explore", 0) == 1


def test_cli_substrate_install_dry_run_and_status(tmp_path):
    from distr.core.cli import run

    repo = _repo(tmp_path)
    home = tmp_path / "home"
    payload, code = run(["substrate", "install", "--harnesses", "cursor,claude-code,codex",
                         "--root", str(repo), "--home", str(home), "--dry-run", "--json"])
    assert code == 0 and payload["dry_run"] is True
    assert not (repo / ".mcp.json").exists() and not home.exists()
    payload, code = run(["substrate", "install", "--harnesses", "cursor,claude-code,codex",
                         "--root", str(repo), "--home", str(home), "--json"])
    assert code == 0 and payload["harness_count"] == 3
    payload, code = run(["substrate", "verify", "--root", str(repo), "--home", str(home), "--json"])
    assert code == 0 and payload["ok"] is True
    payload, code = run(["substrate", "status", "--root", str(repo), "--home", str(home), "--json"])
    assert code == 0 and "wired" in payload and len(payload["wired"]) == 3
