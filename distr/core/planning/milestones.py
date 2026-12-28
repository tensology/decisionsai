"""Opt-in approved Planning revision -> preview -> atomic board and scheduler publication.

Only local coordinator code supplies probes. Planning content never supplies
a command. Approval is for a specific preview, including board and Git inputs.
"""
from __future__ import annotations

import json
from pathlib import Path

from sqlalchemy.orm import Session

from distr.core import db
from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket
from distr.core.db.planning_engine import PlanTicketContract
from distr.core.db.projects import Project
from distr.core.db.workflow import DevelopmentWorkItem, PlanItem, PlanWorkspace
from distr.core.trust.independent import digest, run_case
from distr.core.workflow.adaptive_relay import _git
from distr.core.workflow.durable_scheduler import claims, dependencies, input_version
from .blueprint_compiler import compile_milestone_outcomes
from .engine.orchestrator import _ensure_development_thread


def _exists(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()


def _propagate(rows, seeds):
    paths = {key: [key] for key in seeds}
    while True:
        size = len(paths)
        for key, row in rows.items():
            for dep in row["dependencies"]:
                if dep in paths and key not in paths:
                    paths[key] = [key, *paths[dep]]
        if size == len(paths):
            return paths


class MilestoneCompiler:
    def __init__(self, scheduler, workspace_id, lane_id, *, probes=None, enabled=False):
        if Path(db.engine.url.database).resolve() != scheduler.db_path:
            raise ValueError("Planning, board and scheduler must share the project database")
        self.scheduler = scheduler
        self.workspace_id = int(workspace_id)
        self.lane_id = int(lane_id)
        self.probes = probes or {}
        self.enabled = enabled

    def _read(self, session):
        ws = session.get(PlanWorkspace, self.workspace_id)
        lane = session.get(KanbanLane, self.lane_id)
        if not ws or not lane or not ws.project_id:
            raise ValueError("missing workspace, lane or project")
        project = session.get(Project, ws.project_id)
        board = session.get(KanbanBoard, lane.board_id)
        if (not project or project.deleted_at or not project.folder_location
                or Path(project.folder_location).resolve() != self.scheduler.root
                or not board or board.archived or ws.board_key != f"decisions:{board.id}"
                or project.kanban_board_id not in (None, board.id)
                or board.default_project_id not in (None, project.id)):
            raise ValueError("project, repository or local board mismatch")
        docs = []
        for item in (session.query(PlanItem).filter_by(workspace_id=ws.id, status="approved")
                     .order_by(PlanItem.id)):
            try:
                obj = json.loads(item.content)
            except (TypeError, ValueError):
                continue
            if isinstance(obj, dict) and "requirements" in obj:
                docs.append((item.id, obj))
        tickets = {}
        for ticket, name in (session.query(KanbanTicket, KanbanLane.name).join(KanbanLane)
                             .filter(KanbanLane.board_id == board.id).order_by(KanbanTicket.id)):
            if ticket.linked_project_id not in (None, project.id):
                continue
            tickets[ticket.id] = dict(title=ticket.title, lane=name, provider=ticket.source_provider,
                                      origin=ticket.source_external_id, description=digest(ticket.description),
                                      chat=ticket.source_chat_id)
        conn = session.connection().connection.driver_connection
        last = {}
        if _exists(conn, "relay_milestones"):
            record = conn.execute("""SELECT body FROM relay_milestones WHERE workspace=?
                ORDER BY revision DESC LIMIT 1""", (ws.id,)).fetchone()
            if record:
                last = json.loads(record[0])
        if not docs and not last:
            raise ValueError("no approved structured requirements in Planning")
        base = _git(self.scheduler.root, "rev-parse", "HEAD").decode().strip()
        dirty = _git(self.scheduler.root, "status", "--porcelain", "--untracked-files=no").decode()
        stamp = digest([project.id, ws.id, board.id, lane.id, docs, tickets, base, dirty, last.get("revision")])
        return ws, board.id, docs, tickets, last, base, stamp

    def _inspect(self, key, row, snapshot, base):
        c = row["contract"]
        if snapshot is not None:
            impact = self.scheduler._impact(c, snapshot)
            row["impact"] = impact
            if impact["requires_review"]:
                row["issues"].append("resolve project graph ownership or missing evidence")
            c["resources"] = c["resources"] + impact["resources"]
            c["acceptance_checks"] = sorted(set(c["acceptance_checks"] + impact["checks"]))
            if c["file_scope"]:
                c["claims"] = claims(c, self.scheduler.root)
        elif c["graph_refs"]:
            row["issues"].append("project graph unavailable")
        probes = self.probes.get(key, [])
        row["evidence"] = []
        if not probes or row["issues"]:
            return False
        if _git(self.scheduler.root, "status", "--porcelain", "--untracked-files=no"):
            row["issues"].append("existing behaviour requires clean tracked inputs")
            return False
        for probe in probes:
            result = run_case(probe, self.scheduler.root)
            row["evidence"].append(dict(base=base, assertion=result["assertion"], version=result["version"],
                                        status=result["status"], evidence=digest([probe, result])))
        passed = {r["assertion"] for r in row["evidence"] if r["status"] == "passed"}
        return (bool(c["acceptance_checks"]) and set(c["acceptance_checks"]) <= passed
                and all(r["status"] == "passed" for r in row["evidence"]))

    def preview(self):
        with Session(db.engine) as session:
            ws, board, docs, tickets, last, base, stamp = self._read(session)
            project = ws.project_id
        rows = compile_milestone_outcomes(docs, self.scheduler.root)
        old = last.get("outcomes", {})
        graph = self.scheduler.graph
        view = graph.snapshot() if graph else None
        for key, row in rows.items():
            contract = row["contract"]
            origin = digest([project, key])
            row["origin"] = origin
            existing = old.get(key, {}).get("ticket_id")
            managed = [i for i, t in tickets.items() if t["provider"] == "milestone" and t["origin"] == origin]
            explicit = row["requested_ticket"]
            candidates = [i for i, t in tickets.items() if t["title"].casefold() == row["title"].casefold()
                          and t["lane"].casefold() not in {"done", "closed", "cancelled", "completed"}
                          and t["provider"] != "milestone"]
            if explicit is not None:
                candidates = [int(explicit)]
            elif (existing in tickets and tickets[existing]["provider"] != "milestone"
                  and tickets[existing]["lane"].casefold() not in {"done", "closed", "cancelled", "completed"}):
                candidates = [existing]
            matches = managed or candidates
            if len(matches) > 1 or (matches and matches[0] not in tickets):
                row["issues"].append(f"resolve ticket link {matches}")
            ticket = matches[0] if len(matches) == 1 and matches[0] in tickets else None
            if ticket and not managed and tickets[ticket]["lane"].casefold() in {"done", "closed", "cancelled", "completed"}:
                row["issues"].append("closed ticket needs current evidence or a replacement")
            if explicit and managed and int(explicit) != ticket:
                row["issues"].append("resolve conflicting manual and generated ticket links")
            row.update(ticket_id=ticket, managed=bool(managed))
            satisfied = self._inspect(key, row, view, base)
            if satisfied:
                state = "satisfied"
            elif ticket and not managed:
                state = "linked"
            else:
                state = "change"
                for field in ("file_scope", "acceptance_checks", "interface_contract", "interface_version"):
                    if not contract[field]:
                        row["issues"].append("resolve " + field)
            row["state"] = "blocked" if row["issues"] else state
        blocked = _propagate(rows, [k for k, r in rows.items() if r["issues"]])
        for key, path in blocked.items():
            if len(path) > 1:
                rows[key]["state"] = "blocked"
                rows[key]["issues"].append(" -> ".join(path) + ": " + rows[path[-1]]["issues"][0])
        for key, row in rows.items():
            row["fingerprint"] = digest([row["title"], row["outcome"], row["description"], row["contract"], row["dependencies"],
                                         row["state"], row["issues"], row.get("impact", {}).get("revision"),
                                         row["evidence"] if row["state"] == "satisfied" else None,
                                         row["ticket_id"] if row["state"] == "linked" else None])
        obsolete = sorted(old.keys() - rows.keys())
        direct = [k for k in old.keys() & rows.keys() if old[k]["fingerprint"] != rows[k]["fingerprint"]]
        changed = sorted(_propagate(rows, direct))
        expanded = []
        for key in changed:
            after, before = rows[key]["contract"], old[key]["contract"]
            if (any(set(after[f]) - set(before[f]) for f in ("file_scope", "authority", "read_paths"))
                    or any(before["claims"].get(k) != mode for k, mode in after["claims"].items())
                    or after["permission"] == "allow" and before["permission"] != "allow"
                    or any(set(before[f]) - set(after[f]) for f in ("constraints", "exclusions"))):
                expanded.append(key)
        result = dict(project=project, board=board, workspace=self.workspace_id, lane=self.lane_id,
                      base=base, stamp=stamp, source_revision=digest(docs), outcomes=rows,
                      additions=sorted(k for k, r in rows.items() if r["state"] == "change" and not r["ticket_id"]),
                      links={k: r["ticket_id"] for k, r in rows.items() if r["state"] == "linked"},
                      changed=changed, expanded=expanded, obsolete=obsolete,
                      blocked={k: r["issues"] for k, r in rows.items() if r["state"] == "blocked"})
        return dict(result, approval=digest(result))

    def _publish_ticket(self, session, ws, key, row, revision):
        c = row["contract"]
        if row["ticket_id"] is None:
            ticket = KanbanTicket(lane_id=self.lane_id, title=row["title"], description=row["description"],
                                  linked_project_id=ws.project_id, source_provider="milestone",
                                  source_external_id=row["origin"], complexity=c["complexity"])
            session.add(ticket)
            session.flush()
            row.update(ticket_id=ticket.id, managed=True)
        ticket = session.get(KanbanTicket, row["ticket_id"])
        record = session.query(PlanTicketContract).filter_by(
            workspace_id=ws.id, contract_key="milestone:" + key).one_or_none()
        if record is None:
            record = PlanTicketContract(workspace_id=ws.id, contract_key="milestone:" + key, kind="milestone")
            session.add(record)
        if record.kanban_ticket_id and record.kanban_ticket_id != ticket.id:
            raise ValueError("ticket identity changed, reconcile the existing thread before relinking")
        record.title = row["title"]
        record.plan_revision = revision
        record.scope_json = json.dumps(row)
        record.file_targets_json = json.dumps(c["file_scope"])
        record.constraints_json = json.dumps(c["constraints"])
        record.acceptance_criteria_json = json.dumps(c["acceptance_checks"])
        record.depends_on_json = json.dumps(row["dependencies"])
        record.complexity = c["complexity"]
        record.routing_json = json.dumps({k: c[k] for k in ("execution_tier", "estimate_microusd")})
        record.kanban_ticket_id = ticket.id
        record.status = "committed"
        owner = session.query(DevelopmentWorkItem).filter_by(local_ticket_id=ticket.id).first()
        if owner:
            if owner.project_id != ws.project_id:
                raise ValueError("ticket thread belongs to another project")
            record.development_chat_id = owner.chat_id
        session.flush()
        row["thread_id"] = _ensure_development_thread(session, ws, record)
        if row["managed"] and ticket.source_chat_id is None:
            ticket.source_chat_id = row["thread_id"]

    def _fence(self, jobs, conn, old, affected, *, suspend=False):
        ids = {str(old[k]["ticket_id"]) for k in affected if old[k].get("managed")}
        while True:
            downstream = {k for k, j in jobs.items() if ids.intersection(dependencies(j["spec"]))}
            if downstream <= ids:
                break
            ids.update(downstream)
        for ticket in ids & jobs.keys():
            job = jobs[ticket]
            if suspend and job["state"] not in ("pending", "reserved"):
                continue
            if job.get("receipt"):
                job["superseded_receipt"] = job.pop("receipt")
            job.update(state="blocked", reason="milestone suspended" if suspend else "milestone changed",
                       attempt=None, expires=None)
            if _exists(conn, "relay_proofs"):
                conn.execute("""UPDATE relay_proofs SET state='superseded'
                    WHERE repo=? AND ticket=? AND state IN ('verified','verifying')""",
                    (self.scheduler.repo, ticket))

    def _enqueue(self, jobs, now, plan):
        rows = plan["outcomes"]
        for key, row in rows.items():
            if row["state"] != "change":
                continue
            ticket = str(row["ticket_id"])
            prior = jobs.get(ticket, {})
            if prior and prior["spec"].get("milestone_key") != key:
                raise ValueError(f"ticket {ticket} already has another owner")
            if prior and prior.get("charter") != plan.get("charter"):
                raise ValueError("existing ticket belongs to another execution, review ownership")
            if prior and key not in plan["changed"] and prior.get("reason") not in (
                    "milestone changed", "milestone suspended"):
                continue
            c = row["contract"]
            upstream = [rows[k] for k in row["dependencies"]]
            deps = [str(r["ticket_id"]) for r in upstream if r["state"] != "satisfied"]
            spec = dict(**c, ticket_id=ticket, project_id=plan["project"], board_id=plan["board"],
                        chat_id=row["thread_id"], milestone_key=key, milestone_revision=plan["revision"],
                        milestone_workspace=self.workspace_id,
                        outcome=row["outcome"], description=row["description"], depends_on=deps,
                        restrictions=c["constraints"] + c["exclusions"],
                        satisfied_inputs={r["origin"]: r["evidence"] for r in upstream if r["state"] == "satisfied"})
            if not self.scheduler.graph:
                spec.pop("graph_refs")
            jobs[ticket] = dict(spec=spec, charter=plan.get("charter"), root=str(self.scheduler.root), claims=claims(spec, self.scheduler.root),
                                impact=row.get("impact"), queued=now, ttl=self.scheduler.ttl, state="pending",
                                reason="", generation=prior.get("generation", 0),
                                superseded_receipt=prior.get("superseded_receipt"),
                                version=input_version(self.scheduler.root, spec))

    def approve(self, approval, *, approve_expansion=False, charter=None, on_publish=None):
        if not self.enabled:
            raise PermissionError("milestone compilation disabled")
        plan = self.preview()
        if plan["approval"] != approval:
            raise ValueError("preview changed, review the new revision")
        if plan["expanded"] and not approve_expansion:
            raise PermissionError("renew approval for expanded scope or authority")
        if charter:
            plan["charter"] = charter
        return self._write(plan, publish=True, on_publish=on_publish)

    def reconcile(self):
        """Fence affected work immediately without approving replacement jobs."""
        return self._write(self.preview(), publish=False)

    def suspend(self):
        self.enabled = False
        return self._write(None, publish=False)

    def _write(self, plan, *, publish, on_publish=None):
        scheduler = self.scheduler
        with db.engine.begin() as transaction, Session(bind=transaction, expire_on_commit=False) as session:
            transaction.exec_driver_sql("BEGIN IMMEDIATE")
            conn = transaction.connection.driver_connection
            if plan is None:
                if not _exists(conn, "relay_milestones"):
                    return {}
                entry = conn.execute("""SELECT body FROM relay_milestones WHERE workspace=?
                    ORDER BY revision DESC LIMIT 1""", (self.workspace_id,)).fetchone()
                if not entry:
                    return {}
                last = json.loads(entry[0])
            else:
                ws, _, _, _, last, _, stamp = self._read(session)
                if stamp != plan["stamp"]:
                    raise ValueError("board or source changed during approval")
            old = last.get("outcomes", {})
            with scheduler._transaction(connection=conn) as (jobs, now, _):
                affected = set(old) if plan is None else set(plan["changed"] + plan["obsolete"])
                self._fence(jobs, conn, old, affected, suspend=plan is None)
                if not publish:
                    return sorted(affected)
                if (not affected and last.get("charter") == plan.get("charter")
                        and last.get("source_revision") == plan["source_revision"]
                        and last["base"] == plan["base"] and not plan["additions"]
                        and all(jobs.get(str(r["ticket_id"]), {}).get("reason") not in
                                ("milestone changed", "milestone suspended") for r in old.values())):
                    return dict(last, additions=[], changed=[], expanded=[], obsolete=[])
                PlanTicketContract.__table__.create(bind=transaction, checkfirst=True)
                plan["revision"] = last.get("revision", 0) + 1
                for key, row in plan["outcomes"].items():
                    if row["state"] in ("change", "linked"):
                        self._publish_ticket(session, ws, key, row, plan["revision"])
                for key in affected:
                    if plan["outcomes"].get(key, {}).get("state") not in ("change", "linked"):
                        session.query(PlanTicketContract).filter_by(
                            workspace_id=ws.id, contract_key="milestone:" + key).update({"status": "blocked"})
                session.flush()
                self._enqueue(jobs, now, plan)
                conn.execute("""CREATE TABLE IF NOT EXISTS relay_milestones (
                    workspace INTEGER, revision INTEGER, body TEXT, PRIMARY KEY(workspace, revision))""")
                conn.execute("INSERT INTO relay_milestones VALUES (?,?,?)",
                             (ws.id, plan["revision"], json.dumps(plan, sort_keys=True)))
                if on_publish:
                    session.flush()
                    on_publish(conn, plan, self._read(session)[-1])
                session.commit()
            return plan

    def prepare_relay(self, ticket_id, policy, generate):
        """Coordinator-only. Bind a pending outcome to a private Phase 4 suite before take()."""
        from distr.core.trust.independent import prepare_verification
        from distr.core.workflow.relay_engine import RelayPlan, RelayShard, relay_approval

        key = str(ticket_id)
        if not self.enabled:
            raise PermissionError("milestone compilation disabled")
        self.reconcile()
        with self.scheduler._transaction() as (jobs, _, _):
            job = jobs.get(key)
            if (not job or job["state"] not in ("pending", "reserved")
                    or job["spec"].get("milestone_workspace") != self.workspace_id):
                raise ValueError("no eligible pending milestone ticket")
            spec = job["spec"]
        request = json.dumps({k: spec[k] for k in (
            "actor", "preconditions", "outcome", "description", "constraints", "exclusions",
            "permission", "authority", "interface_version")}, sort_keys=True)
        plan = RelayPlan(key, str(spec["project_id"]), request,
                         shards=[RelayShard(spec["milestone_key"], "engineer", spec["outcome"],
                                            tuple(spec["file_scope"]), spec["complexity_kind"])],
                         frozen_contracts=spec["interface_contract"], acceptance_checks=spec["acceptance_checks"],
                         is_sensitive=spec["is_sensitive"])
        locked = prepare_verification(self.scheduler, plan, policy, generate)
        with self.scheduler._transaction() as (jobs, _, _):
            current = jobs.get(key)
            if not current or current["state"] not in ("pending", "reserved") or current["spec"] != spec:
                raise ValueError("milestone changed during verification preparation")
            current["spec"]["relay_approval"] = relay_approval(plan, locked)
        return plan, locked
