"""Exercise the guard on synthetic protected paths, never on live storage."""
import io
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest


@pytest.fixture
def protected(tmp_path, live_storage_guard):
    database = tmp_path / "protected" / "settings.db"
    database.parent.mkdir()
    database.write_bytes(b"unchanged")
    home_data = tmp_path / "home" / ".decisions"
    home_data.mkdir(parents=True)
    guard = type(live_storage_guard)(database, home_data)
    sys.addaudithook(guard)
    try:
        yield guard, database, home_data
    finally:
        guard.enabled = False


@pytest.mark.parametrize("operation", [
    lambda p: open(p, "rb"),
    lambda p: io.open(p, "wb"),
    lambda p: os.open(p, os.O_RDONLY),
    lambda p: p.read_bytes(),
    lambda p: sqlite3.connect(p),
    lambda p: sqlite3.connect(p.as_uri() + "?mode=ro", uri=True),
    lambda p: p.unlink(),
])
def test_guard_blocks_database_access(protected, operation):
    guard, database, _ = protected
    with pytest.raises(pytest.fail.Exception, match="live Decisions storage access"):
        operation(database)
    assert len(guard.violations) == 1


@pytest.mark.parametrize("suffix", ["", "-wal", "-shm", "-journal"])
def test_guard_blocks_database_symlinks(protected, tmp_path, suffix):
    _, database, _ = protected
    alias = tmp_path / "alias"
    alias.symlink_to(database.parent, target_is_directory=True)
    with pytest.raises(pytest.fail.Exception):
        (alias / (database.name + suffix)).open("wb")


def test_guard_blocks_home_data_and_directory_symlinks(protected, tmp_path):
    _, _, home_data = protected
    alias = tmp_path / "home-alias"
    alias.symlink_to(home_data, target_is_directory=True)
    for path in (home_data, alias):
        with pytest.raises(pytest.fail.Exception):
            list(path.iterdir())
        with pytest.raises(pytest.fail.Exception):
            (path / "cache").mkdir()
        with pytest.raises(pytest.fail.Exception):
            (path / "projects.json").write_text("{}")


def test_guard_allows_disposable_storage(protected, tmp_path):
    safe = tmp_path / "disposable.db"
    connection = sqlite3.connect(safe)
    try:
        connection.execute("CREATE TABLE projects (name TEXT)")
        connection.execute("INSERT INTO projects VALUES ('fixture')")
        assert connection.execute("SELECT name FROM projects").fetchone() == ("fixture",)
    finally:
        connection.close()
    (tmp_path / ".decisions").mkdir()


@pytest.mark.parametrize("parameterized", [False, True])
def test_guard_blocks_sqlite_attach(protected, parameterized):
    guard, database, _ = protected
    connection = sqlite3.connect(":memory:")
    connection.set_authorizer(guard.authorize_sqlite)
    try:
        with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
            if parameterized:
                connection.execute("ATTACH DATABASE ? AS live", (str(database),))
            else:
                connection.execute(f"ATTACH DATABASE '{database}' AS live")
        assert len(guard.violations) == 1
    finally:
        connection.close()


def test_guard_allows_literal_disposable_attach(protected, tmp_path):
    guard, _, _ = protected
    connection = sqlite3.connect(":memory:")
    connection.set_authorizer(guard.authorize_sqlite)
    try:
        connection.execute(f"ATTACH DATABASE '{tmp_path / 'safe.db'}' AS disposable")
        assert not guard.violations
    finally:
        connection.close()


@pytest.mark.parametrize("selection", ["home", "database", "argument"])
def test_guard_rejects_live_subprocess_storage_selection(protected, selection):
    guard, database, home_data = protected
    env = {}
    arguments = ["python", "test.py"]
    if selection == "home":
        env["HOME"] = str(home_data.parent)
    elif selection == "database":
        env["DECISIONS_DB_DIR"] = str(database.parent)
    else:
        arguments.append(str(database))
    with pytest.raises(pytest.fail.Exception):
        guard("subprocess.Popen", ("python", arguments, None, env))


def test_default_storage_is_temporary(live_storage_guard):
    for name in ("HOME", "DECISIONS_DB_DIR", "DECISIONS_DATA_DIR", "DECISIONS_MODELS_DIR"):
        path = Path(os.environ[name]).resolve()
        live_storage_guard.check(path)
        assert any(prefix in str(path) for prefix in ("decisions-tests-", "decisions-storage"))
    assert live_storage_guard.home_data == "/Users/paul/.decisions"


@pytest.mark.parametrize("module", ["distr.core.paths", "distr.core.db"])
def test_pytest_exits_before_collection_when_storage_was_preloaded(module, tmp_path):
    probe = tmp_path / "test_probe.py"
    marker = tmp_path / "collected"
    probe.write_text(f"from pathlib import Path\nPath({str(marker)!r}).touch()\n", encoding="utf-8")
    root = Path(__file__).resolve().parents[1]
    command = (
        "import sys, types, pytest; "
        "sys.modules[sys.argv[1]] = types.ModuleType(sys.argv[1]); "
        "raise SystemExit(pytest.main(sys.argv[2:]))"
    )
    result = subprocess.run(
        [sys.executable, "-c", command, module, "-q", "--collect-only",
         "-c", str(root / "pytest.ini"), "--confcutdir", str(root / "tests"),
         str(Path(__file__).resolve()), str(probe)],
        cwd=root, capture_output=True, text=True, timeout=25,
    )
    assert result.returncode == 4, result.stdout + result.stderr
    assert "storage was imported before test isolation" in result.stderr
    assert module in result.stderr
    assert not marker.exists()


def test_shared_session_factory_is_isolated(isolated_decisions_storage):
    from distr.core.db import get_session, engine
    from distr.core.db.projects import Project

    assert Path(engine.url.database).parent == isolated_decisions_storage
    assert Path.home() == isolated_decisions_storage / "home"
    with get_session() as session:
        project = Project(name="Storage isolation regression", folder_location=str(isolated_decisions_storage))
        session.add(project)
        session.flush()
        project_id = project.id
    with get_session() as session:
        assert session.get(Project, project_id).name == "Storage isolation regression"
