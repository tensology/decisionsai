"""Durable, revision-bound Send-to-Build handoff intent contract and worker-context sanitizer."""
from __future__ import annotations

import copy
import hashlib
import json
import re
from typing import Any

_SECRET_KEY_RE = re.compile(
    r"(?:password|passwd|secret|token|api[_-]?key|auth[_-]?header|authorization|cookie|private[_-]?key|credential)",
    re.IGNORECASE,
)
_REVIEW_ANSWER_KEY_RE = re.compile(
    r"(?:review[_-]?answer|expected[_-]?review|oracle[_-]?answer|grading[_-]?rubric|independent[_-]?review[_-]?answer)",
    re.IGNORECASE,
)
_SECRET_VALUE_RE = re.compile(
    r"(?:Bearer\s+[A-Za-z0-9._\-]{12,}|sk-[A-Za-z0-9]{16,}|ghp_[A-Za-z0-9]{20,}|eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,})",
)


def sanitize_worker_context(payload: Any) -> Any:
    """Recursively strip credentials, secret tokens, and independent review answers from worker context."""
    if isinstance(payload, dict):
        cleaned: dict[str, Any] = {}
        for k, v in payload.items():
            key_str = str(k)
            if _SECRET_KEY_RE.search(key_str) or _REVIEW_ANSWER_KEY_RE.search(key_str):
                continue
            cleaned[key_str] = sanitize_worker_context(v)
        return cleaned
    if isinstance(payload, list):
        return [sanitize_worker_context(item) for item in payload]
    if isinstance(payload, str):
        return _SECRET_VALUE_RE.sub("[REDACTED]", payload)
    return payload


