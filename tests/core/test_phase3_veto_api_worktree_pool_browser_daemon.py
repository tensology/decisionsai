"""Tests for Veto HTTP API controls and Phase 3 (WorktreePool + Multi-Context Browser Daemon)."""

from __future__ import annotations

from pathlib import Path
import subprocess
from unittest.mock import Mock

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from distr.core.workflow import dev_browser_daemon, reply_veto
from distr.core.workflow.development_worktree import (
    WorktreePool,
    resolve_development_worktree,
)
from distr.gui.web.routes import dev_approvals as approval_routes


CLICK_HEADERS = {
    "origin": "http://testserver",
    "sec-fetch-site": "same-origin",
    "sec-fetch-mode": "cors",
    "X-Decisions-User-Action": "click",
}


@pytest.fixture(autouse=True)
def _clean_vetos():
    reply_veto.clear_reply_vetos_for_tests()
    yield
    reply_veto.clear_reply_vetos_for_tests()


@pytest.fixture()
def veto_client(monkeypatch):
    monkeypatch.setattr("distr.gui.web.security.require_internal_token_request", lambda _req: None)
    monkeypatch.setattr("distr.gui.web.security.is_allowed_local_origin", lambda _origin: True)
    app = FastAPI()
    app.include_router(approval_routes.router)
    return TestClient(app)


# ---------------------------------------------------------------------------
# Veto Countdown HTTP API
# ---------------------------------------------------------------------------


def test_reply_veto_api_list_cancel_and_send_now(veto_client):
    deliver_a = Mock(return_value={"delivered": True, "channel": "whatsapp"})
    deliver_b = Mock(return_value={"delivered": True, "channel": "email"})
    veto_a = reply_veto.schedule_reply_veto(
        ticket_id=10,
        channel="whatsapp",
        target="12025550142",
        body="Fix is live.",
        reason="it claims work is live",
        deliver_fn=deliver_a,
        veto_seconds=15,
        start_timer=False,
    )
    veto_b = reply_veto.schedule_reply_veto(
        ticket_id=11,
        channel="email",
        target="client@example.com",
        body="All sorted.",
        reason="it is a long reply",
        deliver_fn=deliver_b,
        veto_seconds=15,
        start_timer=False,
    )

    listed = veto_client.get("/api/dev-approvals/reply-vetos")
    assert listed.status_code == 200
    ids = {v["veto_id"] for v in listed.json()["vetos"]}
    assert ids == {veto_a["veto_id"], veto_b["veto_id"]}

    # Without user-click headers, operator actions are forbidden
    forbidden = veto_client.post(f"/api/dev-approvals/reply-vetos/{veto_a['veto_id']}/cancel")
    assert forbidden.status_code == 403

    # Cancel veto_a with click headers
    cancelled = veto_client.post(
        f"/api/dev-approvals/reply-vetos/{veto_a['veto_id']}/cancel",
        headers=CLICK_HEADERS,
        json={"reason": "Want to tweak wording"},
    )
    assert cancelled.status_code == 200
    assert cancelled.json()["cancelled"] is True
    deliver_a.assert_not_called()

    # Flush veto_b immediately
    flushed = veto_client.post(
        f"/api/dev-approvals/reply-vetos/{veto_b['veto_id']}/send-now",
        headers=CLICK_HEADERS,
    )
    assert flushed.status_code == 200
    assert flushed.json()["delivered"] is True
    deliver_b.assert_called_once()

    # Unknown veto returns 404
    missing = veto_client.post("/api/dev-approvals/reply-vetos/veto-missing/cancel", headers=CLICK_HEADERS)
    assert missing.status_code == 404


# ---------------------------------------------------------------------------
# Phase 3A: Hot-Pooled Worktrees
# ---------------------------------------------------------------------------


