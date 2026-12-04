import contextlib

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from distr.core.db import Base
from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket
from distr.core.kanban import jira_intake as intake
from distr.core.kanban import jira_work_lifecycle as jlife


def _session_factory(monkeypatch, tmp_path=None):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'stage.db'}" if tmp_path else "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)

    @contextlib.contextmanager
    def get_session():
        session = factory()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    monkeypatch.setattr(intake, "get_session", get_session)
    monkeypatch.setattr(jlife, "get_session", get_session)
    monkeypatch.setattr(jlife, "engine", engine)
    monkeypatch.setattr(intake, "engine", engine)
    jlife.ensure_tables()
    return get_session, engine


def test_stage_batch_creates_and_skips_existing(monkeypatch, tmp_path):
    get_session, engine = _session_factory(monkeypatch, tmp_path)
    with get_session() as session:
        board = KanbanBoard(name="Client", agent_source_lane="Backlog", default_project_id=3, default_workflow_id=9)
        session.add(board)
        session.flush()
        session.add(KanbanLane(board_id=board.id, name="Backlog", position=0))
        session.flush()
        board_id = board.id

    drafts = [
        {"title": "ACME-1: One", "description": "Do one", "external_id": "ACME-1", "key": "ACME-1"},
        {"title": "ACME-2: Two", "description": "Do two", "external_id": "ACME-2", "key": "ACME-2"},
        {"title": "ACME-3: Three", "description": "Do three", "external_id": "ACME-3", "key": "ACME-3"},
    ]
    first = intake.stage_jira_intake_batch(board_id=board_id, drafts=drafts)
    assert len(first["created"]) == 3
    second = intake.stage_jira_intake_batch(board_id=board_id, drafts=drafts)
    assert len(second["created"]) == 0
    assert len(second["skipped"]) == 3
    with get_session() as session:
        rows = session.query(KanbanTicket).order_by(KanbanTicket.id).all()
        assert [r.external_id for r in rows] == ["ACME-1", "ACME-2", "ACME-3"]
        assert all(r.source_provider == "jira" for r in rows)
    with engine.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM jira_work_lifecycles")).scalar_one() == 3


def test_automatic_initiative_intake_routes_by_jira_project(monkeypatch, tmp_path):
    from distr.core.initiative.action_handlers import run_jira_intake_from_initiative

    get_session, engine = _session_factory(monkeypatch, tmp_path)
    monkeypatch.setattr("distr.core.db.get_session", get_session)
    monkeypatch.setattr("distr.core.kanban.ticket_audit.append_ticket_audit_entry", lambda *a, **kw: None)
    with get_session() as session:
        boards = [
            KanbanBoard(name="Active unrelated board", source="database", in_use=True),
            KanbanBoard(name="Player", source="jira", external_board_id="35"),
            KanbanBoard(name="Other Jira site", source="jira", external_board_id="36"),
        ]
        session.add_all(boards)
        session.flush()
        lanes = [KanbanLane(board_id=board.id, name="Backlog", position=0) for board in boards]
        session.add_all(lanes)
        session.flush()
        first, player, other = [lane.id for lane in lanes]
        for lane, key, site in (
            (player, "PLAYER1-51", "club.atlassian.net"),
            (first, "PLAYER1-44", "club.atlassian.net"),
            (other, "PLAYER1-90", "other.atlassian.net"),
        ):
            session.add(KanbanTicket(
                lane_id=lane, title=key, source_provider="jira", source_external_id=key,
                source_url=f"https://{site}/browse/{key}",
            ))
    monkeypatch.setattr(intake, "load_jira_account", lambda: {"domain": "club.atlassian.net"})
    fetched = []

    def fake_fetch(account, keys):
        fetched.extend(keys)
        return [{"key": key, "fields": {"summary": key, "description": "Example issue"}} for key in keys]

    monkeypatch.setattr(intake, "fetch_jira_issues", fake_fetch)
    monkeypatch.setattr(intake, "notify_jira_intake_digest", lambda **kwargs: False)
    payload = {"issue_keys": ["PLAYER1-51", "PLAYER1-44", "UNKNOWN-2", "PLAYER1-90"]}
    result = run_jira_intake_from_initiative(payload)
    assert fetched == ["PLAYER1-90"]
    assert [row["key"] for row in result["created"]] == ["PLAYER1-90"]
    assert result["unrouted"] == ["UNKNOWN-2"]
    assert result["skipped"] == ["PLAYER1-51", "PLAYER1-44"]
    with get_session() as session:
        added = session.query(KanbanTicket).filter_by(id=result["created"][0]["id"]).one()
        assert added.lane_id == player
        session.add(KanbanTicket(
            lane_id=other, title="Cross-project board item",
            source_provider="jira", source_external_id="PLAYER1-55",
            source_url="https://club.atlassian.net/browse/PLAYER1-55",
        ))
    repeated = run_jira_intake_from_initiative({"issue_keys": ["PLAYER1-90", "PLAYER1-92"]})
    assert not repeated["created"]
    assert repeated["skipped"] == ["PLAYER1-90"]
    assert repeated["unrouted"] == ["PLAYER1-92"]
    assert fetched == ["PLAYER1-90"]
    with engine.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM jira_intake_batches")).scalar_one() == 1
