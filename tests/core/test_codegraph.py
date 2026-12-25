"""Phase 4 tests: shared code graph (extract, index, explore, node, blast radius, wiring)."""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

FIXTURE_TS = ROOT / "tests" / "fixtures" / "codegraph" / "ts-repo"
FIXTURE_PY = ROOT / "tests" / "fixtures" / "codegraph" / "py-repo"


@pytest.fixture(autouse=True)
def _graph_db(tmp_path, monkeypatch):
    monkeypatch.setenv("DECISIONS_CODEGRAPH_DB", str(tmp_path / "graph.sqlite"))
    return tmp_path


def _copy_fixture(src: Path, tmp_path: Path, name: str = "repo") -> Path:
    dest = tmp_path / name
    shutil.copytree(src, dest)
    return dest


def _add_marker(repo: Path) -> None:
    (repo / ".decisions").mkdir(exist_ok=True)
    (repo / ".decisions" / "graph.json").write_text(json.dumps({"enabled": True}), encoding="utf-8")


# ------------------------------------------------------------------ extraction


def test_python_extraction_symbols_calls_imports():
    from distr.core.codegraph.extract import extract_file

    source = (FIXTURE_PY / "app" / "service.py").read_text(encoding="utf-8")
    facts = extract_file("app/service.py", source)
    names = {(s.qualified_name, s.kind) for s in facts.symbols}
    assert ("OrderService", "class") in names
    assert ("OrderService.place_order", "method") in names
    assert ("OrderService.cancel_order", "method") in names
    assert ("checkout", "function") in names
    call_pairs = {(c.from_q, c.name) for c in facts.calls}
    assert ("OrderService.place_order", "charge_card") in call_pairs
    assert ("OrderService.place_order", "assert_valid_cart") in call_pairs
    assert ("checkout", "place_order") in call_pairs
    assert any(i.module == ".payments" for i in facts.imports)


def test_ts_extraction_symbols_calls_imports():
    from distr.core.codegraph.extract import extract_file

    source = (FIXTURE_TS / "src" / "auth.ts").read_text(encoding="utf-8")
    facts = extract_file("src/auth.ts", source)
    names = {(s.qualified_name, s.kind) for s in facts.symbols}
    assert ("TokenStore", "class") in names
    assert ("TokenStore.issue", "method") in names
    assert ("login", "function") in names
    call_pairs = {(c.from_q, c.name) for c in facts.calls}
    assert ("login", "findUser") in call_pairs
    assert ("login", "hashPassword") in call_pairs
    assert any(i.module == "./users" for i in facts.imports)

    users = extract_file("src/users.ts", (FIXTURE_TS / "src" / "users.ts").read_text(encoding="utf-8"))
    assert any(s.qualified_name == "hashPassword" for s in users.symbols)


def test_dynamic_dispatch_heuristic(tmp_path):
    from distr.core.codegraph.indexer import index_workspace
    from distr.core.codegraph.dispatch import dynamic_summary
    from distr.core.codegraph.store import GraphStore, workspace_key
    from distr.core.codegraph.query import node

    repo = tmp_path / "dyn"
    repo.mkdir()
    (repo / "handlers.py").write_text(
        "def handle_a():\n    return 1\n\ndef handle_b():\n    return 2\n\n"
        "def dispatch(name):\n    return getattr(__import__(__name__), name)()\n\n"
        "HANDLERS = {'handle_a': handle_a}\n",
        encoding="utf-8",
    )
    (repo / "caller.py").write_text("from handlers import dispatch\n\ndef run():\n    return dispatch('handle_a')\n",
                                    encoding="utf-8")
    stats = index_workspace(repo, full=True)
    assert stats["symbols_total"] >= 4
    store = GraphStore()
    try:
        summary = dynamic_summary(store, workspace_key(repo))
        assert summary["dynamic_edges"] >= 1 or summary["dynamic_call_rows"] >= 1
    finally:
        store.close()
    result = node(repo, "dispatch")
    assert "error" not in result
    # the caller is `run` (dispatch is the callee); ensure the call edge resolved
    assert any(c["name"] == "run" for c in result["callers"])
    assert any(c["line"] == 4 for c in result["callers"])


# ------------------------------------------------------------------ index / explore / node / blast


