"""Autonomous engineering 1.1 to 1.4. Real SQLite, process and checkout boundaries."""
import multiprocessing
import subprocess
import threading

import pytest

from distr.core.workflow import ticket_dispatch
from distr.core.workflow.board_scheduler import BoardLeaseScheduler, plan_board_waves
from distr.core.workflow.durable_scheduler import DurableScheduler


def ticket(key, *paths, **extra):
    return dict(id=key, file_scope=list(paths), **extra)


@pytest.fixture
def root(tmp_path):
    repo = tmp_path / "checkout"
    repo.mkdir()
    return repo


def service(root, **kwargs):
    return DurableScheduler(root, root.parent / "project.sqlite", **kwargs)


def _race(root, barrier, worker, outcomes):
    db = root.parent / "project.sqlite"
    manager = BoardLeaseScheduler(root, db)
    scope = ["api/"] if worker == 0 else ["api/users.py"]
    for n in range(100):
        barrier.wait(30)
        grant = manager.acquire_ticket_leases(f"board-{worker}", worker, scope)
        outcomes[2*n + worker] = grant["ok"]
        barrier.wait(30)
        if grant["ok"]:
            assert manager.release_ticket_leases("board", worker, lease=grant) == 1


def test_100_synchronised_process_races(root):
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(2)
    outcomes = ctx.Array("i", 200)
    children = [ctx.Process(target=_race, args=(root, barrier, i, outcomes)) for i in (0, 1)]
    try:
        for child in children:
            child.start()
        for child in children:
            child.join(60)
            assert child.exitcode == 0
        assert all(a + b == 1 for a, b in zip(outcomes[::2], outcomes[1::2]))
    finally:
        for child in children:
            if child.is_alive():
                child.kill()
                child.join()


def test_dependencies_and_external_receipts(root):
    jobs = [ticket("A", "a", depends_on=["B"]), ticket("B", "b", depends_on=["A"]),
            ticket("C", "c"), ticket("D", "d", depends_on=["external"])]
    queue = service(root)
    queue.enqueue(jobs)
    assert queue.status()["A"]["reason"] == "cycle: A -> B -> A"
    assert queue.status()["D"]["reason"] == "unknown: D -> external"
    assert queue.take()["ticket_id"] == "C"
    assert not queue.take()
    with pytest.raises(ValueError):
        queue.record_external("external", "")
    with pytest.raises(ValueError):
        queue.record_external("A", "override")
    queue.record_external("external", "verified:10")
    assert service(root).take()["ticket_id"] == "D"
    assert not queue.take()
    blocked = {}
    assert plan_board_waves(jobs, blocked=blocked) == [[jobs[2]]]
    assert set(blocked) == {"A", "B", "D"}
    with pytest.raises(ValueError):
        queue.enqueue([jobs[0], jobs[0]])
    with pytest.raises(ValueError):
        queue.enqueue([ticket("A", "other")])
    with pytest.raises(ValueError):
        queue.enqueue([ticket("E", "other", depends_on="A")])


def _reserve_then_wait(root, event):
    service(root, clock=lambda: 100, ttl=10).enqueue([ticket("A", "a")])
    event.set()
    threading.Event().wait(60)


def test_kill_after_reservation_and_fence_stale_results(root):
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Event()
    child = ctx.Process(target=_reserve_then_wait, args=(root, ready))
    child.start()
    try:
        assert ready.wait(15)
    finally:
        child.kill()
        child.join()
    now = 101
    queue = service(root, clock=lambda: now, ttl=10)
    queue.enqueue([ticket("A", "a")])
    old = queue.take()
    assert old["generation"] == 1 and not queue.take()
    assert queue.renew(old)
    now = 111
    new = queue.take()
    assert new["generation"] > old["generation"] and new["attempt"] != old["attempt"]
    assert not queue.take()
    assert not queue.renew(old)
    assert not queue.release(old)
    assert not queue.accept(old, "stale", changed_paths=["a"])
    assert queue.accept(new, "good", changed_paths=["a"])
    assert service(root).status()["A"]["receipt"] == "good"


def test_continuous_readiness_and_atomic_claims(root):
    queue = service(root)
    queue.enqueue([ticket("long", "long"), ticket("short", "short"),
                   ticket("next", "next", depends_on=["short"])])
    long = queue.take("long")
    short = queue.take("short")
    assert long and short and not queue.take()
    assert queue.accept(short, "verified-1", changed_paths=["short"])
    assert service(root).take()["ticket_id"] == "next"
    assert queue.renew(long)
    queue.enqueue([ticket("blocked", "long", "free"), ticket("free", "free")])
    assert queue.take("free")
    assert "long" in queue.status()["blocked"]["reason"]
    queue.cancel("free")
    assert queue.release(long)
    assert queue.take("blocked")


