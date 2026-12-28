"""Board-Level Traffic Controller & 3-Altitude Context Compiler (Relay Engine Phase 1).

Coordinates declared writes across participating boards and replaces slow
repo grepping with a deterministic, compact 3-Altitude Context Packet:
- Altitude 3 (Product & Board): Planning specs (DESIGN.md / ERD / sections) +
  active sibling tickets and their leased files on the board.
- Altitude 2 (Architecture & Code Graph): Local symbol & blast-radius context
  for target files/symbols (fail-open when unindexed).
- Altitude 1 (Slice Contract): Exclusive leased ``owned_paths``, frozen
  interface contract, and machine-checkable acceptance criteria.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any, Sequence

from .durable_scheduler import (
    ACTIVE, DurableScheduler, canonical_path, claims, conflicts,
    dependencies, dependency_error, identity, ticket_ids,
)


def _norm_path(path: str) -> str:
    return canonical_path(path)


class BoardLeaseScheduler:
    """Compatibility facade. Explicit root binds board aliases to one checkout."""

    def __init__(self, root=None, db_path=None, *, ttl=300):
        self.root, self.db_path, self.ttl = root, db_path, ttl
        self._tokens = {}

    def _service(self, project_key):
        path = Path(str(project_key))
        return DurableScheduler(self.root or (path if path.is_absolute() else Path.cwd()),
                                self.db_path, ttl=self.ttl)

    @staticmethod
    def _overlaps(service, jobs, paths, exclude):
        result = {}
        for raw in paths:
            path = canonical_path(raw, service.root)
            requested = claims({"file_scope": [path]}, service.root)
            owners = sorted(key for key, job in jobs.items()
                            if key != exclude and job["state"] in ACTIVE
                            and conflicts(requested, job["claims"]))
            if owners:
                result[path] = owners
        return result

    def detect_scope_overlaps(self, project_key, candidate_paths, *, exclude_ticket_id=None):
        service = self._service(project_key)
        return self._overlaps(service, service.status(), candidate_paths, str(exclude_ticket_id))

    def acquire_ticket_leases(self, project_key, ticket_id, paths):
        service = self._service(project_key)
        key = identity(ticket_id)
        spec = {"file_scope": list(paths) if isinstance(paths, (tuple, list)) else paths}
        resources = claims(spec, service.root)
        with service._transaction() as (jobs, now, conn):
            blocked = self._overlaps(service, jobs, paths, None)
            previous = jobs.get(key)
            paused = conn.execute("SELECT 1 FROM relay_paused_v1 WHERE repo=?", (service.repo,)).fetchone()
            if blocked or paused or (previous and not (
                    previous.get("manual") and previous["state"] == "cancelled")):
                return {"ok": False, "ticket_id": key, "conflicts": blocked, "leased": []}
            token = {"ticket_id": key, "attempt": uuid.uuid4().hex,
                     "generation": previous["generation"] + 1 if previous else 1}
            jobs[key] = dict(token, manual=True, state="running", root=str(service.root),
                             expires=now + self.ttl, spec=spec, claims=resources, reason="")
        if token["generation"] == 1:
            self._tokens[service.repo, key] = token
        return dict(token, ok=True, conflicts={}, leased=sorted(set(paths)))

    def release_ticket_leases(self, project_key, ticket_id, *, lease=None):
        """Only the original generation supports the legacy tokenless release."""
        service = self._service(project_key)
        key = identity(ticket_id)
        token = lease if lease is not None else self._tokens.pop((service.repo, key), None)
        if not token or token["ticket_id"] != key:
            return 0
        count = len(service.status().get(key, {}).get("claims", {}))
        return count if service.release(token) else 0

    def active_board_leases(self, project_key):
        return {k: sorted(name[5:] for name in j["claims"] if name.startswith("file:"))
                for k, j in self._service(project_key).status().items() if j["state"] in ACTIVE}


_GLOBAL_BOARD_SCHEDULER = BoardLeaseScheduler()


def get_board_lease_scheduler() -> BoardLeaseScheduler:
    return _GLOBAL_BOARD_SCHEDULER


def plan_board_waves(tickets: Sequence[dict[str, Any]], *, verified=(), blocked=None, root=None):
    """Preview only. Report blocked chains separately and never invent completed work."""
    remaining = ticket_ids(tickets)
    graph = {k: dependencies(t) for k, t in remaining.items()}
    done = {identity(k) for k in verified} - remaining.keys()
    resources = {}
    for key, ticket in list(remaining.items()):
        error = dependency_error(key, graph, done)
        if ticket.get("scope_unresolved"):
            error = "unresolved write scope"
        if error:
            if blocked is not None:
                blocked[key] = error
            del remaining[key]
        else:
            resources[key] = claims(ticket, Path(root).resolve() if root else None)
    waves = []
    while remaining:
        wave = []
        for key in remaining:
            if set(graph[key]) <= done and not any(conflicts(resources[key], resources[k]) for k in wave):
                wave.append(key)
        if not wave:
            if blocked is not None:
                for key in remaining:
                    blocked[key] = "blocked prerequisites: " + ", ".join(d for d in graph[key] if d not in done)
            break
        waves.append([dict(remaining.pop(key)) for key in wave])
        done.update(wave)
    return waves


def compile_altitude_packet(
    *,
    project_id: int | None = None,
    project_key: str = "",
    ticket_id: str | int | None = None,
    owned_paths: Sequence[str] = (),
    interface_contract: str = "",
    acceptance_checks: Sequence[str] = (),
    planning_summary: str | None = None,
    codegraph_hints: Sequence[str] | None = None,
    scheduler: BoardLeaseScheduler | None = None,
    max_planning_chars: int = 1200,
    impact: dict | None = None,
    restrictions: Sequence[str] = (),
) -> dict[str, Any]:
    """Compile a compact 3-Altitude Context Packet (Planning + Kanban + Code Graph + Slice)."""
    pkey = str(project_key or project_id or "default").strip()
    sched = scheduler or _GLOBAL_BOARD_SCHEDULER

    # Altitude 3: Planning blueprint context + active board sibling leases
    plan_text = planning_summary
    if plan_text is None and project_id is not None:
        try:
            from distr.core.planning.sections import plan_context_for_project

            plan_text, _ = plan_context_for_project(int(project_id), max_chars=max_planning_chars)
        except Exception:
            plan_text = ""
    full_plan = str(plan_text or "").strip()
    plan_text = full_plan[:max_planning_chars]

    active_leases = sched.active_board_leases(pkey) if scheduler or sched._tokens else {}
    exclude_tid = str(ticket_id) if ticket_id is not None else None
    sibling_leases = {
        tid: paths
        for tid, paths in active_leases.items()
        if exclude_tid is None or tid != exclude_tid
    }

    # Altitude 2: Code Graph symbol / blast-radius hints (fail-open)
    cg_hints: list[str] = [str(h).strip() for h in (codegraph_hints or ()) if str(h).strip()]
    from distr.core.codegraph.project_graph import degraded, digest
    impact = impact or degraded("project graph unavailable")
    if impact.get("project") and str(impact["project"]) != pkey:
        raise ValueError("impact belongs to another project")
    cg_hints.extend(impact.get("consumers", []))

    # Altitude 1: Atomic slice contract
    norm_owned = sorted({_norm_path(p) for p in owned_paths if _norm_path(p)})
    checks = [str(c).strip() for c in acceptance_checks if str(c).strip()]
    checks = list(dict.fromkeys(checks + impact.get("checks", [])))
    context = {"planning": full_plan, "hints": cg_hints, "impact": impact}

    return {
        "project_key": pkey,
        "ticket_id": exclude_tid,
        "altitude_3_product_board": {
            "planning_context": plan_text,
            "sibling_ticket_leases": sibling_leases,
        },
        "altitude_2_architecture": {
            "codegraph_hints": cg_hints,
            "impact": impact,
            "context_digest": digest(context),
            "context": context,
        },
        "altitude_1_slice": {
            "owned_paths": norm_owned,
            "interface_contract": str(interface_contract or "").strip(),
            "acceptance_checks": checks,
            "restrictions": list(restrictions),
        },
    }


def render_altitude_prompt(packet: dict[str, Any], *, max_chars: int = 3200) -> str:
    """Render a 3-Altitude Context Packet into a tight, deterministic prompt block."""
    a3 = packet.get("altitude_3_product_board") or {}
    a2 = packet.get("altitude_2_architecture") or {}
    a1 = packet.get("altitude_1_slice") or {}

    sections: list[str] = ["[3-ALTITUDE CONTEXT PACKET]"]

    optional = []
    plan_text = str(a3.get("planning_context") or "").strip()
    siblings = a3.get("sibling_ticket_leases") or {}
    if plan_text or siblings:
        sections.append("## Altitude 3 - Product & Board")
        if plan_text:
            optional.append(plan_text)
        if siblings:
            sib_lines = [f"- Ticket {tid} owns: {', '.join(paths)}" for tid, paths in sorted(siblings.items())]
            sections.append("Active sibling tickets (do NOT modify their files):\n" + "\n".join(sib_lines))

    impact = a2.get("impact") or {}
    sections.append("## Altitude 2 - Architecture & Code Graph")
    if impact.get("revision"):
        sections.append("Evidence sha256:" + impact["revision"])
    if impact.get("requires_review"):
        sections.append("Review required: " + impact.get("reason", "confirm ownership and missing links"))
    for resource in impact.get("resources", []):
        sections.append(f"{resource['mode']} {resource['kind']} {resource['name']}")
    cg = a2.get("codegraph_hints") or []
    if cg:
        optional.append("\n".join(f"- {h}" for h in cg))

    sections.append("## Altitude 1 - Your Exclusive Slice")
    owned = a1.get("owned_paths") or []
    if owned:
        sections.append("Owned files: " + ", ".join(owned))
    contract = str(a1.get("interface_contract") or "").strip()
    if contract:
        sections.append("Frozen interface contract:\n" + contract)
    checks = a1.get("acceptance_checks") or []
    if checks:
        sections.append("Acceptance checks:\n" + "\n".join(f"- {c}" for c in checks))

    if a1.get("restrictions"):
        sections.append("Mandatory restrictions:\n" + "\n".join(a1["restrictions"]))
    if optional:
        sections.append("Context sha256:" + a2.get("context_digest", "unavailable"))
    mandatory = "\n\n".join(sections)
    extra = "\n\n".join(optional)
    room = max_chars - len(mandatory) - 2
    if room <= 0 or not extra:
        return mandatory
    return mandatory + "\n\n" + extra[:room]
