"""Phase 2 acceptance checks using local source files and real SQLite stores."""
import json

import pytest

from distr.core.codegraph.project_graph import ProjectGraph, digest
from distr.core.codegraph.query import project_impact
from distr.core.codegraph.store import GraphStore
from distr.core.workflow.board_scheduler import compile_altitude_packet, render_altitude_prompt
from distr.core.workflow.durable_scheduler import DurableScheduler
from distr.core.workflow.ticket_dispatch import DurableTicketDispatch

EMAIL = "field:Customer.email"
API = "endpoint:customer"
REQ = "requirement:contact"
CONSUMERS = ["login", "recovery", "notifications", "invoice_delivery", "export"]


def edge(src, kind, dst):
    return dict(src=src, kind=kind, dst=dst, source="approved:contact")


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "shop"
    root.mkdir()
    for name in CONSUMERS:
        (root / f"{name}.py").write_text(f"def {name}(customer: Customer):\n    return customer.email\n")
    (root / "api.py").write_text("def profile():\n    return 'customer'\n")
    (root / "client.py").write_text("def fetch():\n    return '/customer'\n")
    (root / "unrelated.py").write_text("def currency():\n    return 'USD'\n")
    spec = {
        "project": "9",
        "nodes": [{"key": k, "source": "approved:contact"} for k in
                  [REQ, "requirement:missing", "model:Customer", EMAIL, API, "journey:signup",
                   "journey:signin", "screen:profile", "ticket:11", "release:v2", "release:v1"]]
                 + [{"key": "test:contact", "check": "contact journey", "source": "tests/contacts.py:1"}],
        "edges": [
            edge("symbol:api.py#profile", "implements", API),
            edge("symbol:api.py#profile", "implements", REQ),
            edge("symbol:client.py#fetch", "calls", API),
            edge("test:contact", "verifies", REQ),
            edge("test:contact", "verifies", "journey:signin"),
            edge("test:contact", "verifies", EMAIL),
            edge("release:v2", "supersedes", "release:v1"),
        ],
    }
    with GraphStore(tmp_path / "facts.sqlite") as store:
        graph = ProjectGraph(root, 9, store, loader=lambda _: spec)
        graph.refresh()
        yield graph, spec


def test_email_impact_and_provenance(project):
    graph, _ = project
    result = project_impact(graph, [EMAIL])
    assert result["status"] == "current" and not result["requires_review"]
    assert {f"symbol:{name}.py#{name}" for name in CONSUMERS} <= set(result["consumers"])
    assert result["checks"] == ["contact journey"]
    assert {"kind": "schema", "name": EMAIL, "mode": "write"} in result["resources"]
    for link in result["evidence"]:
        assert link["revision"] and link["method"] and (link["source"] or link["uncertain"])
    saved = graph.evidence(result["revision"])
    assert digest(saved) == result["revision"]
    assert saved["nodes"][EMAIL]["id"] == "9/" + EMAIL
    assert project_impact(graph, ["9/" + EMAIL]) == result


def test_producer_and_consumer_share_api_and_supersede_only_affected_proof(project, tmp_path):
    graph, spec = project
    queue = DurableScheduler(graph.root, tmp_path / "jobs.db", graph=graph)
    queue.enqueue([{"id": key, "file_scope": [path]} for key, path in
                   [("1", "api.py"), ("2", "client.py"), ("3", "unrelated.py")]])
    producer = queue.take("1")
    unrelated = queue.take("3")
    assert producer and unrelated and not queue.take("2")
    assert queue.status()["2"]["reason"] == "resource held by: 1"
    assert queue.accept(producer, "proof:1", changed_paths=["api.py"])
    consumer = queue.take("2")
    assert queue.accept(consumer, "proof:2", changed_paths=["client.py"])
    assert queue.accept(unrelated, "proof:3", changed_paths=["unrelated.py"])
    next(node for node in spec["nodes"] if node["key"] == API)["revision"] = "v2"
    assert project_impact(graph, [API])["status"] == "degraded"
    graph.refresh()
    assert queue.reconcile_graph() == ["1", "2"]
    states = queue.status()
    assert states["1"]["superseded_receipt"] == "proof:1"
    assert states["2"]["receipt"] is None
    assert states["3"]["receipt"] == "proof:3"


