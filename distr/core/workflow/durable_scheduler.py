"""Coordinator-side scheduling. One local SQLite authority, no worker DB access.

A reserved row IS the durable dispatch outbox. Taking it changes its state under
the same write lock. Workers can only mutate a running attempt with its fence.
"""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import subprocess
import time
import unicodedata
import uuid
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath

ACTIVE = {"reserved", "running"}
NAMED = {"api", "schema", "test", "rule"}


def identity(value):
    if isinstance(value, bool) or not isinstance(value, (int, str)) or not str(value).strip():
        raise ValueError("missing ticket or resource identity")
    return str(value).strip()


def sequence(value):
    if not isinstance(value, (list, tuple)):
        raise ValueError("expected a list")
    return value


def ticket_ids(tickets):
    result = {}
    for ticket in tickets:
        key = identity(ticket.get("id", ticket.get("ticket_id")))
        if key in result:
            raise ValueError(f"duplicate ticket {key}")
        result[key] = ticket
    return result


def dependencies(ticket):
    return [identity(d) for d in sequence(ticket.get("depends_on", []))]


def dependency_error(key, graph, verified):
    """Return the first missing/cyclic dependency chain, including its origin."""
    seen, visiting, path = set(), set(), []
    stack = [(key, False)]
    while stack:
        node, exiting = stack.pop()
        if exiting:
            seen.add(node)
            visiting.remove(node)
            path.pop()
        elif node not in verified and node not in seen:
            if node in visiting or node not in graph:
                kind = "cycle" if node in visiting else "unknown"
                return kind + ": " + " -> ".join(path + [node])
            visiting.add(node)
            path.append(node)
            stack.append((node, True))
            stack.extend((dep, False) for dep in reversed(graph[node]))
    return ""


def canonical_path(raw, root=None):
    if not isinstance(raw, str) or raw.strip() != raw:
        raise ValueError("invalid path")
    value = raw.replace("\\", "/")
    path = Path(value)
    if (not path.parts or PureWindowsPath(value).anchor or ".." in path.parts
            or any(c in value for c in "*?[]\0") or ".git" in [p.casefold() for p in path.parts]):
        raise ValueError(f"unsafe path {raw!r}")
    if root:
        resolved = (root / path).resolve()
        path = resolved.relative_to(root)
        if not path.parts or any(p.casefold() == ".git" for p in path.parts):
            raise ValueError("invalid resolved path")
        if resolved.exists() and not resolved.is_dir():
            if not resolved.is_file() or resolved.stat().st_nlink > 1:
                raise ValueError("ambiguous or special file")
    return path.as_posix()


def claims(ticket, root=None):
    if ticket.get("scope_unresolved"):
        raise ValueError("unresolved write scope")
    resources = {}

    def add(kind, name, mode):
        key = kind + ":" + unicodedata.normalize("NFC", name).casefold()
        if mode == "write" or key not in resources:
            resources[key] = mode

    for field, mode in (("file_scope", "write"), ("read_paths", "read")):
        for path in sequence(ticket.get(field, [])):
            add("file", canonical_path(path, root), mode)
    for pair in sequence(ticket.get("renames", [])):
        if len(sequence(pair)) != 2:
            raise ValueError("rename needs source and target")
        for path in pair:
            add("file", canonical_path(path, root), "write")
    for item in sequence(ticket.get("resources", [])):
        if item["kind"] not in NAMED or item["mode"] not in ("read", "write"):
            raise ValueError("unknown resource kind or mode")
        add(item["kind"], identity(item["name"]), item["mode"])
    if not resources or (ticket.get("read_only") and "write" in resources.values()):
        raise ValueError("empty or inconsistent scope")
    if "write" not in resources.values() and ticket.get("read_only") is not True:
        raise ValueError("unresolved write scope")
    return resources


def overlap(left, right):
    return left == right or (left.startswith("file:") and
                             (left.startswith(right + "/") or right.startswith(left + "/")))


def conflicts(left, right):
    return any(overlap(a, b) and "write" in (ma, mb)
               for a, ma in left.items() for b, mb in right.items())


