"""Planning files in .planning are the source of truth; the database keeps an index."""
from __future__ import annotations

import contextlib
import hashlib
import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from distr.core.db import Base
from distr.core.db.projects import Project
from distr.core.db.workflow import PlanItem
from distr.core.planning import file_migration, files
from distr.core.planning import service


@pytest.fixture()
def plan(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'plan.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    @contextlib.contextmanager
    def get_session():
        db = factory()
        try:
            yield db
        finally:
            db.close()

    monkeypatch.setattr(service, "get_session", get_session)
    folder = tmp_path / "project"
    folder.mkdir()
    with get_session() as db:
        project = Project(name="Files", folder_location=str(folder))
        db.add(project)
        db.commit()
        project_id = project.id
    workspace = service.ensure_workspace(board_key="decisions:900", board_provider="decisions",
                                         board_name="Files", project_id=project_id)
    return {"workspace": workspace, "folder": folder, "session": get_session, "db_path": tmp_path / "plan.db"}


def _sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_new_plans_write_to_dot_planning(plan):
    item = service.create_item(workspace_id=plan["workspace"]["id"], item_type="brief", content="Hello")
    assert plan["workspace"]["root_path"].endswith("/.planning")
    assert Path(item["file_path"]).parent == (plan["folder"] / ".planning").resolve()
    assert not (plan["folder"] / "planning").exists()


def test_read_comes_from_the_file(plan):
    item = service.create_item(workspace_id=plan["workspace"]["id"], item_type="brief", content="Saved")
    Path(item["file_path"]).write_text("Changed on disk", encoding="utf-8")
    items = service.get_workspace(plan["workspace"]["id"])["items"]
    assert next(row for row in items if row["id"] == item["id"])["content"] == "Changed on disk"


def test_save_writes_file_hash_and_history(plan):
    item = service.create_item(workspace_id=plan["workspace"]["id"], item_type="brief", content="One")
    updated = service.update_item(item["id"], content="Two", expected_revision=1)
    path = Path(updated["file_path"])
    assert path.read_text(encoding="utf-8") == "Two"
    with plan["session"]() as db:
        row = db.get(PlanItem, item["id"])
        assert row.content_hash == _sha("Two")
    history = sorted((path.parent / "history" / str(item["id"])).iterdir())
    assert [p.read_text(encoding="utf-8") for p in history] == ["One", "Two"]
    assert history[-1].name.endswith("-r2.md")


def test_outside_edit_refreshes_the_hash(plan):
    item = service.create_item(workspace_id=plan["workspace"]["id"], item_type="brief", content="One")
    Path(item["file_path"]).write_text("Outside", encoding="utf-8")
    service.reconcile_workspace(plan["workspace"]["id"])
    with plan["session"]() as db:
        assert db.get(PlanItem, item["id"]).content_hash == _sha("Outside")


def test_db_copy_can_be_cleared_and_reads_still_work(plan, monkeypatch):
    monkeypatch.setattr(service, "KEEP_DB_COPY", False)
    item = service.create_item(workspace_id=plan["workspace"]["id"], item_type="brief", content="Only on disk")
    with plan["session"]() as db:
        assert db.get(PlanItem, item["id"]).stored_content == ""
    items = service.get_workspace(plan["workspace"]["id"])["items"]
    assert next(row for row in items if row["id"] == item["id"])["content"] == "Only on disk"


def test_read_falls_back_to_plain_planning_folder(tmp_path):
    legacy = tmp_path / "proj" / "planning"
    legacy.mkdir(parents=True)
    (legacy / "1-brief.md").write_text("Legacy text", encoding="utf-8")
    assert files.read_item_file(tmp_path / "proj" / ".planning" / "1-brief.md") == "Legacy text"
    assert files.readable_plan_dir(tmp_path / "proj") == legacy.resolve()
    assert files.project_plan_dir(tmp_path / "proj") == (tmp_path / "proj" / ".planning").resolve()
    row = PlanItem(content="db text", file_path=str(tmp_path / "proj" / ".planning" / "1-brief.md"))
    assert row.content == "db text"  # an explicit value set in this session wins
    fresh = PlanItem(file_path=str(tmp_path / "proj" / ".planning" / "1-brief.md"))
    fresh.stored_content = ""
    assert fresh.content == "Legacy text"


def _legacy_db(tmp_path):
    root = tmp_path / "client" / "planning"
    root.mkdir(parents=True)
    db = tmp_path / "settings.db"
    conn = sqlite3.connect(db)
    conn.executescript("""
        create table plan_workspaces (id integer primary key, board_key text, board_provider text, board_name text,
            project_id integer, root_path text, status text, created_at text, modified_at text);
        create table plan_items (id integer primary key, workspace_id integer, title text, content text,
            content_format text, file_path text, content_hash text);
        create table plan_item_revisions (id integer primary key, item_id integer, revision integer, content text, created_at text);
    """)
    conn.execute("insert into plan_workspaces values (1,'decisions:1','decisions','Client',7,?,'draft','2026-01-01 00:00:00','2026-01-01 00:00:00')", (str(root),))
    conn.execute("insert into plan_items values (1,1,'Outcome brief','# Brief','markdown',?,null)", (str(root / "1-outcome-brief.md"),))
    conn.execute("insert into plan_items values (2,1,'Stencil','screen','wire',null,null)")
    conn.execute("insert into plan_item_revisions values (1,1,1,'# Draft','2026-01-01 00:00:00')")
    conn.execute("insert into plan_item_revisions values (2,1,2,'# Brief','2026-01-02 00:00:00')")
    conn.commit()
    conn.close()
    return db, root


def test_migration_dry_run_writes_nothing(tmp_path):
    db, root = _legacy_db(tmp_path)
    report = file_migration.export_items(db, dry_run=True)
    assert report["passed"] and report["items_exported"] == 2 and report["revisions_written"] == 2
    assert list(root.iterdir()) == []
    renamed = file_migration.rename_folders(db, dry_run=True)
    assert renamed["renamed"] == [str(root)] and root.is_dir()


def test_migration_exports_verifies_and_renames(tmp_path):
    db, root = _legacy_db(tmp_path)
    report = file_migration.export_items(db)
    assert report["passed"] and report["items_matched"] == 2 and report["revisions_matched"] == 2
    assert (root / "plan.json").is_file()
    assert (root / "2-stencil.wire").read_text() == "screen"
    assert len(list((root / "history" / "1").iterdir())) == 2
    file_migration.set_index_paths(db, report["targets"])
    (tmp_path / "client" / ".planning").mkdir()
    (tmp_path / "client" / ".planning" / "shot.png").write_bytes(b"legacy")
    renamed = file_migration.rename_folders(db)
    assert renamed["passed"] and renamed["merged"] == [str(root)]
    new_root = tmp_path / "client" / ".planning"
    assert not root.exists() and (new_root / "1-outcome-brief.md").read_text() == "# Brief"
    assert (new_root / "shot.png").read_bytes() == b"legacy"
    conn = sqlite3.connect(db)
    assert conn.execute("select root_path from plan_workspaces").fetchone()[0] == str(new_root)
    paths = [r[0] for r in conn.execute("select file_path from plan_items order by id")]
    conn.close()
    assert all("/.planning/" in p for p in paths)
    cleared = file_migration.clear_db_content(db, dry_run=True)
    assert cleared["cleared"] == 2 and not cleared["kept_mismatch"]