def test_index_explore_node_blast_on_py_fixture():
    from distr.core.codegraph.indexer import index_workspace
    from distr.core.codegraph.query import blast_radius, explore, node

    stats = index_workspace(FIXTURE_PY, full=True)
    assert stats["files_total"] == 6
    assert stats["symbols_total"] >= 14
    assert stats["edges_total"] > 0
    assert len(stats["index_hash"]) == 64

    result = explore(FIXTURE_PY, "how does place_order work", limit=6)
    assert result["confidence"] == "high"
    top = result["resolved"][0]
    assert top["name"] == "place_order"
    assert top["path"] == "app/service.py"
    # verbatim line-numbered source for the primary symbol
    source_files = {f["path"]: f for f in result["source"]}
    assert "app/service.py" in source_files
    src_text = source_files["app/service.py"]["source"]
    assert f"{top['start_line']}: " in src_text
    assert "def place_order" in src_text
    assert source_files["app/service.py"]["stale"] is False
    # call path and blast radius present
    assert result["blast_radius"]["total_dependents"] >= 1
    assert any(any("place_order" in s for s in path.get("path") or []) for path in result["call_paths"])

    detail = node(FIXTURE_PY, "place_order")
    assert detail["symbol"]["qualified_name"] == "OrderService.place_order"
    assert any(c["name"] == "checkout" for c in detail["callers"])
    assert any(c["name"] == "charge_card" for c in detail["callees"])
    assert "assert_valid_cart" in (detail["source"][0]["source"])

    blast = blast_radius(FIXTURE_PY, "charge_card")
    dep_names = {d["qualified_name"] for d in blast["top_dependents"]}
    assert any("place_order" in n for n in dep_names)
    assert blast["by_file"]

    # TS fixture too
    ts_stats = index_workspace(FIXTURE_TS, full=True)
    assert ts_stats["symbols_total"] >= 12
    ts_explore = explore(FIXTURE_TS, "how does login work", limit=5)
    assert ts_explore["resolved"][0]["name"] == "login"
    assert ts_explore["confidence"] == "high"


def test_ten_questions_per_fixture_resolve_in_one_call():
    from distr.core.codegraph.indexer import index_workspace
    from distr.core.codegraph.query import explore

    questions = {
        FIXTURE_TS: [
            ("how does login work", "login"), ("trace handleLogin to login", "handleLogin"),
            ("who calls findUser", "findUser"), ("TokenStore verify token", "verify"),
            ("how does authenticate work", "authenticate"), ("runLoginFlow entry point", "runLoginFlow"),
            ("connectDb query", "connectDb"), ("seedUser creates user", "seedUser"),
            ("hashPassword", "hashPassword"), ("AuthService class", "AuthService"),
        ],
        FIXTURE_PY: [
            ("how does place_order work", "place_order"), ("trace place_order to charge_card", "place_order"),
            ("what calls save_order", "save_order"), ("charge_card and refund_card", "charge_card"),
            ("validate_cart validation rules", "validate_cart"), ("assert_valid_cart", "assert_valid_cart"),
            ("OrderService class", "OrderService"), ("checkout flow", "checkout"),
            ("load_order and summarize_order", "load_order"), ("cancel_order refund", "cancel_order"),
        ],
    }
    total = found = 0
    for root, qs in questions.items():
        index_workspace(root, full=True)
        for query, expected in qs:
            total += 1
            result = explore(root, query, limit=10)
            names = {s["name"] for s in result["resolved"]} | {s["qualified_name"].split(".")[-1] for s in result["resolved"]}
            if expected in names:
                found += 1
            assert result["resolved"], query
    assert found / total >= 0.9


def test_index_config_marker_excludes_and_incremental(tmp_path):
    from distr.core.codegraph.indexer import index_workspace

    repo = _copy_fixture(FIXTURE_PY, tmp_path)
    (repo / "generated").mkdir()
    (repo / "generated" / "big.py").write_text("def generated_thing():\n    return 1\n", encoding="utf-8")
    (repo / ".decisions").mkdir()
    (repo / ".decisions" / "graph.json").write_text(
        json.dumps({"enabled": True, "excludePrefixes": ["generated/"]}), encoding="utf-8")
    first = index_workspace(repo, full=True)
    assert first["files_total"] == 6  # generated/big.py excluded by the marker

    # incremental: edit one file
    service = repo / "app" / "service.py"
    service.write_text(service.read_text(encoding="utf-8") +
                       "\n\ndef new_helper():\n    return 42\n", encoding="utf-8")
    second = index_workspace(repo)
    assert second["full"] is False
    assert second["files_indexed"] == 1
    assert second["files_unchanged"] == 5
    assert second["index_hash"] != first["index_hash"]
    assert second["symbols_total"] == first["symbols_total"] + 1
    assert second["duration_ms"] < 2000

    third = index_workspace(repo)
    assert third["files_indexed"] == 0
    assert third["index_hash"] == second["index_hash"]

    # removed file drops its symbols
    (repo / "app" / "reports.py").unlink()
    fourth = index_workspace(repo)
    assert fourth["files_removed"] == 1


def test_subprojects_discovery(tmp_path):
    from distr.core.codegraph.subprojects import discover_subprojects, has_marker

    root = tmp_path / "workspace"
    (root / "services" / "api").mkdir(parents=True)
    (root / ".decisions").mkdir()
    (root / ".decisions" / "graph.json").write_text("{}", encoding="utf-8")
    _add_marker(root / "services" / "api")
    assert has_marker(root) and has_marker(root / "services" / "api")
    subs = discover_subprojects(root)
    assert [s["relative"] for s in subs] == ["services/api"]


