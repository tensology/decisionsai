"""Multi-context host-side Chrome daemon for Development threads.

Started on demand by dev_browser_tools; holds an exclusive lockfile, serves
newline-delimited JSON over a private Unix socket, and exits after IDLE_S
seconds without requests. Uses ONLY the dedicated Decisions profile folder
(~/.decisions/chrome-profile), never the user's main Chrome profile.

Supports isolated per-thread pages keyed by ``context_id`` (defaulting to
``"default"`` for legacy callers) and automatically captures console errors,
uncaught page errors, and HTTP 4xx/5xx responses for Proof-Carrying Verification.
"""

from __future__ import annotations

import fcntl
import json
import os
import socket
import sys
from pathlib import Path
from typing import Any

IDLE_S = int(os.environ.get("DECISIONS_BROWSER_IDLE_S", "120"))
MAX_TEXT = 20000
MAX_DIAGNOSTICS = 100
VIEWPORT_PRESETS: dict[str, dict[str, int]] = {
    "desktop": {"width": 1440, "height": 900},
    "mobile": {"width": 390, "height": 844},
}


def state_dir() -> Path:
    d = Path(os.path.expanduser("~")) / ".decisions"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    return d


def profile_dir() -> Path:
    p = (state_dir() / "chrome-profile").resolve()
    main = (Path(os.path.expanduser("~")) / "Library" / "Application Support" / "Google" / "Chrome").resolve()
    if p == main or main in p.parents:
        raise RuntimeError("refusing to use the main Chrome profile")
    p.mkdir(parents=True, exist_ok=True, mode=0o700)
    return p


def sock_path() -> Path:
    return state_dir() / "browser.sock"


def lock_path() -> Path:
    return state_dir() / "browser.lock"


def _describe(page, selector: str) -> dict[str, Any]:
    loc = page.locator(selector).first
    return loc.evaluate("""(el) => {
        const form = el.closest('form');
        const type = (el.getAttribute('type') || '').toLowerCase();
        const tag = el.tagName.toLowerCase();
        const ac = (el.getAttribute('autocomplete') || '').toLowerCase();
        return {
          tag, type, text: (el.innerText || el.value || el.getAttribute('aria-label') || '').slice(0, 200),
          in_form: !!form,
          is_submit: type === 'submit' || (tag === 'button' && !!form && (type === '' || type === 'submit')),
          is_password: type === 'password' || ac.includes('password') || ac.includes('one-time-code'),
        };
    }""")


def _handle(page, req: dict[str, Any]) -> dict[str, Any]:
    cmd = req.get("cmd")
    if cmd in ("open", "navigate"):
        resp = page.goto(req["url"], wait_until="domcontentloaded", timeout=30000)
        return {"ok": True, "url": page.url, "title": page.title(), "status": resp.status if resp else None}
    if cmd == "describe":
        return {"ok": True, "element": _describe(page, req["selector"])}
    if cmd == "click":
        page.locator(req["selector"]).first.click(timeout=15000)
        page.wait_for_load_state("domcontentloaded", timeout=15000)
        return {"ok": True, "url": page.url, "title": page.title()}
    if cmd == "type":
        info = _describe(page, req["selector"])
        if info.get("is_password"):
            return {"ok": False, "error": "refusing to type into a password / one-time-code field"}
        loc = page.locator(req["selector"]).first
        loc.fill(req.get("text") or "", timeout=15000)
        if req.get("submit"):
            loc.press("Enter")
            page.wait_for_load_state("domcontentloaded", timeout=15000)
        return {"ok": True, "url": page.url}
    if cmd == "extract":
        mode = req.get("mode") or "text"
        sel = req.get("selector") or "body"
        loc = page.locator(sel).first
        if mode == "links":
            links = page.eval_on_selector_all(f"{sel} a[href]", "els => els.slice(0, 200).map(a => ({text: (a.innerText||'').trim().slice(0,120), href: a.href}))")
            return {"ok": True, "url": page.url, "links": links}
        text = loc.inner_html() if mode == "html" else loc.inner_text()
        return {"ok": True, "url": page.url, "title": page.title(), "content": text[:MAX_TEXT], "truncated": len(text) > MAX_TEXT}
    if cmd == "screenshot":
        page.screenshot(path=req["path"], full_page=False)
        return {"ok": True, "path": req["path"]}
    if cmd == "ping":
        return {"ok": True, "url": page.url}
    return {"ok": False, "error": f"unknown cmd {cmd}"}