def repository(folder):
    root = Path(folder).resolve(strict=True)
    if not root.is_dir():
        raise ValueError("repository must be a directory")
    if any((p / ".git").exists() for p in (root, *root.parents)):
        output = subprocess.check_output(
            ["git", "-C", str(root), "rev-parse", "--show-toplevel", "--path-format=absolute",
             "--git-common-dir"], text=True, timeout=5,
        )
        top, common = output.splitlines()
        if root != Path(top).resolve():
            raise ValueError("use the repository root")
        return root, str(Path(common).resolve())
    return root, str(root)


def input_version(root, ticket):
    """Compare the checkout, including dirty and untracked declared inputs."""
    base = ""
    if (root / ".git").exists():
        base = subprocess.check_output(
            ["git", "-C", str(root), "rev-parse", "--verify", "HEAD"], text=True, timeout=5
        ).strip()
    paths = list(ticket.get("file_scope", [])) + list(ticket.get("read_paths", []))
    paths.extend(p for pair in ticket.get("renames", []) for p in pair)
    entries = []
    for raw in paths:
        path = root / canonical_path(raw, root)
        children = [path] + (sorted(path.rglob("*")) if path.is_dir() else [])
        for child in children:
            if child.is_symlink():
                raise ValueError("nested symlink in directory scope")
            value = "missing"
            if child.is_dir():
                value = "dir"
            elif child.exists():
                if not child.is_file() or child.stat().st_nlink > 1:
                    raise ValueError("ambiguous or special input")
                with child.open("rb") as stream:
                    value = hashlib.file_digest(stream, "sha256").hexdigest()
            entries.append((str(child.relative_to(root)), value,
                            child.stat().st_mode if child.exists() else None))
    return hashlib.sha256(json.dumps([base, entries]).encode()).hexdigest()