# ------------------------------------------------------------------ evidence / verifier / intake


def test_graph_citation_verifies_then_goes_stale_on_edit(tmp_path):
    from distr.core.codegraph.indexer import index_workspace
    from distr.core.trust.evidence import build_graph_citation
    from distr.core.trust.verifier import verify_graph_citation, verify_graph_citations

    repo = _copy_fixture(FIXTURE_PY, tmp_path)
    _add_marker(repo)
    index_workspace(repo, full=True)

    citation = build_graph_citation(repo, "place_order")
    assert citation["kind"] == "graph"
    assert citation["path"] == "app/service.py"
    assert citation["name"] == "place_order"
    cite_ok = verify_graph_citation(citation)
    assert cite_ok["ok"] is True and cite_ok["stale"] is False
    bundle = verify_graph_citations([citation, citation])
    assert bundle["ok"] is True and bundle["total"] == 2

    # editing the cited file invalidates the citation (stale)
    service = repo / "app" / "service.py"
    original = service.read_text(encoding="utf-8")
    service.write_text(original + "\n# edited after citation\n", encoding="utf-8")
    stale = verify_graph_citation(citation)
    assert stale["ok"] is False and stale["stale"] is True
    assert any("file content changed" in reason for reason in stale["reasons"])

    # re-indexing after the edit also invalidates (index_hash drift)
    index_workspace(repo)
    drift = verify_graph_citation(citation)
    assert drift["ok"] is False
    assert any("index_hash drift" in reason for reason in drift["reasons"])

    # restoring the original content + re-indexing makes the citation valid again
    service.write_text(original, encoding="utf-8")
    index_workspace(repo)
    restored = verify_graph_citation(citation)
    assert restored["ok"] is True


def test_intake_attaches_blast_radius_only_in_marked_indexed_workspace(tmp_path):
    from distr.core.codegraph.indexer import index_workspace
    from distr.core.harness.intake import intake_with_graph

    repo = _copy_fixture(FIXTURE_PY, tmp_path)
    plain = intake_with_graph("how does place_order work", workspace=str(repo))
    assert "graph" not in plain

    _add_marker(repo)
    index_workspace(repo, full=True)
    entry = intake_with_graph("how does place_order work", workspace=str(repo))
    assert entry["graph"]["available"] is True
    assert entry["graph"]["primary"]["qualified_name"].endswith("place_order")
    assert entry["graph"]["blast_radius"]["total_dependents"] >= 1
    # base classification keys preserved
    assert "risk_flags" in entry


# ------------------------------------------------------------------ MCP tools / profile


def test_mcp_codegraph_tools_and_minimal_profile():
    from distr.core.codegraph.indexer import index_workspace
    from distr.core.mcp_server.registry import load_registry
    from distr.core.mcp_server.tools import NATIVE_TOOLS, RelayContext, call_exposed_tool, list_exposed_tools

    assert {"decisions_explore", "decisions_node", "decisions_blast_radius"} <= set(NATIVE_TOOLS)
    index_workspace(FIXTURE_PY, full=True)

    ctx = RelayContext(relay=False)
    minimal = list_exposed_tools(ctx, "minimal")
    assert len(minimal) <= 8
    assert {"decisions_explore", "decisions_node", "decisions_blast_radius"} <= {t["name"] for t in minimal}
    reg = load_registry(force=True)
    assert "codegraph" in reg.groups
    assert reg.groups["codegraph"]["tools"] == ["decisions_explore", "decisions_node", "decisions_blast_radius"]

    res = call_exposed_tool(ctx, "decisions_explore", {"query": "how does place_order work",
                                                       "project_path": str(FIXTURE_PY), "limit": 5})
    assert res["is_error"] is False
    payload = json.loads(res["text"])
    assert payload["resolved"][0]["name"] == "place_order"
    assert "app/service.py" in [f["path"] for f in payload["source"]]

    node_res = call_exposed_tool(ctx, "decisions_node", {"symbol": "place_order",
                                                          "project_path": str(FIXTURE_PY)})
    node_payload = json.loads(node_res["text"])
    assert node_payload["symbol"]["qualified_name"] == "OrderService.place_order"

    blast_res = call_exposed_tool(ctx, "decisions_blast_radius", {"symbol": "charge_card",
                                                                   "project_path": str(FIXTURE_PY)})
    blast_payload = json.loads(blast_res["text"])
    assert blast_payload["total_dependents"] >= 1


def test_codegraph_skill_contract_sections():
    text = (ROOT / "skills" / "decisions-codegraph" / "SKILL.md").read_text(encoding="utf-8")
    assert "## Red Flags" in text and "## Verification" in text
    assert ".decisions/graph.json" in text and "already read" in text