def test_incremental_rename_delete_same_as_rebuild(project, tmp_path):
    graph, spec = project
    root = graph.root
    (root / "caller.py").write_text("def outer(c):\n    return login(c)\n")
    graph.refresh()
    assert "symbol:caller.py#outer" in graph.impact([EMAIL])["consumers"]
    (root / "login.py").rename(root / "signin.py")
    (root / "recovery.py").unlink()
    assert project_impact(graph, [EMAIL])["status"] == "degraded"
    stats = graph.refresh()
    assert stats["indexed"] == 1 and stats["removed"] == 2
    current = graph.impact([EMAIL])
    assert "symbol:signin.py#login" in current["consumers"]
    assert "symbol:caller.py#outer" in current["consumers"]
    assert "symbol:login.py#login" not in current["consumers"]
    assert "symbol:recovery.py#recovery" not in current["consumers"]
    retired = graph.store.conn.execute(
        "SELECT key FROM project_facts WHERE type='node' AND retired IS NOT NULL").fetchall()
    assert {r[0] for r in retired} == {"symbol:login.py#login", "symbol:recovery.py#recovery"}
    with GraphStore(tmp_path / "fresh.sqlite") as store:
        clean = ProjectGraph(root, 9, store, loader=lambda _: spec)
        clean.refresh(full=True)
        assert clean.impact([EMAIL]) == current
        assert graph.snapshot() == clean.snapshot()


def test_mandatory_packet_survives_overflow(project):
    graph, _ = project
    kwargs = dict(project_key="9", owned_paths=["client.py"], impact=graph.impact([EMAIL]),
                  planning_summary="context " * 1500, restrictions=["Do not deploy", "No customer writes"],
                  interface_contract="contract " * 500 + "END OF CONTRACT",
                  acceptance_checks=[f"check {n}" for n in range(20)])
    packet = compile_altitude_packet(**kwargs)
    text = render_altitude_prompt(packet)
    assert text == render_altitude_prompt(compile_altitude_packet(**kwargs))
    for part in ["END OF CONTRACT", "Do not deploy", "No customer writes", "check 19",
                 "contact journey", "client.py", packet["altitude_2_architecture"]["impact"]["revision"]]:
        assert part in text
    context = packet["altitude_2_architecture"]
    assert digest(context["context"]) == context["context_digest"]
    assert context["context"]["planning"] == kwargs["planning_summary"].strip()
    assert context["context_digest"] in text
    assert project_impact(None, [EMAIL])["status"] == "degraded"
    simple = compile_altitude_packet(owned_paths=["a"], planning_summary="long " * 3000)
    assert "graph unavailable" in render_altitude_prompt(simple)
    assert len(render_altitude_prompt(simple)) <= 3200


def test_stale_or_uncertain_ownership_blocks_inferred_scheduling(project, tmp_path):
    graph, spec = project
    queue = DurableScheduler(graph.root, tmp_path / "jobs.sqlite", graph=graph)
    job = {"id": "one", "file_scope": ["login.py"]}
    (graph.root / "login.py").write_text("def login(customer):\n    return customer.email\n")
    with pytest.raises(ValueError, match="stale"):
        queue.enqueue([job])
    graph.refresh()
    assert graph.impact([EMAIL])["requires_review"]
    with pytest.raises(ValueError, match="ownership"):
        queue.enqueue([job])
    assert not queue.status()
    graph.mark_stale()
    assert project_impact(graph, [EMAIL])["status"] == "degraded"


def test_gap_queries_require_current_evidence(project):
    graph, _ = project
    gaps = graph.gaps()
    assert gaps["unimplemented"] == ["requirement:missing"]
    assert "symbol:unrelated.py#currency" in gaps["unlinked_code"]
    assert gaps["untested_journeys"] == ["journey:signup"]
    assert gaps["satisfied"] == []
    proof = {REQ: dict(receipt="receipt:1", revision=graph.impact([REQ])["revision"])}
    assert graph.gaps(proof)["satisfied"] == [REQ]
    (graph.root / "api.py").write_text("def profile():\n    return 'changed'\n")
    graph.refresh()
    assert not graph.gaps(proof)["satisfied"]