@pytest.mark.parametrize("kind", ["schema", "api", "rule", "test"])
def test_named_resources_and_shared_reads(root, kind):
    queue = service(root)
    resource = dict(kind=kind, name="billing", mode="read")
    queue.enqueue([ticket(k, read_only=True, read_paths=["shared"], resources=[resource])
                   for k in ("1", "2")])
    assert queue.take("1") and queue.take("2")
    queue.enqueue([ticket("3", "independent", resources=[dict(resource, mode="write")]),
                   ticket("4", "shared")])
    assert not queue.take()
    queue.cancel("1")
    assert not queue.take()
    queue.cancel("2")
    assert queue.take("3") and queue.take("4")


def test_alias_rename_and_invalid_scopes(root):
    (root / "API").mkdir()
    (root / "alias").symlink_to(root / "API")
    (root / "escape").symlink_to(root.parent)
    queue = service(root)
    queue.enqueue([ticket("rename", renames=[["alias/old", "new"]])])
    assert queue.take()
    queue.enqueue([ticket("one", "./API"), ticket("two", "NEW"), ticket("three", "api\\old")])
    assert not queue.take()
    for path in ("", ".", "../x", "foo/../x", "escape/file", "/tmp/test", "C:\\a", "*.py", ".git/config"):
        with pytest.raises(ValueError):
            queue.enqueue([ticket("bad", path)])
    with pytest.raises(ValueError):
        queue.enqueue([ticket("empty")])
    assert "bad" not in queue.status()


def test_block_dirty_input_base_or_undeclared_write(root):
    def git(*args):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)
    git("init", "-b", "main")
    def commit():
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "-c", "core.hooksPath=/dev/null", "commit", "--no-gpg-sign", "--allow-empty", "-m", "fixture")
    commit()
    queue = service(root)
    queue.enqueue([ticket("input", "a", read_paths=["contract"]), ticket("head", "b"),
                   ticket("drift", "c")])
    a, b, c = (queue.take(k) for k in ("input", "head", "drift"))
    (root / "contract").write_text("outside edit")
    assert not queue.accept(a, "bad", changed_paths=["a"])
    assert not queue.accept(c, "bad", changed_paths=["other"])
    commit()
    assert not queue.accept(b, "bad", changed_paths=["b"])
    assert all(job["state"] == "blocked" for job in queue.status().values())


def test_pause_fence_resume_priority_and_age(root):
    now = 0
    queue = service(root, clock=lambda: now)
    queue.pause()
    queue.enqueue([ticket("old", "a"), ticket("routine", "b")])
    now = 180
    queue.enqueue([ticket("new", "a", complexity_kind="critical"),
                   ticket("important", "b", complexity_kind="critical")])
    assert not queue.take()
    queue.resume()
    token = queue.take("old")
    assert token and queue.take("routine")
    queue.pause(fence=True)
    assert not queue.renew(token) and not queue.take()
    queue.resume()
    assert queue.take("important") and queue.take("new")


def test_ticket_dispatch_hydrates_only_ready_work(root, monkeypatch):
    runner = ticket_dispatch.DurableTicketDispatch(root, db_path=root.parent / "project.sqlite")
    def item(key):
        return {"ticket_id": key, "run_metadata": {"project_folder": str(root), "board_id": key,
                "project_id": 9}, "file_scope": ["x"]}
    wrong = item(1)
    wrong["run_metadata"]["ticket_id"] = 88
    with pytest.raises(ValueError, match="identity changed"):
        runner.enqueue(15, [wrong])
    runner.enqueue(15, [item(1), item(2)])
    calls = []
    def hydrate(spec, workflow_id, automatic):
        assert automatic and workflow_id == 15
        calls.append(spec["ticket_id"])
        return item(spec["ticket_id"])
    monkeypatch.setattr(ticket_dispatch, "hydrate_ticket_run_ref", hydrate)
    stop = threading.Event()
    def launch(work, token):
        assert work["run_metadata"]["scheduler_attempt"] == token["attempt"]
        assert runner.scheduler.accept(token, f"receipt-{token['ticket_id']}", changed_paths=["x"])
        if len(calls) == 2:
            stop.set()
    runner.serve(launch, stop)
    assert calls == [1, 2]
    assert not runner.dispatch_next()


def test_legacy_reissue_requires_current_fence(root):
    scheduler = BoardLeaseScheduler(root, root.parent / "project.sqlite")
    old = scheduler.acquire_ticket_leases("board", 1, ["a"])
    assert scheduler.release_ticket_leases("board", 1) == 1
    new = scheduler.acquire_ticket_leases("board", 1, ["a"])
    assert not scheduler.release_ticket_leases("board", 1, lease=old)
    assert not scheduler.release_ticket_leases("board", 1)
    assert scheduler.release_ticket_leases("board", 1, lease=new) == 1