def _init_git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
    (path / "app.py").write_text("print('v1')\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=path, check=True)
    return path


def test_worktree_pool_warm_acquire_reset_and_parallel_isolation(tmp_path):
    repo = _init_git_repo(tmp_path / "repo")
    pool = WorktreePool(pool_root=tmp_path / "pool")
    try:
        created = pool.warm(repo, count=2)
        assert len(created) == 2
        assert pool.stats(repo) == {"total": 2, "in_use": 0, "idle": 2}

        lease1 = pool.acquire(repo, thread_id=101)
        lease2 = pool.acquire(repo, thread_id=102)
        assert lease1.warm_hit is True
        assert lease2.warm_hit is True
        assert lease1.path != lease2.path
        assert resolve_development_worktree(str(repo), lease1.binding()) == lease1.path
        assert pool.stats(repo) == {"total": 2, "in_use": 2, "idle": 0}

        # Dirty lease1 with tracked edit + untracked file, then release
        (Path(lease1.path) / "app.py").write_text("print('dirty')\n", encoding="utf-8")
        (Path(lease1.path) / "scratch.tmp").write_text("temp", encoding="utf-8")
        assert pool.release(lease1.slot_id) is True

        # Re-acquire gets the clean reset warm slot
        lease3 = pool.acquire(repo, thread_id=103)
        assert lease3.warm_hit is True
        assert lease3.slot_id == lease1.slot_id
        assert (Path(lease3.path) / "app.py").read_text(encoding="utf-8") == "print('v1')\n"
        assert not (Path(lease3.path) / "scratch.tmp").exists()
    finally:
        removed = pool.cleanup(repo)
        assert removed == 2
        assert pool.stats(repo) == {"total": 0, "in_use": 0, "idle": 0}


# ---------------------------------------------------------------------------
# Phase 3B: Multi-Context Host-Side Browser Daemon
# ---------------------------------------------------------------------------


class _FakePage:
    def __init__(self, initial_url: str = "about:blank"):
        self.url = initial_url
        self._closed = False
        self._handlers: dict[str, list] = {}
        self.viewport = {"width": 1280, "height": 860}

    def on(self, event: str, handler) -> None:
        self._handlers.setdefault(event, []).append(handler)

    def emit(self, event: str, payload) -> None:
        for fn in self._handlers.get(event, []):
            fn(payload)

    def is_closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        self._closed = True

    def title(self) -> str:
        return f"Title({self.url})"

    def goto(self, url: str, **_kwargs):
        self.url = url
        return type("Resp", (), {"status": 200})()

    def set_viewport_size(self, size: dict[str, int]) -> None:
        self.viewport = dict(size)


class _FakeBrowserContext:
    def __init__(self):
        self.pages = [_FakePage("about:blank")]

    def new_page(self) -> _FakePage:
        p = _FakePage("about:blank")
        self.pages.append(p)
        return p


def test_browser_session_manager_isolates_contexts_and_captures_errors():
    ctx = _FakeBrowserContext()
    mgr = dev_browser_daemon.BrowserSessionManager(ctx)

    r1 = mgr.handle_request({"cmd": "open", "url": "http://127.0.0.1:3000/a", "context_id": "thread-1"})
    r2 = mgr.handle_request({"cmd": "open", "url": "http://127.0.0.1:3000/b", "context_id": "thread-2"})
    assert r1["ok"] is True and r1["context_id"] == "thread-1"
    assert r2["ok"] is True and r2["context_id"] == "thread-2"

    # Trigger console error + 500 response only on thread-1
    _, page1 = mgr.get_page("thread-1")
    page1.emit("console", type("Msg", (), {"type": "error", "text": "Uncaught TypeError: boom"})())
    page1.emit("pageerror", RuntimeError("ReferenceError: x is not defined"))
    page1.emit("response", type("Resp", (), {"status": 500, "url": "http://127.0.0.1:3000/api/checkout"})())

    d1 = mgr.handle_request({"cmd": "diagnostics", "context_id": "thread-1"})
    d2 = mgr.handle_request({"cmd": "diagnostics", "context_id": "thread-2"})
    assert d1["clean"] is False
    assert len(d1["console_errors"]) == 1
    assert len(d1["page_errors"]) == 1
    assert d1["failed_requests"][0]["status"] == 500
    assert d2["clean"] is True

    # Viewport presets & clear diagnostics
    vp = mgr.handle_request({"cmd": "viewport", "preset": "mobile", "context_id": "thread-1"})
    assert vp["viewport"] == {"width": 390, "height": 844}
    mgr.handle_request({"cmd": "clear_diagnostics", "context_id": "thread-1"})
    assert mgr.handle_request({"cmd": "diagnostics", "context_id": "thread-1"})["clean"] is True

    # Closing thread-1 leaves thread-2 active
    listed_before = mgr.handle_request({"cmd": "list_contexts"})["contexts"]
    assert {c["context_id"] for c in listed_before} == {"thread-1", "thread-2"}
    assert mgr.handle_request({"cmd": "close_context", "context_id": "thread-1"})["closed"] is True
    listed_after = mgr.handle_request({"cmd": "list_contexts"})["contexts"]
    assert [c["context_id"] for c in listed_after] == ["thread-2"]