def test_dispatch_reuses_exact_impact(project, monkeypatch, tmp_path):
    graph, _ = project
    runner = DurableTicketDispatch(graph.root, db_path=tmp_path / "jobs.db", graph=graph)
    item = dict(ticket_id=19, file_scope=["api.py"], restrictions=["Do not deploy"],
                run_metadata=dict(project_id=9, board_id=13, project_folder=str(graph.root)))
    runner.enqueue(10, [item])
    monkeypatch.setattr("distr.core.workflow.ticket_dispatch.hydrate_ticket_run_ref", lambda *a, **k: item)
    result, token = runner.dispatch_next()
    assert result["altitude_packet"]["altitude_2_architecture"]["impact"] == token["impact"]
    assert token["spec"]["resources"] == token["impact"]["resources"]
    assert "Do not deploy" in result["context"]
    assert "contact journey" in result["context"]
    assert "symbol:client.py#fetch" in result["context"]
    assert graph.evidence(result["run_metadata"]["context_digest"])["impact"] == token["impact"]


def test_approved_planning_selection_is_not_prompt_limited(tmp_path, monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from distr.core import db
    from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket
    from distr.core.db.projects import Project
    from distr.core.db.workflow import PlanItem, PlanWorkspace
    from distr.core.planning.service import _hash
    from distr.core.planning.sections import approved_graph_spec

    engine = create_engine(f"sqlite:///{tmp_path / 'planning.sqlite'}")
    db.Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db, "get_session", sessions)
    try:
        with sessions.begin() as session:
            shop = Project(name="Fixture", folder_location=str(tmp_path))
            session.add(shop)
            session.flush()
            ws = PlanWorkspace(project_id=shop.id, board_key="decisions:1", board_name="Fixture")
            board = KanbanBoard(name="Fixture", default_project_id=shop.id)
            session.add_all([ws, board])
            session.flush()
            lane = KanbanLane(board_id=board.id, name="Backlog")
            session.add(lane)
            session.flush()
            doc = json.dumps({"notes": "a" * 5000, "decisions_graph": {"nodes": [{"key": EMAIL}]}})
            items = [PlanItem(workspace_id=ws.id, item_type="prd", title=f"Feature {i}",
                              status="approved", content=doc if i == 0 else "approved") for i in range(9)]
            session.add_all(items + [PlanItem(workspace_id=ws.id, item_type="prd", title="Ignore",
                                              status="draft", content="draft")])
            session.flush()
            session.add(KanbanTicket(title="Fixture", lane_id=lane.id, source_provider="plan",
                                     source_external_id=_hash(f"plan:{ws.id}:item:{items[0].id}")[:16]))
        approved = approved_graph_spec(shop.id)
        assert len(approved["nodes"]) == 11
        assert approved["edges"][0]["kind"] == "tracks"
        assert EMAIL in {n["key"] for n in approved["nodes"]}
        from distr.core.cli import run
        monkeypatch.setenv("DECISIONS_CODEGRAPH_DB", str(tmp_path / "cli.sqlite"))
        flags = ["--root", str(tmp_path), "--project-id", str(shop.id), "--json"]
        assert run(["graph", "project-index", *flags, "--dry-run"])[0]["dry_run"]
        assert not (tmp_path / "cli.sqlite").exists()
        assert run(["graph", "project-index", *flags])[1] == 0
        result, code = run(["graph", "impact", EMAIL, *flags])
        assert code == 0 and result["status"] == "current"
        assert run(["graph", "evidence", result["revision"], *flags])[0]["nodes"][EMAIL]
        assert len(run(["graph", "gaps", *flags])[0]["unimplemented"]) == 9
        with GraphStore(tmp_path / "graph.sqlite") as store:
            graph = ProjectGraph(tmp_path, shop.id, store)
            graph.refresh()
            assert graph.impact(EMAIL)["project"] == str(shop.id)
            with sessions.begin() as session:
                session.get(PlanItem, items[0].id).status = "draft"
            assert project_impact(graph, EMAIL)["status"] == "degraded"
    finally:
        engine.dispose()