def freeze_build_intent(
    *,
    screen_id: str,
    route: str,
    label: str,
    scene_revision: int,
    scene_digest: str,
    scene_path: str = "",
    layer_ids: list[str] | None = None,
    roles: list[str] | None = None,
    entry_links: list[dict[str, Any]] | None = None,
    exit_links: list[dict[str, Any]] | None = None,
    responsive_layouts: list[int] | None = None,
    components: list[str] | None = None,
    assets: list[str] | None = None,
    events: list[dict[str, Any]] | None = None,
    bindings: list[str] | None = None,
    validation: list[str] | None = None,
    requirements: list[str] | None = None,
    allowed_files: list[str] | None = None,
    acceptance_checks: list[str] | None = None,
    must_stay_unchanged: list[str] | None = None,
    has_pending_edits: bool = False,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Freeze a complete, sanitized, revision-bound build handoff contract."""
    if has_pending_edits:
        raise ValueError("Resolve pending edits before freezing build intent.")
    sid = str(screen_id or "").strip()
    if not sid:
        raise ValueError("screen_id is required to freeze build intent.")
    rev = int(scene_revision or 0)
    if rev < 1 or not str(scene_digest or "").strip():
        raise ValueError("A saved scene_revision (>=1) and scene_digest are required.")

    missing_decisions: list[str] = []
    clean_route = str(route or "").strip()
    if not clean_route:
        missing_decisions.append("Target route is missing.")
    clean_roles = [str(r).strip() for r in (roles or []) if str(r).strip()]
    if not clean_roles:
        missing_decisions.append("Authorised user roles are missing.")
    clean_checks = [str(c).strip() for c in (acceptance_checks or []) if str(c).strip()]
    if not clean_checks:
        missing_decisions.append("Acceptance checks are missing.")
    clean_allowed = [str(f).strip() for f in (allowed_files or []) if str(f).strip()]
    if not clean_allowed:
        missing_decisions.append("Allowed files scope is missing.")

    contract: dict[str, Any] = {
        "version": 1,
        "screen_id": sid,
        "route": clean_route,
        "label": str(label or sid).strip(),
        "scene_revision": rev,
        "scene_digest": str(scene_digest).strip(),
        "scene_path": str(scene_path or "").strip(),
        "layer_ids": list(layer_ids or []),
        "roles": clean_roles,
        "entry_links": copy.deepcopy(list(entry_links or [])),
        "exit_links": copy.deepcopy(list(exit_links or [])),
        "responsive_layouts": [int(w) for w in (responsive_layouts or [1280, 390])],
        "components": list(components or []),
        "assets": list(assets or []),
        "events": copy.deepcopy(list(events or [])),
        "bindings": list(bindings or []),
        "validation": list(validation or []),
        "requirements": list(requirements or []),
        "allowed_files": clean_allowed,
        "acceptance_checks": clean_checks,
        "must_stay_unchanged": list(must_stay_unchanged or []),
        "missing_decisions": missing_decisions,
    }
    if isinstance(extra, dict) and extra:
        contract["extra"] = copy.deepcopy(extra)

    sanitized = sanitize_worker_context(contract)
    canonical = json.dumps(sanitized, sort_keys=True, separators=(",", ":"))
    sanitized["intent_digest"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]
    return sanitized


def build_ticket_context_notes(workspace_id: int, page: dict[str, Any]) -> str:
    """Serialize sanitized durable revision reference for KanbanTicket.context_notes."""
    handoff: dict[str, Any] = {
        "version": 1,
        "workspace_id": int(workspace_id),
        "route": str(page.get("route") or "").strip(),
        "label": str(page.get("label") or "").strip(),
    }
    for key in ("screen_id", "scene_revision", "scene_digest", "scene_path", "frozen_intent"):
        if page.get(key) is not None and page.get(key) != "":
            handoff[key] = page[key]
    sanitized = sanitize_worker_context(handoff)
    return json.dumps({"plan_handoff": sanitized}, sort_keys=True)


def retrieve_linked_revision(
    project_root: str | Any,
    *,
    ticket_context_notes: str | dict[str, Any],
    thread_ref: dict[str, Any] | None = None,
    candidate_ref: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Retrieve and verify the full saved .pen revision bound to ticket, thread, and candidate."""
    from pathlib import Path
    from distr.core.planning import open_pencil_sync

    notes = json.loads(ticket_context_notes) if isinstance(ticket_context_notes, str) else dict(ticket_context_notes or {})
    handoff = notes.get("plan_handoff") if isinstance(notes, dict) else None
    if not isinstance(handoff, dict):
        raise ValueError("Ticket context_notes missing plan_handoff reference.")
    screen_id = str(handoff.get("screen_id") or "").strip()
    expected_rev = int(handoff.get("scene_revision") or 0)
    expected_digest = str(handoff.get("scene_digest") or "").strip()
    if not screen_id or expected_rev < 1 or not expected_digest:
        raise ValueError("Ticket handoff missing durable screen_id, scene_revision, or scene_digest.")

    for label, ref in (("thread", thread_ref), ("candidate", candidate_ref)):
        if ref is None:
            continue
        if int(ref.get("scene_revision") or 0) != expected_rev or str(ref.get("scene_digest") or "").strip() != expected_digest:
            raise ValueError(f"Changed base: {label} revision/digest does not match ticket handoff.")

    root = Path(str(project_root)).expanduser().resolve()
    scene_path = open_pencil_sync._scenes_dir(root) / f"{open_pencil_sync._validate_screen_id(screen_id)}.pen"
    scene = open_pencil_sync._read_pen_json(scene_path)
    if (open_pencil_sync._scene_revision(scene), open_pencil_sync.scene_digest(scene)) != (expected_rev, expected_digest):
        archived = scene_path.parent / "revisions" / screen_id / f"{expected_rev}.pen"
        if archived.is_file() and archived.resolve().is_relative_to(scene_path.parent.resolve()):
            scene = open_pencil_sync._read_pen_json(archived)
            scene_path = archived
    actual_rev = open_pencil_sync._scene_revision(scene)
    actual_digest = open_pencil_sync.scene_digest(scene)
    if actual_rev != expected_rev or actual_digest != expected_digest:
        raise ValueError(
            f"Changed base: saved scene is rev {actual_rev} ({actual_digest}), expected rev {expected_rev} ({expected_digest})."
        )
    raw_bytes = scene_path.read_bytes()
    return {
        "verified": True,
        "screen_id": screen_id,
        "scene_revision": actual_rev,
        "scene_digest": actual_digest,
        "scene_path": scene_path.relative_to(root).as_posix(),
        "scene": scene,
        "node_count": len(open_pencil_sync._iter_scene_nodes(scene)),
        "byte_size": len(raw_bytes),
    }


def validate_delivery_handoff(
    project_root: str | Any,
    *,
    ticket_context_notes: str | dict[str, Any],
    thread_ref: dict[str, Any] | None = None,
    candidate_ref: dict[str, Any] | None = None,
    access_granted: bool = True,
    required_assets: list[str] | None = None,
    link_targets: list[dict[str, str]] | None = None,
    known_routes: set[str] | None = None,
    budget_remaining: float | None = None,
) -> dict[str, Any]:
    """Validate delivery preconditions before execution: access, budget, base revision, assets, links."""
    from pathlib import Path

    if not access_granted:
        raise PermissionError("Access revoked for delivery handoff.")
    if budget_remaining is not None and float(budget_remaining) <= 0.0:
        raise ValueError("Delivery budget exhausted.")

    retrieved = retrieve_linked_revision(
        project_root,
        ticket_context_notes=ticket_context_notes,
        thread_ref=thread_ref,
        candidate_ref=candidate_ref,
    )

    root = Path(str(project_root)).expanduser().resolve()
    for asset in required_assets or []:
        rel = str(asset or "").strip().lstrip("/")
        if not rel:
            continue
        candidates = [
            root / rel,
            root / "frontend" / "public" / rel,
            root / "public" / rel,
            root / "static" / rel,
        ]
        if not any(p.is_file() for p in candidates):
            raise FileNotFoundError(f"Missing required asset: {asset}")

    seen_route_to_id: dict[str, str] = {}
    for link in link_targets or []:
        route = str(link.get("route") or "").strip()
        target_id = str(link.get("target_id") or "").strip()
        if known_routes is not None and route and route not in known_routes:
            raise ValueError(f"Conflicting link: target route {route!r} is not in known routes.")
        if route and target_id:
            prev = seen_route_to_id.get(route)
            if prev is not None and prev != target_id:
                raise ValueError(f"Conflicting link: route {route!r} maps to both {prev!r} and {target_id!r}.")
            seen_route_to_id[route] = target_id

    return retrieved


HANDOFF_STAGES = ("ticket_created", "executed", "reviewed", "approved")


def is_completed_build(record: dict[str, Any]) -> bool:
    """Ticket creation is never a completed build; requires executed + passed review + explicit approval."""
    return (
        isinstance(record, dict)
        and record.get("stage") == "approved"
        and bool(record.get("review_passed"))
        and bool(record.get("approved_by"))
    )


def advance_handoff_stage(
    record: dict[str, Any],
    target_stage: str,
    *,
    allowed_files: list[str] | None = None,
    evidence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Enforce strictly distinct ticket_created -> executed -> reviewed -> approved transitions on one thread."""
    if target_stage not in HANDOFF_STAGES:
        raise ValueError(f"Unknown handoff stage: {target_stage!r}")
    ev = dict(evidence or {})
    next_rec = copy.deepcopy(record) if isinstance(record, dict) else {"stage": None, "history": []}
    current = next_rec.get("stage")
    expected_prev = {
        "ticket_created": None,
        "executed": "ticket_created",
        "reviewed": "executed",
        "approved": "reviewed",
    }[target_stage]
    if current != expected_prev:
        raise ValueError(f"Cannot transition handoff from {current!r} to {target_stage!r} (expected {expected_prev!r}).")

    if target_stage == "executed":
        changed = [str(f) for f in (ev.get("code_changes") or [])]
        if allowed_files is not None:
            allowed_set = set(allowed_files)
            unauthorized = [f for f in changed if f not in allowed_set]
            if unauthorized:
                raise PermissionError(f"Modified files outside allowed scope: {', '.join(unauthorized)}")
        next_rec["code_changes"] = changed
        next_rec["thread_id"] = ev.get("thread_id") or next_rec.get("thread_id")
    elif target_stage == "reviewed":
        broken = list(ev.get("broken_controls") or [])
        failures = list(ev.get("failures") or [])
        compare_ok = bool(ev.get("compare_passed", False))
        passed = compare_ok and not broken and not failures
        next_rec["review_passed"] = passed
        next_rec["screenshots"] = list(ev.get("screenshots") or [])
        next_rec["broken_controls"] = broken
        next_rec["failures"] = failures
        next_rec["recovery_instructions"] = str(ev.get("recovery_instructions") or "").strip()
        if not passed and not next_rec["recovery_instructions"]:
            raise ValueError("Failed review must record recovery_instructions on the thread.")
    elif target_stage == "approved":
        if not next_rec.get("review_passed"):
            raise ValueError("Cannot approve handoff before independent review passes.")
        approver = str(ev.get("approved_by") or "").strip()
        if not approver:
            raise ValueError("Explicit approved_by identity is required for approval.")
        next_rec["approved_by"] = approver

    next_rec["stage"] = target_stage
    next_rec.setdefault("history", []).append({"stage": target_stage, "thread_id": next_rec.get("thread_id")})
    return next_rec




def freeze_design_page(workspace_id, page, *, base=None):
    """Resolve the authoritative workspace file before deduplication or ticket creation."""
    from .open_pencil_sync import workspace_scene_document
    from .measured_scene import render

    sid = str(page.get("screen_id") or "").strip()
    if not sid or type(page.get("scene_revision")) is not int or not page.get("scene_digest"):
        raise ValueError("Save a Pencil design before sending to Build.")
    saved = workspace_scene_document(workspace_id, sid)
    doc = saved["scene"]["document"]
    route = str(page.get("route") or "").strip()
    if (saved["revision"] != page["scene_revision"] or saved["digest"] != page["scene_digest"]
            or doc.get("screen_id", sid) != sid or doc.get("route", route) != route):
        raise ValueError("Changed base or wrong page. Reload the saved design.")
    result = {**page, "scene_path": saved["scene_path"]}
    result.pop("frozen_intent", None)
    from .visual_changes import describe, visual_changes
    changes = visual_changes(base, saved["scene"]) if base else []
    if base and not changes:
        raise ValueError("This revision contains no visual changes.")
    requirements = describe(changes) if changes else [f"Implement the full saved design for {route}."]
    extra = {"changes": changes, "base_revision": (base or {}).get("revision")}
    from .order_help import ROUTE as help_route, freeze_help
    if route.rstrip("/") == help_route:
        intent = freeze_help(saved, extra, requirements)
        result["frozen_intent"] = intent
        result["description"] = "\n".join([
            f"Design: {saved['scene_path']} revision {saved['revision']} digest {saved['digest']}.",
            *intent["requirements"], *intent["acceptance_checks"],
            "Allowed files: " + ", ".join(intent["allowed_files"]),
        ])
        return result
    if route.rstrip("/") != "/shop/orders":
        result["description"] = "\n".join(requirements) + "\n" + str(page.get("description", ""))
        result["frozen_intent"] = sanitize_worker_context(extra)
        return result
    if sid != "orders" or doc.get("renderer") != "measured-v1" or doc.get("route") != route:
        raise ValueError("Capture the Orders page before building.")
    variants = {(p["state"], p["viewport"]): p for p in doc["pages"]}
    placeholders, assets, actions = set(), set(), set()
    for state in ("populated", "loading", "empty", "failure", "denied"):
        for width in (1280, 390):
            variant = variants.get((state, width))
            guest = state == "denied"
            if (not variant or variant.get("role") != ("guest" if guest else "customer")
                    or variant.get("destination") != ("/login" if guest else route)):
                raise ValueError("Missing Orders state or wrong role.")
            frame = variant["frames"][0]
            render(frame)
            nodes = frame["children"]
            if not guest:
                fields = [n for n in nodes if n.get("binding") == "orders.search_query"]
                if len(fields) != 1 or not fields[0].get("placeholder"):
                    raise ValueError("Resolve the Orders search field.")
                placeholders.add(fields[0]["placeholder"])
            for node in nodes:
                if node.get("asset"):
                    assets.add(variant["id"] + "/" + node["asset"])
                if node.get("action"):
                    actions.add(node["action"])
    if len(placeholders) != 1:
        raise ValueError("Resolve conflicting Orders placeholders.")
    intent = freeze_build_intent(
        screen_id=sid, route=route, label=doc.get("name", sid), scene_revision=saved["revision"],
        scene_digest=saved["digest"], scene_path=saved["scene_path"], layer_ids=saved["layer_ids"],
        roles=["customer", "guest redirected to login"], responsive_layouts=sorted({v for _,v in variants}),
        entry_links=[{"from":"My Account","to":route}], exit_links=[{"to":a} for a in sorted(actions) if a.startswith("/")],
        components=sorted({c["layer"] for c in changes}), assets=sorted(assets),
        events=[{"action":a} for a in sorted(actions)],
        bindings=sorted({n["binding"] for p in variants.values() for n in p["frames"][0]["children"] if n.get("binding")}),
        validation=["Unauthenticated visitors must sign in"], requirements=requirements, extra=extra,
        allowed_files=["frontend/src/pages/shop/orders_list.jsx"],
        acceptance_checks=["Match the selected design on desktop and phone", "Search, open, return, empty results and PDF download still work"],
        must_stay_unchanged=["Unselected layers", "Global product search", "navigation", "other files"])
    result["frozen_intent"] = intent
    result["description"] = "\n".join([
        f"Design: {saved['scene_path']} revision {saved['revision']} digest {saved['digest']}.",
        "Implement only the selected visual changes. Preserve unrelated layers, navigation and global search.",
        *intent["requirements"], *intent["acceptance_checks"],
    ])
    return result


def design_base(workspace_id, screen_id, digest=None):
    """Use the last linked design, retaining edits across intermediate saves."""
    from .open_pencil_sync import (_workspace_project_root, _scenes_dir, _load_history,
                                    _validate_screen_id, scene_digest)
    root, _ = _workspace_project_root(workspace_id)
    history = _load_history(_scenes_dir(root), _validate_screen_id(screen_id))["undo"]
    if not digest:
        return history[-1] if history else None
    for scene in reversed(history):
        if scene_digest(scene) == digest:
            return scene
    raise ValueError("Previous build revision unavailable. Reconcile design history before sending.")


def link_design_thread(ticket_id, thread_id):
    """Keep the same immutable design identity on the ticket and Development thread."""
    from distr.core.db import Chat, get_session
    from distr.core.db.kanban import KanbanTicket

    with get_session() as db:
        ticket = db.get(KanbanTicket, ticket_id)
        chat = db.get(Chat, thread_id)
        if not ticket or not chat or chat.project_id != ticket.linked_project_id or ticket.source_chat_id != chat.id:
            raise ValueError("Development thread belongs to another project or ticket.")
        params = json.loads(chat.params or "{}")
        dev = params.get("development", {})
        if str(dev.get("ticket_id")) != str(ticket_id):
            raise ValueError("Wrong Development ticket.")
        handoff = json.loads(ticket.context_notes)["plan_handoff"]
        ref = {k: handoff[k] for k in ("workspace_id", "screen_id", "route", "scene_revision", "scene_digest", "scene_path")}
        if dev.get("design") and dev["design"] != ref:
            raise ValueError("Development thread already references a different design.")
        if not dev.get("design"):
            dev["design"] = ref
            chat.params = json.dumps(params)
            db.commit()
        return ref