class BrowserSessionManager:
    """Manages isolated per-thread pages and automatic runtime diagnostics."""

    def __init__(self, browser_context: Any) -> None:
        self._ctx = browser_context
        self._pages: dict[str, Any] = {}
        self._diagnostics: dict[str, dict[str, list[Any]]] = {}

    def _new_diag(self) -> dict[str, list[Any]]:
        return {"console_errors": [], "page_errors": [], "failed_requests": []}

    def _attach_listeners(self, context_id: str, page: Any) -> None:
        diag = self._diagnostics.setdefault(context_id, self._new_diag())
        if not hasattr(page, "on"):
            return

        def _on_console(msg: Any) -> None:
            msg_type = msg.type() if callable(getattr(msg, "type", None)) else getattr(msg, "type", "")
            if str(msg_type).lower() == "error" and len(diag["console_errors"]) < MAX_DIAGNOSTICS:
                text = msg.text() if callable(getattr(msg, "text", None)) else getattr(msg, "text", str(msg))
                diag["console_errors"].append(str(text)[:400])

        def _on_pageerror(err: Any) -> None:
            if len(diag["page_errors"]) < MAX_DIAGNOSTICS:
                diag["page_errors"].append(str(err)[:400])

        def _on_response(resp: Any) -> None:
            status = getattr(resp, "status", 200)
            if isinstance(status, int) and status >= 400 and len(diag["failed_requests"]) < MAX_DIAGNOSTICS:
                diag["failed_requests"].append({
                    "status": status,
                    "url": str(getattr(resp, "url", ""))[:300],
                })

        page.on("console", _on_console)
        page.on("pageerror", _on_pageerror)
        page.on("response", _on_response)

    def get_page(self, context_id: str | None = None) -> tuple[str, Any]:
        cid = str(context_id or "default").strip() or "default"
        page = self._pages.get(cid)
        if page is not None and not (callable(getattr(page, "is_closed", None)) and page.is_closed()):
            return cid, page
        if cid == "default" and not self._pages and getattr(self._ctx, "pages", None):
            page = self._ctx.pages[0]
        else:
            page = self._ctx.new_page()
        self._pages[cid] = page
        self._diagnostics[cid] = self._new_diag()
        self._attach_listeners(cid, page)
        return cid, page

    def diagnostics(self, context_id: str | None = None) -> dict[str, Any]:
        cid = str(context_id or "default").strip() or "default"
        diag = self._diagnostics.get(cid) or self._new_diag()
        clean = not (diag["console_errors"] or diag["page_errors"] or diag["failed_requests"])
        return {
            "ok": True,
            "context_id": cid,
            "console_errors": list(diag["console_errors"]),
            "page_errors": list(diag["page_errors"]),
            "failed_requests": list(diag["failed_requests"]),
            "clean": clean,
        }

    def clear_diagnostics(self, context_id: str | None = None) -> dict[str, Any]:
        cid = str(context_id or "default").strip() or "default"
        self._diagnostics[cid] = self._new_diag()
        return {"ok": True, "context_id": cid, "cleared": True}

    def close_context(self, context_id: str | None = None) -> dict[str, Any]:
        cid = str(context_id or "default").strip() or "default"
        page = self._pages.pop(cid, None)
        self._diagnostics.pop(cid, None)
        if page is not None and not (callable(getattr(page, "is_closed", None)) and page.is_closed()):
            page.close()
        return {"ok": True, "context_id": cid, "closed": page is not None}

    def list_contexts(self) -> dict[str, Any]:
        contexts = []
        for cid, page in list(self._pages.items()):
            if callable(getattr(page, "is_closed", None)) and page.is_closed():
                self._pages.pop(cid, None)
                continue
            diag = self._diagnostics.get(cid) or self._new_diag()
            contexts.append({
                "context_id": cid,
                "url": getattr(page, "url", ""),
                "errors": len(diag["console_errors"]) + len(diag["page_errors"]) + len(diag["failed_requests"]),
            })
        return {"ok": True, "contexts": contexts}

    def handle_request(self, req: dict[str, Any]) -> dict[str, Any]:
        cmd = req.get("cmd")
        cid = req.get("context_id")
        if cmd == "diagnostics":
            return self.diagnostics(cid)
        if cmd == "clear_diagnostics":
            return self.clear_diagnostics(cid)
        if cmd == "close_context":
            return self.close_context(cid)
        if cmd == "list_contexts":
            return self.list_contexts()
        resolved_cid, page = self.get_page(cid)
        if cmd == "viewport":
            preset = str(req.get("preset") or "").strip().lower()
            size = VIEWPORT_PRESETS.get(preset) or {
                "width": int(req.get("width") or 1280),
                "height": int(req.get("height") or 860),
            }
            page.set_viewport_size(size)
            return {"ok": True, "context_id": resolved_cid, "viewport": size}
        out = _handle(page, req)
        if isinstance(out, dict):
            out = {**out, "context_id": resolved_cid}
        return out


def serve(headless: bool) -> int:
    lock = open(lock_path(), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("another Decisions browser is already running", file=sys.stderr)
        return 3
    lock.write(f"{os.getpid()} {'headless' if headless else 'headed'}\n")
    lock.flush()
    sp = sock_path()
    sp.unlink(missing_ok=True)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(sp))
    os.chmod(sp, 0o600)
    srv.listen(8)
    srv.settimeout(IDLE_S)
    from playwright.sync_api import sync_playwright
    try:
        with sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(
                str(profile_dir()), channel="chrome", headless=headless,
                args=["--disable-background-networking", "--no-first-run", "--no-default-browser-check"],
                viewport={"width": 1280, "height": 860})
            manager = BrowserSessionManager(ctx)
            while True:
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    break  # idle shutdown
                with conn:
                    conn.settimeout(60)
                    buf = b""
                    while not buf.endswith(b"\n"):
                        chunk = conn.recv(65536)
                        if not chunk:
                            break
                        buf += chunk
                    try:
                        req = json.loads(buf or b"{}")
                    except Exception:
                        req = {}
                    if req.get("cmd") == "close":
                        conn.sendall(b'{"ok": true, "closed": true}\n')
                        break
                    try:
                        out = manager.handle_request(req)
                    except Exception as exc:
                        out = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:300]}"}
                    conn.sendall((json.dumps(out, default=str) + "\n").encode())
            ctx.close()
    finally:
        srv.close()
        sp.unlink(missing_ok=True)
        lock.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(serve(headless="--headed" not in sys.argv))