def test_reviewed_inference_and_rollback(project, tmp_path):
    graph, spec = project
    queue = DurableScheduler(graph.root, tmp_path / "jobs.db", graph=graph)
    (graph.root / "login.py").write_text("def login(customer):\n    return customer.email\n")
    graph.refresh()
    assert graph.impact(EMAIL)["requires_review"]
    spec["edges"].append(edge("symbol:login.py#login", "reads", EMAIL))
    graph.refresh()
    assert not graph.impact(EMAIL)["requires_review"]
    queue.enqueue([{"id": "A", "file_scope": ["login.py"]}])
    token = queue.take()
    graph.mark_stale()
    assert not queue.accept(token, "stale", changed_paths=["login.py"])
    fallback = DurableScheduler(graph.root, tmp_path / "jobs.db")
    fallback.enqueue([{"id": "B", "file_scope": ["login.py"]}])
    assert fallback.take()["ticket_id"] == "B"
    assert graph.evidence(token["impact"]["revision"])["nodes"]


def test_deleted_owner_invalidates_transitive_receipts_only(project, tmp_path):
    graph, _ = project
    queue = DurableScheduler(graph.root, tmp_path / "jobs.db", graph=graph)
    queue.enqueue([{"id": "A", "file_scope": ["api.py"]},
                   {"id": "B", "file_scope": ["login.py"], "depends_on": ["A"]},
                   {"id": "C", "file_scope": ["unrelated.py"]}])
    for key in ("A", "B", "C"):
        token = queue.take(key)
        assert queue.accept(token, "proof-" + key, changed_paths=token["spec"]["file_scope"])
    (graph.root / "api.py").unlink()
    assert queue.refresh_graph()["invalidated"] == ["A", "B"]
    assert queue.status()["C"]["receipt"] == "proof-C"
    assert project_impact(graph, API)["requires_review"]


def test_scoped_ids_and_unavailable_index(project):
    graph, spec = project
    other = ProjectGraph(graph.root, 10, graph.store, loader=lambda _: dict(spec, project="10"))
    assert project_impact(other, EMAIL)["status"] == "degraded"
    other.refresh()
    assert graph.impact(EMAIL)["revision"] != other.impact(EMAIL)["revision"]
    with pytest.raises(KeyError):
        graph.evidence(other.impact(EMAIL)["revision"])
    graph.store.close()
    assert project_impact(graph, EMAIL)["status"] == "degraded"


def test_phase_zero_scope_and_same_size_edit(project, tmp_path):
    import os
    from distr.core.evals.engineering_baseline import MANIFEST, development_cases

    graph, _ = project
    case = next(row for row in development_cases(json.loads(MANIFEST.read_text())) if row["id"] == "E01")
    path = graph.root / case["scope"][0]
    path.write_text("def title(s):\n    return s.rstrip()\n")
    graph.refresh()
    queue = DurableScheduler(graph.root, tmp_path / "jobs.db", graph=graph)
    queue.enqueue([{"id": case["id"], "file_scope": case["scope"], "acceptance_checks": [case["check"]]}])
    token = queue.take()
    assert queue.accept(token, "fixture:E01", changed_paths=case["scope"])
    stamp = path.stat()
    path.write_text("def title(s):\n    return s.lstrip()\n")
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert path.stat().st_size == stamp.st_size
    assert project_impact(graph, "symbol:titles.py#title")["status"] == "degraded"
    assert queue.refresh_graph()["invalidated"] == ["E01"]


def test_reader_can_share_but_not_mutate_contract(project, tmp_path):
    graph, _ = project
    queue = DurableScheduler(graph.root, tmp_path / "jobs.db", graph=graph)
    queue.enqueue([dict(id=str(k), read_paths=["api.py"], read_only=True) for k in (1, 2)])
    assert queue.take("1") and queue.take("2")
    assert queue.status()["1"]["claims"]["api:" + API] == "read"
    queue.enqueue([dict(id="writer", file_scope=["client.py"], graph_refs=[API])])
    assert not queue.take("writer")