class DurableScheduler:
    """All timestamps and verified receipt references come from the coordinator."""

    def __init__(self, root, db_path=None, *, ttl=300, clock=time.time, graph=None):
        self.root, self.repo = repository(root)
        if graph is not None and graph.root != self.root:
            raise ValueError("graph repository mismatch")
        self.graph = graph
        if db_path is None:
            from distr.core import db
            db_path = db.db_path
        self.db_path = Path(db_path).resolve()
        if not math.isfinite(ttl) or ttl <= 0:
            raise ValueError("positive lease duration required")
        self.ttl, self.clock = ttl, clock

    @contextmanager
    def _transaction(self, *, connection=None):
        """Join an existing project write transaction for atomic board and queue changes."""
        conn = connection if connection is not None else sqlite3.connect(self.db_path, isolation_level=None, timeout=15)
        try:
            if connection is None:
                conn.execute("BEGIN IMMEDIATE")
            elif not conn.in_transaction:
                raise ValueError("project write transaction required")
            conn.execute("""CREATE TABLE IF NOT EXISTS relay_jobs_v1 (
                repo TEXT, ticket TEXT, data TEXT NOT NULL, PRIMARY KEY(repo, ticket))""")
            conn.execute("""CREATE TABLE IF NOT EXISTS relay_paused_v1 (repo TEXT PRIMARY KEY)""")
            conn.execute("""CREATE TABLE IF NOT EXISTS relay_transitions_v1 (
                event_id INTEGER PRIMARY KEY, repo TEXT, ticket TEXT, generation INTEGER,
                attempt TEXT, state TEXT, reason TEXT, receipt TEXT, at REAL)""")
            original = dict(conn.execute("SELECT ticket,data FROM relay_jobs_v1 WHERE repo=?", (self.repo,)))
            jobs = {key: json.loads(value) for key, value in original.items()}
            now = self.clock()
            for job in jobs.values():
                if job["state"] in ACTIVE and job["expires"] <= now:
                    if job.get("charter") and job["state"] == "running":
                        # A remote charge could already exist. Reconcile instead of redispatching.
                        job.update(state="blocked", reason="expired milestone attempt needs reconciliation")
                    else:
                        job.update(state="cancelled" if job.get("manual") else "pending",
                                   reason="expired", attempt=None, queued=now)
            yield jobs, now, conn
            if not conn.execute("SELECT 1 FROM relay_paused_v1 WHERE repo=?", (self.repo,)).fetchone():
                self._reserve(jobs, now)
            for key, job in jobs.items():
                data = json.dumps(job, sort_keys=True)
                if data != original.get(key):
                    before = json.loads(original.get(key, "{}"))
                    if before.get("state") != job["state"] or before.get("generation") != job["generation"]:
                        conn.execute("""INSERT INTO relay_transitions_v1
                            (repo,ticket,generation,attempt,state,reason,receipt,at)
                            VALUES (?,?,?,?,?,?,?,?)""",
                            (self.repo, key, job["generation"], job.get("attempt"), job["state"],
                             job.get("reason"), job.get("receipt"), now))
                    conn.execute("INSERT OR REPLACE INTO relay_jobs_v1 VALUES (?,?,?)",
                                 (self.repo, key, data))
            if connection is None:
                conn.commit()
        finally:
            if connection is None:
                conn.close()

    @staticmethod
    def _reserve(jobs, now):
        verified = {k for k, j in jobs.items() if j["state"] == "verified"}
        graph = {k: dependencies(j["spec"]) for k, j in jobs.items()}
        active = {k: j for k, j in jobs.items() if j["state"] in ACTIVE}
        candidates = []
        needed = {dep for k, j in jobs.items() if j["state"] == "pending" for dep in graph[k]}
        for key, job in jobs.items():
            if job["state"] != "pending":
                continue
            # Candidate receipts only satisfy dependencies within the same frozen charter.
            ready = verified
            if job.get("charter"):
                ready = verified | {k for k, j in jobs.items() if j["state"] == "candidate"
                                    and j.get("charter") == job["charter"]}
            error = dependency_error(key, graph, ready)
            waiting = [dep for dep in graph[key] if dep not in ready]
            if error or waiting:
                job["reason"] = error or "waiting for receipt: " + ", ".join(waiting)
                continue
            critical = job["spec"].get("complexity_kind") == "critical"
            prerequisite = key in needed
            # A finite head start lets old ordinary jobs outrank newly arrived critical jobs.
            candidates.append((job["queued"] - 60 * (critical + prerequisite), key))
        waiting_writers = {}
        for _, key in sorted(candidates):
            job = jobs[key]
            owners = [k for k, other in active.items() if conflicts(job["claims"], other["claims"])]
            ahead = [k for k, other in waiting_writers.items() if conflicts(job["claims"], other)]
            if owners or ahead:
                job["reason"] = ("resource held by: " + ", ".join(sorted(owners)) if owners else
                                 "waiting behind writer: " + ", ".join(sorted(ahead)))
                # Stop new readers from starving a writer on a contested resource.
                waiting_writers[key] = {name: mode for name, mode in job["claims"].items()
                                        if mode == "write" and any(
                                            conflicts({name: mode}, active[o]["claims"]) for o in owners)}
                continue
            job.update(state="reserved", generation=job["generation"] + 1,
                       attempt=uuid.uuid4().hex, expires=now + job["ttl"], reason="")
            active[key] = job

    def _impact(self, spec, snapshot=None):
        if self.graph is None or str(spec.get("project_id", self.graph.project)) != self.graph.project:
            raise ValueError("missing or mismatched project graph")
        paths = [canonical_path(p, self.root) for p in sequence(spec.get("file_scope", []))]
        reads = [canonical_path(p, self.root) for p in sequence(spec.get("read_paths", []))]
        for pair in sequence(spec.get("renames", [])):
            paths.extend(canonical_path(p, self.root) for p in sequence(pair))
        return self.graph.impact_at(snapshot or self.graph.snapshot(), sequence(spec.get("graph_refs", [])),
                                    paths=paths, read_paths=reads, read_only=spec.get("read_only", False))

    def refresh_graph(self):
        if self.graph is None:
            raise ValueError("project graph disabled")
        result = self.graph.refresh()
        return {**result, "invalidated": self.reconcile_graph()}

    def reconcile_graph(self, view=None):
        """Fence work and supersede proof only for changed dependency closures."""
        if self.graph is None:
            return []
        with self._transaction() as (snapshot, _, _):
            pass
        changed = set()
        for key, job in snapshot.items():
            impact = job.get("impact")
            if (not impact or impact["project"] != self.graph.project
                    or job["state"] in ("cancelled", "blocked")):
                continue
            if (job["root"] != str(self.root)
                    or self.graph.store.get_meta(self.graph.scope, "stale") == "1"):
                continue
            view = view or self.graph.snapshot()
            if impact["watermark"] == view[0]["watermark"]:
                continue
            current = self._impact(job["spec"], view)
            if current.get("revision") != impact["revision"] or current["requires_review"]:
                changed.add(key)
        if not changed:
            return []
        with self._transaction() as (jobs, _, _):
            while True:
                downstream = {k for k, j in jobs.items() if j["state"] != "cancelled"
                              and changed.intersection(dependencies(j["spec"]))}
                if downstream <= changed:
                    break
                changed.update(downstream)
            for key in changed:
                job = jobs[key]
                job.update(state="blocked", reason="graph inputs changed: review scope",
                           superseded_receipt=job.pop("receipt", None), attempt=None, expires=None)
        return sorted(changed)

    def enqueue(self, tickets):
        batch = ticket_ids(tickets)
        prepared = {}
        view = self.graph.snapshot() if self.graph else None
        for key, ticket in batch.items():
            dependencies(ticket)
            spec = json.loads(json.dumps(ticket, allow_nan=False))
            impact = None
            if self.graph is not None or "graph_refs" in spec:
                impact = self._impact(spec, view)
                if impact["status"] != "current" or impact["requires_review"]:
                    raise ValueError(impact.get("reason") or "confirm uncertain ownership or missing links")
                spec["resources"] = list(sequence(spec.get("resources", []))) + impact["resources"]
            prepared[key] = (spec, claims(spec, self.root), impact)
        self.reconcile_graph(view)
        with self._transaction() as (jobs, now, _):
            for key, (spec, resources, impact) in prepared.items():
                if key in jobs:
                    if jobs[key].get("manual") or jobs[key]["spec"] != spec or jobs[key]["root"] != str(self.root):
                        raise ValueError(f"changed payload for {key}")
                    continue
                jobs[key] = dict(spec=spec, root=str(self.root), claims=resources, queued=now, impact=impact,
                                 generation=0, state="pending", ttl=self.ttl, reason="")
        return {key: jobs[key]["state"] for key in batch}

    def status(self):
        with self._transaction() as (jobs, _, _):
            pass
        return {key: {field: job.get(field) for field in
                      ("state", "reason", "generation", "expires", "claims", "receipt", "superseded_receipt")}
                for key, job in jobs.items()}

    def take(self, ticket_id=None, *, charter=None):
        """Consume a reservation exactly once. Polling also reconciles expired dispatches."""
        with self._transaction() as (snapshot, _, _):
            pass
        if not any(job["state"] == "reserved" for job in snapshot.values()):
            return None
        self.reconcile_graph()
        for key, candidate in snapshot.items():
            if candidate.get("charter") != charter or candidate["state"] != "reserved" or candidate["root"] != str(self.root):
                continue
            if candidate.get("impact") and (self.graph is None or
                    candidate["impact"]["project"] != self.graph.project):
                continue
            if ticket_id is not None and identity(ticket_id) != key:
                continue
            # Hashing a large directory must not hold the application DB writer lock.
            version = self._version(candidate)
            with self._transaction() as (jobs, now, _):
                job = jobs[key]
                if job["state"] != "reserved" or job["attempt"] != candidate["attempt"]:
                    continue
                if not version or job.get("version", version) != version:
                    job.update(state="blocked", reason="base or input changed before dispatch")
                    continue
                job.update(state="running", expires=now + job["ttl"], version=version)
                return {"ticket_id": key, "generation": job["generation"],
                        "attempt": job["attempt"], "spec": job["spec"], "version": version,
                        "impact": job.get("impact")}
        return None

    def _version(self, job):
        try:
            if job.get("impact") and self._impact(job["spec"]).get("revision") != job["impact"]["revision"]:
                return None
            if claims(job["spec"], self.root) == job["claims"]:
                return input_version(self.root, job["spec"])
        except (ValueError, OSError, RuntimeError, subprocess.SubprocessError):
            return None
        return None

    def _finish(self, token, state, receipt=None, changed_paths=(), *, before_accept=None):
        if state == "verified":
            with self._transaction() as (snapshot, _, _):
                candidate = snapshot.get(token["ticket_id"])
                if (not candidate or candidate["state"] != "running"
                        or candidate["attempt"] != token["attempt"] or candidate.get("manual")):
                    return False
            version = self._version(candidate)
        with self._transaction() as (jobs, now, connection):
            job = jobs.get(token["ticket_id"])
            if (not job or job["state"] != "running" or job["root"] != str(self.root)
                    or token["generation"] != job["generation"] or token["attempt"] != job["attempt"]):
                return False
            if state == "running":
                job["expires"] = now + job["ttl"]
                return True
            if state == "verified":
                if job["spec"].get("relay_approval") and before_accept is None:
                    return False
                if not version or version != job["version"]:
                    job.update(state="blocked", reason="base or input changed")
                    return False
                for raw in sequence(changed_paths):
                    path = claims({"file_scope": [raw]}, self.root)
                    if not any(mode == "write" and (name == key or name.startswith(key + "/"))
                               for name in path for key, mode in job["claims"].items()):
                        job.update(state="blocked", reason="write outside scope")
                        return False
                if self.clock() >= job["expires"]:
                    return False
                ref = identity(receipt)
                if any(j.get("receipt") == ref for j in jobs.values()):
                    raise ValueError("receipt already assigned")
                if before_accept is not None:
                    before_accept(connection)
                job["receipt"] = ref
                if job.get("charter"):
                    state = "candidate"
            job.update(state=state, reason="", expires=None)
            return True

    def renew(self, token):
        return self._finish(token, "running")

    def validate_attempt(self, token, *, check_inputs=True):
        """Check the stored scope and fence without granting or publishing work."""
        with self._transaction() as (jobs, _, _):
            job = jobs.get(token["ticket_id"])
            if (not job or job["state"] != "running" or job.get("manual")
                    or job["root"] != str(self.root)
                    or any(job.get(k) != token.get(k) for k in
                           ("attempt", "generation", "spec", "version", "impact"))):
                return False
        return not check_inputs or self._version(job) == job["version"]

    def release(self, token):
        return self._finish(token, "cancelled")

    def accept(self, token, receipt, *, changed_paths):
        """Coordinator only. Supply a verified receipt and observed candidate write set."""
        return self._finish(token, "verified", receipt, changed_paths)

    def record_external(self, ticket_id, receipt):
        """Coordinator only. Import the reference after authenticating external proof."""
        key, ref = identity(ticket_id), identity(receipt)
        with self._transaction() as (jobs, _, _):
            if any(k != key and j.get("receipt") == ref for k, j in jobs.items()):
                raise ValueError("receipt already assigned")
            if key in jobs:
                if jobs[key].get("receipt") != ref:
                    raise ValueError("cannot override a scheduled ticket")
                return
            jobs[key] = dict(state="verified", receipt=ref, spec={}, root=str(self.root),
                             generation=0, claims={}, reason="")

    def cancel(self, ticket_id):
        with self._transaction() as (jobs, _, _):
            job = jobs[identity(ticket_id)]
            if job["state"] in ACTIVE | {"pending"}:
                job.update(state="cancelled", attempt=None, expires=None, reason="cancelled")
                return True
            return False

    def pause(self, *, fence=False):
        with self._transaction() as (jobs, now, conn):
            conn.execute("INSERT OR IGNORE INTO relay_paused_v1 VALUES (?)", (self.repo,))
            for job in jobs.values():
                if job["state"] == "reserved" or (fence and job["state"] == "running"):
                    job.update(state="cancelled" if job.get("manual") else "pending",
                               attempt=None, expires=None, queued=now, reason="paused")

    def resume(self):
        with self._transaction() as (_, _, conn):
            conn.execute("DELETE FROM relay_paused_v1 WHERE repo=?", (self.repo,))