def test_waiting_writer_gets_turn_before_later_readers(root):
    now = 0
    queue = service(root, clock=lambda: now)
    def reader(key):
        return ticket(key, read_only=True, read_paths=["shared"])
    queue.enqueue([reader("first")])
    assert queue.take()
    queue.enqueue([ticket("write", "shared")])
    now += 5
    queue.enqueue([reader("later")])
    assert not queue.take()
    queue.cancel("first")
    assert queue.take()["ticket_id"] == "write"
    assert not queue.take()
    queue.cancel("write")
    assert queue.take()["ticket_id"] == "later"


def test_hydration_rejects_reassigned_repository(root, monkeypatch):
    runner = ticket_dispatch.DurableTicketDispatch(root, db_path=root.parent / "project.sqlite")
    runner.enqueue(9, [{"ticket_id": 42, "file_scope": ["src"],
                        "run_metadata": {"board_id": 13, "project_id": 9, "project_folder": str(root)}}])
    monkeypatch.setattr(ticket_dispatch, "hydrate_ticket_run_ref",
                        lambda *a, **kw: {"run_metadata": {"project_folder": str(root.parent)}})
    with pytest.raises(ValueError, match="repository changed"):
        runner.dispatch_next()
    assert runner.scheduler.status()["42"]["state"] == "cancelled"


def test_unresolved_blueprint_and_numeric_dependency(root):
    from distr.core.planning.blueprint_compiler import compile_blueprint_to_ticket_dag
    items = [{"id": 5, "title": "Unknown scope", "type": "api"},
             {"id": 6, "title": "Known scope", "file_scope": ["a"], "type": "api", "depends_on": [5]}]
    def compile_items():
        return compile_blueprint_to_ticket_dag(items, autonomy_db_path=str(root.parent / "autonomy.db"))
    compiled = compile_items()
    assert compiled[1]["depends_on"] == [compiled[0]["id"]]
    blocked = {}
    assert not plan_board_waves(compiled, blocked=blocked)
    assert len(blocked) == 2
    with pytest.raises(ValueError):
        service(root).enqueue(compiled)
    items[0]["file_scope"] = ["../outside"]
    with pytest.raises(ValueError):
        compile_items()


def test_repository_isolation_and_cross_board_queue(root):
    other = root.parent / "second"
    other.mkdir()
    alias = root.parent / "symlink"
    alias.symlink_to(root)
    queue = service(root)
    queue.enqueue([ticket("A", "src", board_id=1)])
    assert queue.take()
    service(alias).enqueue([ticket("B", "src/x", board_id=2)])
    assert not service(alias).take()
    independent = service(other)
    independent.enqueue([ticket("A", "src", board_id=2)])
    assert independent.take()
    assert queue.cancel("A")
    assert service(alias).take()["ticket_id"] == "B"


def test_expiry_during_version_read_rejects_result(root, monkeypatch):
    from distr.core.workflow import durable_scheduler
    now = 10
    queue = service(root, ttl=10, clock=lambda: now)
    queue.enqueue([ticket("1", "file")])
    token = queue.take()
    original = durable_scheduler.input_version
    def delayed(*args):
        nonlocal now
        now = 21
        return original(*args)
    monkeypatch.setattr(durable_scheduler, "input_version", delayed)
    assert not queue.accept(token, "late", changed_paths=["file"])
    assert queue.take()["generation"] == 2


def test_real_kanban_hydration_reopens_same_project_database(root, monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from distr.core import db
    from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket
    from distr.core.db.projects import Project

    path = root.parent / "application.sqlite"
    engine = create_engine(f"sqlite:///{path}")
    db.Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db, "db_path", str(path))
    monkeypatch.setattr(db, "get_session", sessions)
    monkeypatch.setattr(ticket_dispatch, "get_session", sessions)
    monkeypatch.setattr("distr.core.incoming.speculative_shadow.get_shadow_result", lambda **kw: None)
    try:
        with sessions.begin() as session:
            project = Project(name="Example", folder_location=str(root))
            session.add(project)
            session.flush()
            board = KanbanBoard(name="Example", default_project_id=project.id)
            session.add(board)
            session.flush()
            lane = KanbanLane(name="In Progress", board_id=board.id)
            session.add(lane)
            session.flush()
            card = KanbanTicket(title="Original", lane_id=lane.id, linked_project_id=project.id)
            session.add(card)
        item = ticket_dispatch.build_ticket_run_item(card.id, 9)
        item["file_scope"] = ["src"]
        ticket_dispatch.DurableTicketDispatch(root).enqueue(9, [item])
        with sessions.begin() as session:
            session.get(KanbanTicket, card.id).title = "Current title"
        runner = ticket_dispatch.DurableTicketDispatch(root)
        hydrated, token = runner.dispatch_next()
        assert hydrated["run_metadata"]["ticket_title"] == "Current title"
        assert runner.scheduler.accept(token, "verified:fixture", changed_paths=["src/one"])
        with engine.connect() as connection:
            states = connection.exec_driver_sql(
                "SELECT state FROM relay_transitions_v1 ORDER BY event_id").scalars().all()
            assert states == ["reserved", "running", "verified"]
    finally:
        engine.dispose()
