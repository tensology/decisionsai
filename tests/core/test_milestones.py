"""Phase 6 acceptance using real SQLite Planning, board, thread, queue and Git fixtures."""
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from distr.core import db
from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket
from distr.core.db.planning_engine import PlanTicketContract
from distr.core.db.projects import Project
from distr.core.db.workflow import DevelopmentWorkItem, PlanWorkspace, PlanItem
from distr.core.planning.milestones import MilestoneCompiler
from distr.core.workflow.durable_scheduler import DurableScheduler
from tests.core.test_adaptive_relay import git
from tests.core.test_independent_relay import case


def requirement(key, **fields):
    return dict(dict(id=key, actor="Member", outcome=f"Observe {key}", acceptance_checks=["behaviour"],
                     file_scope=[key + ".py"], interface_contract=f"api:{key}", interface_version="1",
                     estimate_microusd=250000), **fields)


@pytest.fixture
def env(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-b", "main")
    (root / "features.py").write_text("enabled = ['A', 'B']\n")
    git(root, "add", ".")
    git(root, "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
        "-c", "core.hooksPath=/dev/null", "commit", "--no-gpg-sign", "-m", "fixture")
    path = tmp_path / "project.db"
    engine = create_engine(f"sqlite:///{path}")
    monkeypatch.setattr(db, "engine", engine)
    db.Base.metadata.create_all(engine)
    with Session(engine) as s:
        s.add_all([Project(id=9, name="Test", folder_location=str(root), kanban_board_id=13),
                   KanbanBoard(id=13, name="Test", default_project_id=9),
                   KanbanLane(id=1, board_id=13, name="Backlog"),
                   PlanWorkspace(id=1, board_key="decisions:13", project_id=9),
                   PlanItem(id=1, workspace_id=1, status="approved", stored_content="{}"),
                   PlanItem(id=2, workspace_id=1, status="draft", stored_content='{"requirements":[{}]}')])
        s.add_all(KanbanTicket(lane_id=1, title="Observe " + key, linked_project_id=9) for key in "CD")
        s.commit()

    def save(items):
        with Session(engine) as s:
            s.get(PlanItem, 1).stored_content = json.dumps({"requirements": items})
            s.commit()

    def counts():
        with Session(engine) as s:
            return tuple(s.query(model).count() for model in (KanbanTicket, PlanTicketContract, DevelopmentWorkItem))

    queue = DurableScheduler(root, path)
    probes = {f"{k}/main": [case("behaviour", f"import features; print('{k}' in features.enabled)", "True")]
              for k in "ABE"}
    compiler = MilestoneCompiler(queue, 1, 1, probes=probes, enabled=True)
    yield SimpleNamespace(compiler=compiler, queue=queue, save=save, counts=counts, engine=engine, root=root)
    engine.dispose()


def approve(env):
    return env.compiler.approve(env.compiler.preview()["approval"])


def test_ten_outcomes_and_manual_edits(env):
    env.save([requirement(k) for k in "ABCDEFGHI"] + [requirement("J", actor="TBD")])
    p = env.compiler.preview()
    assert env.counts() == (2, 0, 0)
    assert p["additions"] == [k + "/main" for k in "EFGHI"]
    assert len(p["outcomes"]) == 10 and set(p["links"]) == {"C/main", "D/main"}
    assert list(p["blocked"]) == ["J/main"]
    assert p["outcomes"]["A/main"]["evidence"][0]["status"] == "passed"
    assert p["outcomes"]["E/main"]["evidence"][0]["status"] == "failed"
    result = env.compiler.approve(p["approval"])
    assert env.counts() == (7, 7, 7)
    assert len(env.queue.status()) == 5
    e = result["outcomes"]["E/main"]
    with Session(env.engine) as s:
        t = s.get(KanbanTicket, e["ticket_id"])
        assert t.source_chat_id == e["thread_id"]
        t.description = "Owner edit"
        s.commit()
    again = approve(env)
    assert not again["additions"] and not again["changed"]
    assert env.counts() == (7, 7, 7)
    with Session(env.engine) as s:
        assert s.get(KanbanTicket, e["ticket_id"]).description == "Owner edit"
    assert env.queue.take()["spec"]["execution_tier"] == "T2"


def test_selective_fence_and_receipt_retention(env):
    spec = [requirement("api"), requirement("consumer", consumes=["api"]), requirement("other")]
    env.save(spec)
    rows = approve(env)["outcomes"]
    api, consumer, other = [str(rows[k + "/main"]["ticket_id"]) for k in ("api", "consumer", "other")]
    assert env.queue.accept(env.queue.take(api), "api-v1", changed_paths=["api.py"])
    active = env.queue.take(consumer)
    assert env.queue.accept(env.queue.take(other), "unrelated", changed_paths=["other.py"])
    spec[0]["interface_version"] = "2"
    env.save(spec)
    assert env.compiler.reconcile() == ["api/main", "consumer/main"]
    assert not env.queue.validate_attempt(active)
    assert env.queue.status()[api]["superseded_receipt"] == "api-v1"
    assert env.queue.status()[other]["receipt"] == "unrelated"
    assert env.queue.take() is None
    approve(env)
    assert env.queue.take(consumer) is None
    assert env.queue.take(api)["spec"]["interface_version"] == "2"
    assert env.queue.status()[other]["receipt"] == "unrelated"


def test_permission_gates_only_dependants(env):
    env.save([requirement("permissions", permission_required=True),
              requirement("edit", depends_on=["permissions"]), requirement("save", depends_on=["edit"]),
              requirement("independent")])
    plan = approve(env)
    assert "save/main -> edit/main -> permissions/main" in plan["blocked"]["save/main"][0]
    assert env.queue.take()["spec"]["milestone_key"] == "independent/main"
    assert env.queue.take() is None and env.counts() == (3, 1, 1)


def test_contradictions_missing_and_cycle_paths(env):
    env.save([requirement("allow", permission="allow", rule="delete"),
              requirement("deny", permission="deny", rule="delete"),
              requirement("x", depends_on=["y"]), requirement("y", depends_on=["x"]),
              requirement("bad", depends_on=["missing"])])
    p = approve(env)
    assert "allow/main -> delete -> deny/main" in p["blocked"]["deny/main"][0]
    assert "x/main -> y/main -> x/main" in p["blocked"]["x/main"][0]
    assert "bad/main -> missing" in p["blocked"]["bad/main"][0]
    assert not env.queue.status()


def test_preview_expansion_obsolete_and_rollback(env):
    env.save([requirement("edit"), requirement("unused")])
    first = approve(env)
    env.save([requirement("edit", authority=["deploy"]), requirement("guess", file_scope=[], description="src/ui.py")])
    p = env.compiler.preview()
    assert p["obsolete"] == ["unused/main"] and p["expanded"] == ["edit/main"]
    assert p["outcomes"]["guess/main"]["suggested_paths"] == ["src/ui.py"]
    with pytest.raises(ValueError):
        env.compiler.approve(first["approval"])
    with pytest.raises(PermissionError):
        env.compiler.approve(p["approval"])
    env.compiler.approve(p["approval"], approve_expansion=True)
    env.compiler.suspend()
    assert env.queue.take() is None
    assert env.counts() == (4, 2, 2)
    with pytest.raises(PermissionError):
        approve(env)


def test_two_outcomes_and_graph_checks(env, tmp_path):
    from distr.core.codegraph.project_graph import ProjectGraph
    from distr.core.codegraph.store import GraphStore

    feature = requirement("feature", graph_refs=["requirement:profile"], outcomes=[
        dict(id="create", outcome="Create profile", file_scope=["create.py"]),
        dict(id="view", outcome="View profile", file_scope=["view.py"], depends_on=["feature/create"])])
    env.save([feature])
    spec = dict(project="9", nodes=[dict(key="requirement:profile", source="approved"),
                                  dict(key="test:profile", check="profile journey", source="tests/profile.py:1")],
                edges=[dict(src="test:profile", kind="verifies", dst="requirement:profile", source="approved")])
    with GraphStore(tmp_path / "facts.sqlite") as store:
        graph = ProjectGraph(env.root, 9, store, loader=lambda _: spec)
        graph.refresh()
        env.queue.graph = graph
        rows = approve(env)["outcomes"]
        assert set(rows) == {"feature/create", "feature/view"}
        token = env.queue.take()
        assert token["spec"]["milestone_key"] == "feature/create"
        assert "profile journey" in token["spec"]["acceptance_checks"]
        assert token["impact"]["revision"] == rows["feature/create"]["impact"]["revision"]
        assert env.queue.take() is None


def test_atomic_failure_and_stale_preview(env, monkeypatch):
    import distr.core.planning.milestones as module
    env.save([requirement("one"), requirement("two")])
    stamp = env.compiler.preview()["approval"]
    env.save([requirement("three"), requirement("four")])
    with pytest.raises(ValueError, match="preview changed"):
        env.compiler.approve(stamp)
    original = module._ensure_development_thread
    def fail(db, ws, record):
        if record.title == "Observe four":
            raise RuntimeError("thread failure")
        return original(db, ws, record)
    monkeypatch.setattr(module, "_ensure_development_thread", fail)
    with pytest.raises(RuntimeError, match="thread failure"):
        approve(env)
    assert env.counts() == (2, 0, 0)
    assert not env.queue.status()


def test_approved_contract_to_independent_verification(env, monkeypatch, tmp_path):
    from distr.core.workflow.relay_engine import AdaptivePolicy, run_adaptive_relay
    from distr.core.trust.independent import VerificationGate
    from tests.core.test_adaptive_relay import route, LOCAL, response, USD

    monkeypatch.setenv("DECISIONS_STATE_DIR", str(tmp_path / "artifacts"))
    env.save([requirement("permissions", permission_required=True),
              requirement("blocked", depends_on=["permissions"]),
              requirement("new", exclusions=["no network"], estimate_microusd=None)])
    result = approve(env)
    entry = result["outcomes"]["new/main"]
    assert entry["contract"]["estimate_microusd"] > 0
    policy = AdaptivePolicy("budget", 10*USD, 2*USD, ("local",), (LOCAL,))
    plan, locked = env.compiler.prepare_relay(entry["ticket_id"], policy, lambda _: dict(version="v1", cases=[
        case("behaviour", "import new; print(new.VALUE)", "7"),
        case("regression", "import features; print(features.enabled)", "['A', 'B']")]))
    calls = []
    def builder(request, **options):
        calls.append(request)
        return response(options, edits={"new.py": "VALUE = 7\n"})
    token = env.queue.take()
    staged = run_adaptive_relay(chat_id=entry["thread_id"], scheduler=env.queue, token=token,
                                plan=plan, policy=locked, routes=[route(builder)])
    assert staged["status"] == "staged", staged
    assert len(calls) == 1 and calls[0]["restrictions"] == ["no network"]
    assert env.queue.take() is None
    gate = VerificationGate(env.queue, locked, lambda: dict(policy="1", checks="1", dependencies="1"), enabled=True)
    assert gate.verify(token)["verified"]
    env.save([requirement("new", interface_version="2")])
    env.compiler.reconcile()
    assert gate.history(entry["ticket_id"])[-1]["state"] == "superseded"
    assert not env.queue.validate_attempt(token)
    assert not (env.root / "new.py").exists()


def test_revoke_last_approval_and_preserve_board(env):
    env.save([requirement("work")])
    initial = approve(env)
    assert approve(env)["revision"] == initial["revision"]
    attempt = env.queue.take()
    with Session(env.engine) as session:
        session.get(PlanItem, 1).status = "draft"
        session.commit()
    assert env.compiler.reconcile() == ["work/main"]
    assert not env.queue.validate_attempt(attempt)
    assert not env.queue.take()
    assert env.counts() == (3, 1, 1)


def test_old_credit_cannot_cover_a_regression(env):
    env.save([requirement("A"), requirement("next", depends_on=["A"])])
    first = approve(env)
    assert first["outcomes"]["A/main"]["state"] == "satisfied"
    (env.root / "features.py").write_text("enabled = []\n")
    git(env.root, "add", ".")
    git(env.root, "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
        "-c", "core.hooksPath=/dev/null", "commit", "--no-gpg-sign", "-m", "regression")
    preview = env.compiler.preview()
    assert preview["additions"] == ["A/main"]
    assert preview["changed"] == ["A/main", "next/main"]
    assert preview["base"] != first["base"]
    assert env.compiler.reconcile() == preview["changed"]
    assert env.queue.take() is None
    approved = env.compiler.approve(preview["approval"])
    assert env.queue.take()["ticket_id"] == str(approved["outcomes"]["A/main"]["ticket_id"])
    assert env.queue.take() is None
