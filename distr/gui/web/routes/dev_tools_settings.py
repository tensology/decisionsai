"""Settings for Development-agent tools (files, browser, calendar provider, iCloud).

GET returns masked values only (the iCloud app password is never returned).
All routes require the internal token (POSTs are also gated by the middleware).
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

router = APIRouter(prefix="/api/dev-tools", tags=["dev-tools"])
_NO_STORE = {"Cache-Control": "no-store"}
_PROVIDERS = {"auto", "google", "icloud", "eventkit"}


def _require_token(request: Request) -> None:
    from distr.gui.web.security import require_internal_token_request
    require_internal_token_request(request)


def _view(s: dict) -> dict:
    apple_id = str(s.get("icloud_apple_id") or "")
    masked_id = (apple_id[:2] + "***" + apple_id[apple_id.find("@"):]) if "@" in apple_id else ("***" if apple_id else "")
    routine_projects = s.get("dev_routine_auto_approve_projects") or []
    if isinstance(routine_projects, str):
        try:
            import json as _json

            routine_projects = _json.loads(routine_projects)
        except Exception:
            routine_projects = []
    routine_ids = []
    for value in routine_projects if isinstance(routine_projects, (list, tuple, set)) else []:
        try:
            number = int(value)
        except (TypeError, ValueError):
            continue
        if number > 0 and number not in routine_ids:
            routine_ids.append(number)
    return {
        "dev_files_enabled": s.get("dev_files_enabled") is not False,
        "dev_browser_enabled": bool(s.get("dev_browser_enabled")),
        "dev_routine_auto_approve_projects": routine_ids,
        "dev_calendar_provider": s.get("dev_calendar_provider") or "auto",
        "icloud_apple_id_masked": masked_id,
        "icloud_apple_id_set": bool(apple_id),
        "icloud_app_password_set": bool(str(s.get("icloud_app_password") or "").strip()),
        "icloud_calendar_name": s.get("icloud_calendar_name") or "",
        "browser_profile": "~/.decisions/chrome-profile",
        # Global Development pref: play / terminal start opens the project's terminals view.
        # Default ON when never saved; only an explicit saved False turns it off.
        "dev_play_opens_terminals": s.get("dev_play_opens_terminals") is True,
        "dev_play_opens_terminals_set": "dev_play_opens_terminals" in s,
        "work_contract_v2_enabled": s.get("work_contract_v2_enabled") is not False,
        "turn_arbiter_enabled": s.get("turn_arbiter_enabled") is not False,
        "work_readiness_gate_enabled": s.get("work_readiness_gate_enabled") is not False,
        "trust_kernel_mode": str(s.get("trust_kernel_mode") or "off").strip().lower()
            if str(s.get("trust_kernel_mode") or "off").strip().lower() in {"off", "shadow", "enforce"} else "off",
        "trust_verifier_enabled": s.get("trust_verifier_enabled") is not False,
        "trust_sandbox_backend": str(s.get("trust_sandbox_backend") or "auto").strip().lower()
            if str(s.get("trust_sandbox_backend") or "auto").strip().lower() in {"auto", "worktree", "container"} else "auto",
        "outcome_routing_enabled": s.get("outcome_routing_enabled") is not False,
        "work_auto_repair_enabled": s.get("work_auto_repair_enabled") is not False,
        "work_auto_repair_max_attempts": max(0, min(5, int(s.get("work_auto_repair_max_attempts") if s.get("work_auto_repair_max_attempts") is not None else 2))),
        "recon_scout_enabled": s.get("recon_scout_enabled") is not False,
        "adversarial_review_enabled": s.get("adversarial_review_enabled") is not False,
        "speculative_candidates_enabled": bool(s.get("speculative_candidates_enabled")),
        "speculative_candidate_count": max(1, min(3, int(s.get("speculative_candidate_count") or 2))),
        "speculative_cost_cap_usd": max(0.0, float(s.get("speculative_cost_cap_usd") if s.get("speculative_cost_cap_usd") is not None else 2.0)),
    }


@router.get("/settings")
async def get_settings(request: Request):
    _require_token(request)
    from distr.core.settings import load_settings_from_db
    return JSONResponse(_view(load_settings_from_db() or {}), headers=_NO_STORE)


@router.post("/settings")
async def post_settings(request: Request):
    _require_token(request)
    body = await request.json()
    from distr.core.settings import load_settings_from_db, save_settings_to_db
    s = load_settings_from_db() or {}
    for key in (
        "dev_files_enabled", "dev_browser_enabled", "dev_play_opens_terminals",
        "work_contract_v2_enabled", "turn_arbiter_enabled", "work_readiness_gate_enabled",
        "recon_scout_enabled", "adversarial_review_enabled", "speculative_candidates_enabled",
    ):
        if key in body:
            s[key] = bool(body[key])
    if "trust_kernel_mode" in body:
        mode = str(body.get("trust_kernel_mode") or "off").strip().lower()
        s["trust_kernel_mode"] = mode if mode in {"off", "shadow", "enforce"} else "off"
    if "trust_verifier_enabled" in body:
        s["trust_verifier_enabled"] = bool(body["trust_verifier_enabled"])
    if "trust_sandbox_backend" in body:
        sandbox = str(body.get("trust_sandbox_backend") or "auto").strip().lower()
        s["trust_sandbox_backend"] = sandbox if sandbox in {"auto", "worktree", "container"} else "auto"
    if "outcome_routing_enabled" in body:
        s["outcome_routing_enabled"] = bool(body["outcome_routing_enabled"])
    if "work_auto_repair_enabled" in body:
        s["work_auto_repair_enabled"] = bool(body["work_auto_repair_enabled"])
    if "work_auto_repair_max_attempts" in body:
        try:
            s["work_auto_repair_max_attempts"] = max(0, min(5, int(body["work_auto_repair_max_attempts"])))
        except (TypeError, ValueError):
            pass
    if "speculative_candidate_count" in body:
        try:
            s["speculative_candidate_count"] = max(1, min(3, int(body["speculative_candidate_count"])))
        except (TypeError, ValueError):
            pass
    if "speculative_cost_cap_usd" in body:
        try:
            s["speculative_cost_cap_usd"] = max(0.0, float(body["speculative_cost_cap_usd"]))
        except (TypeError, ValueError):
            pass
    if "dev_routine_auto_approve_projects" in body:
        raw = body.get("dev_routine_auto_approve_projects")
        routine_ids = []
        for value in raw if isinstance(raw, (list, tuple, set)) else []:
            try:
                number = int(value)
            except (TypeError, ValueError):
                continue
            if number > 0 and number not in routine_ids:
                routine_ids.append(number)
        s["dev_routine_auto_approve_projects"] = routine_ids
    if "dev_calendar_provider" in body and str(body["dev_calendar_provider"]) in _PROVIDERS:
        s["dev_calendar_provider"] = str(body["dev_calendar_provider"])
    if "icloud_calendar_name" in body:
        s["icloud_calendar_name"] = str(body["icloud_calendar_name"] or "")[:200]
    if str(body.get("icloud_apple_id") or "").strip():
        s["icloud_apple_id"] = str(body["icloud_apple_id"]).strip()[:320]
    if str(body.get("icloud_app_password") or "").strip():  # blank = keep existing
        s["icloud_app_password"] = str(body["icloud_app_password"]).strip()[:128]
    if body.get("icloud_clear"):
        s["icloud_apple_id"] = ""
        s["icloud_app_password"] = ""
    save_settings_to_db(s)
    return JSONResponse({"success": True, **_view(load_settings_from_db() or {})}, headers=_NO_STORE)


@router.post("/icloud/test")
async def test_icloud(request: Request):
    _require_token(request)
    import asyncio
    from distr.core.settings import load_settings_from_db
    from distr.core.workflow.dev_calendar_tools import NotConnected, resolve_provider

    def _check():
        try:
            cal = resolve_provider("icloud", load_settings_from_db() or {})
            return cal.health()
        except NotConnected as exc:
            return False, str(exc)
    ok, why = await asyncio.to_thread(_check)
    return JSONResponse({"ok": ok, "message": "Connected" if ok else why}, headers=_NO_STORE)


@router.post("/browser/signin")
async def browser_signin(request: Request):
    """Open the dedicated Decisions Chrome profile visibly so the user can sign in once."""
    _require_token(request)
    repo = Path(__file__).resolve().parents[4]
    subprocess.Popen([sys.executable, "-m", "distr.core.workflow.dev_browser_tools", "signin"],
                     cwd=str(repo), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)
    return JSONResponse({"ok": True, "message": "Chrome (Decisions profile) is opening. Sign in, then close the window."},
                        headers=_NO_STORE)
