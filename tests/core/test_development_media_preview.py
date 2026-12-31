"""Media preview endpoint containment, symlink, active-document, and Range tests."""
import contextlib
from pathlib import Path

from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from distr.core.db import Base
from distr.core.db.projects import Project
from distr.gui.web.routes.development import threads as thread_routes


@contextlib.contextmanager
def _session(factory):
    db = factory()
    try:
        yield db
    finally:
        db.close()


def _make_client(tmp_path: Path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'media_test.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    project_dir = tmp_path / "workspace"
    project_dir.mkdir()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()

    with factory() as db:
        project = Project(name="MediaTest", folder_location=str(project_dir))
        db.add(project)
        db.commit()
        project_id = int(project.id)

    import distr.core.db as db_mod
    monkeypatch.setattr(db_mod, "get_session", lambda: _session(factory))

    app = FastAPI()
    router = APIRouter(prefix="/api")
    thread_routes.register_routes(router, templates=None)
    app.include_router(router)
    return TestClient(app), project_id, project_dir, outside_dir


def test_media_preview_containment_symlinks_svg_sandbox_and_range(tmp_path, monkeypatch):
    client, project_id, project_dir, outside_dir = _make_client(tmp_path, monkeypatch)

    # 1. Valid PNG image inside workspace
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    (project_dir / "shot.png").write_bytes(png_bytes)
    resp = client.get(f"/api/projects/{project_id}/files/media", params={"path": "shot.png"})
    assert resp.status_code == 200
    assert resp.headers.get("x-content-type-options") == "nosniff"
    assert resp.headers.get("content-type", "").startswith("image/png")
    assert resp.content == png_bytes

    # 2. HTTP Range request for video/audio scrubbing (proves installed Starlette FileResponse behavior)
    mp4_bytes = b"0123456789abcdefghijklmnopqrstuvwxyz"
    (project_dir / "clip.mp4").write_bytes(mp4_bytes)
    ranged = client.get(
        f"/api/projects/{project_id}/files/media",
        params={"path": "clip.mp4"},
        headers={"Range": "bytes=4-13"},
    )
    assert ranged.status_code == 206
    assert ranged.headers.get("accept-ranges") == "bytes"
    assert ranged.headers.get("content-range") == f"bytes 4-13/{len(mp4_bytes)}"
    assert ranged.content == mp4_bytes[4:14]

    # 3. SVG active-document hardening (sandboxed CSP + nosniff)
    (project_dir / "diagram.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>")
    svg_resp = client.get(f"/api/projects/{project_id}/files/media", params={"path": "diagram.svg"})
    assert svg_resp.status_code == 200
    assert svg_resp.headers.get("x-content-type-options") == "nosniff"
    assert "sandbox" in (svg_resp.headers.get("content-security-policy") or "")

    # 4. Path traversal rejected
    secret = outside_dir / "secret.png"
    secret.write_bytes(png_bytes)
    traversal = client.get(f"/api/projects/{project_id}/files/media", params={"path": "../outside/secret.png"})
    assert traversal.status_code == 400

    # 5. Symlink escape rejected
    escape_link = project_dir / "escape.png"
    escape_link.symlink_to(secret)
    symlink_resp = client.get(f"/api/projects/{project_id}/files/media", params={"path": "escape.png"})
    assert symlink_resp.status_code == 400

    # 6. Unsupported file type rejected
    (project_dir / "notes.py").write_text("print('hi')")
    bad_ext = client.get(f"/api/projects/{project_id}/files/media", params={"path": "notes.py"})
    assert bad_ext.status_code == 400

    # 7. Missing file returns 404
    missing = client.get(f"/api/projects/{project_id}/files/media", params={"path": "missing.mp4"})
    assert missing.status_code == 404
