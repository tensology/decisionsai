"""Phase 2 tests: declarative tool registry, profiles, response budgets, middleware, prompts/resources."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


# ------------------------------------------------------------------ registry


def test_every_exposed_tool_is_declared_with_a_handler():
    from distr.core.mcp_server.registry import load_registry, validate_handlers
    from distr.core.mcp_server.tools import NATIVE_TOOLS, RelayContext, list_exposed_tools

    reg = load_registry(force=True)
    validate_handlers(reg, set(NATIVE_TOOLS))
    declared = {t.name for t in reg.tools.values()}
    exposed = {t["name"] for t in list_exposed_tools(RelayContext(relay=False))}
    assert exposed <= declared
    for spec in reg.tools.values():
        assert spec.group in reg.groups
        assert spec.maxBytes > 0
        assert spec.description


def test_unknown_tool_in_registry_fails_boot(tmp_path):
    from distr.core.mcp_server.registry import RegistryError, load_registry, validate_handlers, ToolSpec

    reg_dir = tmp_path / "registry"
    reg_dir.mkdir()
    (reg_dir / "00.yaml").write_text(
        "kind: meta\nregistryVersion: 1\nignoreUnknownTools: false\n---\n"
        "kind: profile\nname: default\ngroups: [core]\n---\n"
        "kind: group\nname: core\ncontract: x\ntools: [ghost_tool]\n---\n"
        "kind: tool\nname: ghost_tool\ntype: native\ngroup: core\ndescription: nope\n",
        encoding="utf-8",
    )
    reg = load_registry(reg_dir, force=True)
    with pytest.raises(RegistryError):
        validate_handlers(reg, set())
    # ignoreUnknownTools: true skips the missing handler
    reg.meta["ignoreUnknownTools"] = True
    validate_handlers(reg, set())


def test_registry_dedupes_and_rejects_bad_profiles(tmp_path):
    from distr.core.mcp_server.registry import RegistryError, load_registry

    reg_dir = tmp_path / "registry"
    reg_dir.mkdir()
    (reg_dir / "00.yaml").write_text(
        "kind: meta\nregistryVersion: 1\n---\n"
        "kind: profile\nname: default\ngroups: [missing_group]\n",
        encoding="utf-8",
    )
    with pytest.raises(RegistryError):
        load_registry(reg_dir, force=True)


def test_minimal_profile_is_slim_and_matches_cli(monkeypatch):
    from distr.core.mcp_server import cli
    from distr.core.mcp_server.registry import load_registry
    from distr.core.mcp_server.tools import NATIVE_TOOLS, RelayContext, list_exposed_tools

    reg = load_registry(force=True)
    minimal = reg.tools_for_profile("minimal")
    assert len(minimal) <= 8
    exposed = [t["name"] for t in list_exposed_tools(RelayContext(relay=False), "minimal")]
    assert sorted(exposed) == sorted(t.name for t in minimal)
    assert "decisions_fetch" in exposed  # recovery tool is always present
    assert len(exposed) <= 8
    # CLI reproduces the same list
    import io
    from contextlib import redirect_stdout

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli.main(["list", "--profile", "minimal", "--json"])
    assert rc == 0
    assert sorted(item["name"] for item in json.loads(buf.getvalue())) == sorted(exposed)


# ------------------------------------------------------------------ response budgets


def test_response_budget_clips_and_fetch_recovers(monkeypatch, tmp_path):
    from distr.core.agent.middleware import CallContext, run_chain
    from distr.core.mcp_server.response import fetch_payload, truncate_text

    monkeypatch.setenv("DECISIONS_MCP_FETCH_DIR", str(tmp_path / "fetch"))
    monkeypatch.setenv("DECISIONS_MW_RECEIPTS", str(tmp_path / "receipts.jsonl"))

    big = json.dumps({"items": [{"i": i, "text": "x" * 200} for i in range(200)]})
    clipped, envelope = truncate_text(big, 1500)
    assert envelope is not None and envelope["truncated"] is True
    assert len(clipped.encode("utf-8")) <= 1500
    assert fetch_payload(envelope["handle"]) == big

    # through the chain: clip_output truncates and issues a handle
    ctx = CallContext(tool="fake_tool", max_bytes=800, max_rows=1000)
    result = run_chain(ctx, lambda _c: {"text": big, "is_error": False})
    assert result["is_error"] is False
    assert len(result["text"].encode("utf-8")) <= 800
    envelope2 = json.loads(result["text"])
    assert envelope2["truncated"] is True
    assert fetch_payload(envelope2["handle"]) == big


def test_every_tool_stays_under_its_declared_budget(monkeypatch, tmp_path):
    from distr.core.mcp_server.registry import load_registry
    from distr.core.mcp_server.tools import RelayContext, call_exposed_tool

    monkeypatch.setenv("DECISIONS_MCP_FETCH_DIR", str(tmp_path / "fetch"))
    monkeypatch.setenv("DECISIONS_MW_RECEIPTS", str(tmp_path / "receipts.jsonl"))

    reg = load_registry(force=True)
    ctx = RelayContext(relay=False)
    safe_args = {
        "decisions_status": {},
        "decisions_list_mcp_servers": {},
        "decisions_list_agent_tools": {},
        "decisions_route_skills": {"query": "Send an email with Gmail", "limit": 3},
        "decisions_retrieve_instructions": {"group": "skills"},
        "decisions_fetch": {"handle": "deadbeefdeadbeef"},
    }
    for spec in reg.tools.values():
        args = safe_args.get(spec.name, {})
        result = call_exposed_tool(ctx, spec.name, args)
        assert len(result["text"].encode("utf-8")) <= spec.maxBytes, spec.name
    # p95 budget target: default max is <= 8192 bytes, except explicit fetch
    for spec in reg.tools.values():
        if spec.name == "decisions_fetch":
            continue
        assert spec.maxBytes <= 8192


# ------------------------------------------------------------------ middleware chain


def test_chain_runs_every_middleware_once_per_call(tmp_path, monkeypatch):
    from distr.core.agent.middleware import CallContext, default_chain, run_chain

    monkeypatch.setenv("DECISIONS_MW_RECEIPTS", str(tmp_path / "receipts.jsonl"))
    ctx = CallContext(tool="sample", args={}, receipt_path=tmp_path / "receipts.jsonl")
    calls = {"n": 0}

    def invoke(c):
        calls["n"] += 1
        return {"text": '{"ok": true, "note": "bearer abcdefghijklmnopqrstuvwx"}', "is_error": False}

    result = run_chain(ctx, invoke)
    assert calls["n"] == 1
    names = [mw.name for mw in default_chain()]
    assert names == [
        "call_integrity",
        "reflect_retry",
        "redact_secrets",
        "context_filter",
        "clip_output",
        "record_receipt",
    ]
    for name in names:
        assert ctx.executed.count(f"{name}:pre") == 1, name
        assert ctx.executed.count(f"{name}:post") == 1, name
    assert "REDACTED" in result["text"]
    receipt = json.loads((tmp_path / "receipts.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert receipt["tool"] == "sample" and receipt["ok"] is True


def test_chain_short_circuits_on_deny():
    from distr.core.agent.middleware import CallContext, run_chain

    ctx = CallContext(tool="decisions_route_skills", args={}, schema={
        "type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"],
    })
    invoked = {"n": 0}

    def invoke(c):
        invoked["n"] += 1
        return {"text": "{}", "is_error": False}

    result = run_chain(ctx, invoke)
    assert result["is_error"] is True
    assert invoked["n"] == 0
    assert ctx.executed[-1] == "denied"
    assert ctx.executed.count("call_integrity:pre") == 1
    payload = json.loads(result["text"])
    assert payload["error"] == "invalid_arguments"
    assert payload["hint"]


def test_reflect_retry_bounded_and_read_only_only(tmp_path):
    from distr.core.agent.middleware import CallContext, run_chain

    def make_failing_invoke(counter):
        def invoke(_c):
            counter["n"] += 1
            return {"text": "temporary failure", "is_error": True}
        return invoke

    # read-only → retried once, bounded (2 attempts total)
    counter = {"n": 0}
    ctx = CallContext(tool="ro", read_only=True, max_attempts=2, receipt_path=tmp_path / "r.jsonl")
    result = run_chain(ctx, make_failing_invoke(counter))
    assert result["is_error"] is True
    assert counter["n"] == 2
    assert ctx.retries == 1
    assert ctx.meta.get("reflections")

    # mutating → never auto-retried
    counter2 = {"n": 0}
    ctx2 = CallContext(tool="rw", read_only=False, max_attempts=2, receipt_path=tmp_path / "r2.jsonl")
    run_chain(ctx2, make_failing_invoke(counter2))
    assert counter2["n"] == 1
    assert ctx2.retries == 0


def test_context_filter_trims_large_lists():
    from distr.core.agent.middleware import CallContext, run_chain

    payload = json.dumps({"items": list(range(300)), "keep": "yes"})
    ctx = CallContext(tool="listy", max_rows=50, max_bytes=1_000_000)
    result = run_chain(ctx, lambda _c: {"text": payload, "is_error": False})
    out = json.loads(result["text"])
    assert len(out["items"]) == 50
    assert out["items_omitted"] == 250
    assert out["keep"] == "yes"
    assert ctx.meta.get("context_filtered") is True


# ------------------------------------------------------------------ prompts & resources


def test_prompts_and_resources_render():
    from distr.core.mcp_server.registry import load_registry
    from distr.core.mcp_server.prompts_resources import read_resource, render_prompt

    reg = load_registry(force=True)
    rendered = render_prompt(reg, "plan", {"task": "Add revert-by-track"})
    assert "Add revert-by-track" in rendered["messages"][0]["text"]
    with pytest.raises(ValueError):
        render_prompt(reg, "plan", {})
    with pytest.raises(KeyError):
        render_prompt(reg, "nope", {})

    ds = read_resource(reg, "decisions://design/design-system.html")
    assert ds["mimeType"] == "text/html" and ds["truncated"] is False and "--studio-" in ds["text"]
    snap = read_resource(reg, "decisions://server/snapshot")
    data = json.loads(snap["text"])
    assert data["server"] == "decisions" and "decisions_fetch" in data["tools"]
    with pytest.raises(KeyError):
        read_resource(reg, "decisions://nope")


def test_mcp_client_handshake_exposes_prompts_resources_and_budget(tmp_path, monkeypatch):
    from mcp import ClientSession
    from mcp.shared.memory import create_connected_server_and_client_session

    from distr.core.mcp_server.tools import RelayContext, build_server

    monkeypatch.setenv("DECISIONS_MCP_FETCH_DIR", str(tmp_path / "fetch"))
    monkeypatch.setenv("DECISIONS_MW_RECEIPTS", str(tmp_path / "receipts.jsonl"))

    async def run():
        server = build_server(RelayContext(relay=False), profile="minimal")
        async with create_connected_server_and_client_session(server) as session:
            await session.initialize()
            tools = await session.list_tools()
            names = [t.name for t in tools.tools]
            assert len(names) <= 8 and "decisions_route_skills" in names

            prompts = await session.list_prompts()
            assert {p.name for p in prompts.prompts} >= {"plan", "review", "ship", "triage", "intake"}
            got = await session.get_prompt("review", {"task": "Auth change"})
            assert "Auth change" in got.messages[0].content.text

            resources = await session.list_resources()
            uris = {str(r.uri) for r in resources.resources}
            assert "decisions://design/design-system.html" in uris
            read = await session.read_resource("decisions://server/snapshot")
            assert "decisions" in read.contents[0].text

            routed = await session.call_tool("decisions_route_skills", {"query": "Send an email with Gmail"})
            assert "gws-gmail-send" in routed.content[0].text

    asyncio.run(asyncio.wait_for(run(), 60))


# ------------------------------------------------------------------ kill switches


def test_kill_switches_fall_back_to_legacy(monkeypatch, tmp_path):
    from distr.core.mcp_server import tools as tools_mod
    from distr.core.mcp_server.registry import registry_enabled

    monkeypatch.setenv("DECISIONS_MCP_REGISTRY", "off")
    assert registry_enabled() is False
    assert tools_mod.checked_registry() is None
    # legacy expose path returns NATIVE_TOOLS
    exposed = [t["name"] for t in tools_mod.list_exposed_tools(tools_mod.RelayContext(relay=False))]
    assert set(exposed) == set(tools_mod.NATIVE_TOOLS)

    monkeypatch.setenv("DECISIONS_MCP_REGISTRY", "on")
    monkeypatch.setenv("DECISIONS_TOOL_MIDDLEWARE", "off")
    monkeypatch.setenv("DECISIONS_MW_RECEIPTS", str(tmp_path / "r.jsonl"))
    res = tools_mod.call_exposed_tool(tools_mod.RelayContext(relay=False), "decisions_status", {})
    assert res["is_error"] is False and '"server": "decisions"' in res["text"]
    assert not (tmp_path / "r.jsonl").exists()  # middleware off → no receipts
